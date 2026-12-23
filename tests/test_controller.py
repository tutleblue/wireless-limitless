"""Connection ownership and write/rollback behaviour, with a fake radio."""

import asyncio

import pytest

from wireless_limitless import controller as c
from wireless_limitless import protocol as p
from wireless_limitless.controller import CommandError, DeviceController
from wireless_limitless.protocol import Op
from wireless_limitless.storage import Storage
from wireless_limitless.transport import FoundDevice, TransportError

MINE = 0x112233445566  # fake addresses throughout
MINE_TEXT = "11:22:33:44:55:66"
OTHER_TEXT = "AA:BB:CC:DD:EE:FF"
HT08 = 19790


def found(classic, address="C0:00:00:00:00:01", vid=HT08):
    return FoundDevice(None, address, vid, -50, p.Advert(vid, p.Battery(), classic))


class FakeTransport:
    """Answers queries from `values`; ops in `silent` never answer."""

    def __init__(self, ctrl):
        self.ctrl, self.connected, self.fail_write = ctrl, True, False
        self.values, self.silent, self.stuck, self.sent = {}, set(), set(), []
        self.connected_to = None

    async def connect(self, device):
        self.connected_to, self.connected = device, True

    async def disconnect(self):
        self.connected = False

    async def read(self, _uuid):
        return None

    async def write_command(self, frame):
        if self.fail_write:
            raise TransportError("write_failed")
        self.sent.append(frame)
        for block in p.parse_frame(frame):
            if block.op == Op.QUERY:
                op = block.params[0]
                if op in self.values and op not in self.silent:
                    self.ctrl._on_frame(p.command(op, self.values[op]))
            elif block.op not in self.stuck:
                self.values[block.op] = block.params


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(c, "QUERY_TIMEOUT_S", 0.02)
    monkeypatch.setattr(c, "ANC_ECHO_TIMEOUT_S", 0.02)
    monkeypatch.setattr(c, "ANC_RESULT_TIMEOUT_S", 0.02)
    monkeypatch.setattr(c, "RECHECK_DELAY_S", 0.0)
    monkeypatch.setattr(c, "EQ_WRITE_GAP_S", 0.0)


def make(tmp_path, **kw):
    ctrl = DeviceController(Storage(tmp_path / "s.json"), lambda _s: None, **kw)
    ctrl._transport = FakeTransport(ctrl)
    return ctrl, ctrl._transport


def connected(tmp_path):
    ctrl, radio = make(tmp_path, target_classic=MINE)
    ctrl._loop = asyncio.get_running_loop()
    ctrl._model = c.catalog.model_for(HT08)
    ctrl._state["status"] = "connected"
    return ctrl, radio


# ------------------------------------------------------------- ownership


@pytest.mark.parametrize("device,le,remembered,mine", [
    (found(MINE_TEXT), None, None, True),
    (found(OTHER_TEXT), None, None, False),
    (found(None), None, None, False),
    (found(None), 0xC00000000001, None, True),
    (found(None), None, "c0:00:00:00:00:01", True),
    (found(OTHER_TEXT), None, "C0:00:00:00:00:01", False),  # says it belongs to someone else
])
def test_is_mine(device, le, remembered, mine):
    assert c.is_mine(device, MINE, le, remembered) is mine


def run_connect(monkeypatch, ctrl, devices):
    async def fake_scan(_timeout, **_kw):
        return devices

    async def go():
        ctrl._loop = asyncio.get_running_loop()
        await ctrl._connect_once()

    monkeypatch.setattr(c, "scan", fake_scan)
    asyncio.run(go())


def test_never_connects_to_someone_elses_buds(tmp_path, monkeypatch):
    ctrl, radio = make(tmp_path, target_classic=MINE)
    with pytest.raises(TransportError) as err:
        run_connect(monkeypatch, ctrl, [found(OTHER_TEXT)])
    assert err.value.code == "not_found"
    assert radio.connected_to is None


