import asyncio
import json
import sys
import uuid

import pytest

from wireless_limitless.hub import HubError
from wireless_limitless.local_link import LocalLink

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="named pipes")
KEY = "bt-aabbccddeeff"


def device(mode="normal", connected=True, **anc):
    return {"key": KEY, "name": "QCY Test", "kind": "earbuds", "address": "**:**:**:**:EE:FF", "connected": connected,
            "battery": 80, "audio": {"isAudio": True, "isOutput": True},
            "vendor": {"ui": "qcy", "status": "connected", "message": None,
                       "state": {"battery": {"left": 90, "right": 80, "case": None}, "ancPending": False,
                                 "anc": {"mode": mode, "scene": None, "level": None, "vocal": False, **anc}}}}


class FakeHub:
    def __init__(self):
        self.devices = [device()]
        self.calls = []
        self.fail = None

    def snapshot(self):
        return {"ready": True, "error": None, "devices": self.devices, "discovery": {}, "selected": KEY}

    def poke(self):
        pass

    async def vendor(self, key, action, args):
        if self.fail:
            raise HubError(self.fail)
        self.calls.append((key, action, args))


class Peer(asyncio.Protocol):
    def __init__(self):
        self.lines = asyncio.Queue()
        self.closed = asyncio.Event()
        self.ready = asyncio.Event()
        self._buf = b""

    def connection_made(self, transport):
        self.transport = transport
        self.ready.set()

    def connection_lost(self, _exc):
        self.closed.set()

    def data_received(self, data):
        self._buf += data
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            self.lines.put_nowait(json.loads(line))

    async def ask(self, **msg):
        self.transport.write(json.dumps(msg).encode() + b"\n")
        return await asyncio.wait_for(self.lines.get(), 3)


async def connect(link):
    _, peer = await asyncio.get_running_loop().create_pipe_connection(Peer, link._name)
    await asyncio.wait_for(peer.ready.wait(), 3)
    return peer


def run(scenario):
    async def go():
        hub, opened = FakeHub(), []
        link = LocalLink(open_window=lambda: opened.append(1), name=rf"\\.\pipe\wl-test-{uuid.uuid4().hex}")
        await link.start(hub)
        peer = await connect(link)
        try:
            await scenario(link, hub, peer, opened)
        finally:
            peer.transport.close()
            await link.stop()
            await asyncio.sleep(0.05)

    asyncio.run(asyncio.wait_for(go(), 10))


def test_watch_reports_state_without_addresses_and_pushes_changes():
    async def scenario(link, hub, peer, _opened):
        first = await peer.ask(id=1, cmd="watch")
        dev = first["state"]["devices"][0]
        assert first["id"] == 1 and dev["parts"]["left"] == 90 and dev["noise"]["mode"] == "normal"
        assert "aabbcc" not in json.dumps(first).lower() and "EE:FF" not in json.dumps(first)
        hub.devices = [device("transparency", level=4)]
        link.publish(hub.snapshot())
        link.publish(hub.snapshot())  # unchanged: no second event
        event = await asyncio.wait_for(peer.lines.get(), 3)
        assert event["event"] == "state" and event["state"]["devices"][0]["noise"]["mode"] == "transparency"
        await asyncio.sleep(0.05)
        assert peer.lines.empty()

    run(scenario)


def test_nothing_is_pushed_before_watch():
    async def scenario(link, hub, peer, _opened):
        await asyncio.sleep(0.05)
        link.publish(hub.snapshot())
        await asyncio.sleep(0.05)
        assert peer.lines.empty()

    run(scenario)


def test_noise_keeps_the_last_scene_and_reports_errors():
    async def scenario(link, hub, peer, _opened):
        dev = (await peer.ask(id=1, cmd="watch"))["state"]["devices"][0]["id"]
        assert (await peer.ask(id=2, cmd="noise", device=dev, mode="anc"))["ok"]
        assert hub.calls[-1] == (KEY, "set_anc", [{"mode": "anc", "scene": "adaptive", "level": None}])
        hub.devices = [device("anc", scene="commute", level=2)]
        link.publish(hub.snapshot())
        await asyncio.wait_for(peer.lines.get(), 3)
        hub.devices = [device("normal")]
        assert (await peer.ask(id=3, cmd="noise", device=dev, mode="anc"))["ok"]
        assert hub.calls[-1][2][0]["scene"] == "commute"
        hub.fail = "연결이 끊겼어요."
        assert (await peer.ask(id=4, cmd="noise", device=dev, mode="normal")) == {"id": 4, "ok": False, "error": "연결이 끊겼어요."}

    run(scenario)


def test_only_listed_commands_work():
    async def scenario(_link, hub, peer, opened):
        dev = (await peer.ask(id=1, cmd="watch"))["state"]["devices"][0]["id"]
        for cmd in ("factory_reset", "vendor", "unpair", None):
            assert not (await peer.ask(id=2, cmd=cmd, device=dev))["ok"]
        assert not (await peer.ask(id=3, cmd="noise", device=dev, mode="factory_reset"))["ok"]
        assert not (await peer.ask(id=3, cmd="noise", device=KEY, mode="anc"))["ok"]
        assert hub.calls == []
        assert (await peer.ask(id=4, cmd="open"))["ok"] and opened == [1]

    run(scenario)


def test_clients_over_the_network_path_are_turned_away():
    async def scenario(link, _hub, peer, _opened):
        loop = asyncio.get_running_loop()
        try:
            _, remote = await loop.create_pipe_connection(Peer, link._name.replace(r"\\.", r"\\127.0.0.1", 1))
        except OSError:
            pytest.skip("file sharing is off on this PC")
        await asyncio.wait_for(remote.closed.wait(), 3)
        assert (await peer.ask(id=1, cmd="watch"))["ok"]

    run(scenario)


def test_garbage_closes_only_that_client():
    async def scenario(link, _hub, peer, _opened):
        peer.transport.write(b"not json\n")
        await asyncio.wait_for(peer.closed.wait(), 3)
        again = await connect(link)
        assert (await again.ask(id=1, cmd="watch"))["ok"]
        again.transport.close()

    run(scenario)