def test_picks_mine_and_remembers_per_device(tmp_path, monkeypatch):
    ctrl, radio = make(tmp_path, target_classic=MINE)
    ctrl._storage.set("lastDevice", {"address": "C0:00:00:00:00:09", "vendorId": HT08})
    mine = found(MINE_TEXT, "C0:00:00:00:00:02")
    run_connect(monkeypatch, ctrl, [found(OTHER_TEXT), mine])
    assert radio.connected_to is mine
    assert ctrl._storage.get("qcyDevices") == {"112233445566": {"address": "C0:00:00:00:00:02", "vendorId": HT08}}
    assert ctrl._storage.get("lastDevice") is None


def test_my_unknown_model_is_reported_as_unsupported(tmp_path, monkeypatch):
    ctrl, _ = make(tmp_path, target_classic=MINE)
    with pytest.raises(TransportError) as err:
        run_connect(monkeypatch, ctrl, [found(MINE_TEXT, vid=1)])
    assert err.value.code == "unsupported"


# ----------------------------------------------------------- write + rollback


def test_toggle_success(tmp_path):
    async def go():
        ctrl, _ = connected(tmp_path)
        await ctrl.set_toggle("game", True)
        assert ctrl.snapshot()["toggles"]["game"] is True
    asyncio.run(go())


def test_toggle_rolls_back_when_write_fails(tmp_path):
    async def go():
        ctrl, radio = connected(tmp_path)
        ctrl._set_nested("toggles", "game", False)
        radio.fail_write = True
        with pytest.raises(CommandError):
            await ctrl.set_toggle("game", True)
        assert ctrl.snapshot()["toggles"]["game"] is False
    asyncio.run(go())


def test_silent_device_rolls_back(tmp_path):
    async def go():
        ctrl, radio = connected(tmp_path)
        ctrl._set(toneVolume=4)
        radio.silent.add(Op.TONE_VOLUME)
        with pytest.raises(CommandError):
            await ctrl.set_tone_volume(8)
        assert ctrl.snapshot()["toneVolume"] == 4
    asyncio.run(go())


def test_refused_value_shows_what_the_device_reports(tmp_path):
    async def go():
        ctrl, radio = connected(tmp_path)
        radio.values[Op.GAME_MODE] = bytes([2])
        radio.stuck.add(Op.GAME_MODE)
        with pytest.raises(CommandError):
            await ctrl.set_toggle("game", True)
        assert ctrl.snapshot()["toggles"]["game"] is False
    asyncio.run(go())


def test_restarting_toggle_does_not_report_failure(tmp_path):
    async def go():
        ctrl, radio = connected(tmp_path)
        radio.silent.add(Op.LDAC)
        await ctrl.set_toggle("ldac", True)
    asyncio.run(go())


def test_balance_failure_rolls_back_and_notifies(tmp_path):
    async def go():
        ctrl, radio = connected(tmp_path)
        ctrl._set(balance=50)
        radio.fail_write = True
        await ctrl.set_balance(40)
        await ctrl.set_balance(30)
        await ctrl.flush()
        snap = ctrl.snapshot()
        assert snap["balance"] == 50
        assert snap["notice"]["text"]
    asyncio.run(go())


def test_anc_failure_rolls_back(tmp_path):
    async def go():
        ctrl, radio = connected(tmp_path)
        before = {"mode": "normal", "scene": None, "level": None, "vocal": False}
        ctrl._set(anc=before)
        radio.fail_write = True
        with pytest.raises(CommandError):
            await ctrl.set_anc({"mode": "anc", "scene": "adaptive"})
        snap = ctrl.snapshot()
        assert snap["anc"] == before and snap["ancPending"] is False
    asyncio.run(go())


def test_anc_same_value_without_echo_is_accepted(tmp_path):
    """MeloBuds N70 stays silent when the scene is already active."""
    async def go():
        ctrl, _ = connected(tmp_path)
        await ctrl.set_anc({"mode": "normal"})
        assert ctrl.snapshot()["anc"]["mode"] == "normal"
        ctrl._cancel_timer("_anc_timeout")
    asyncio.run(go())
