import asyncio
import logging

from wireless_limitless import hub as hub_mod
from wireless_limitless.hub import DeviceHub
from wireless_limitless.storage import Storage


def test_repeated_refresh_error_is_logged_once(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(hub_mod, "POLL_S", 0.001)
    calls = []

    async def go():
        hub = DeviceHub(Storage(tmp_path / "s.json"), None, lambda _s: None, [])

        async def off():
            calls.append(1)
            raise OSError("bluetooth off")

        monkeypatch.setattr(hub, "_refresh", off)
        await hub.start()
        while len(calls) < 5:
            await asyncio.sleep(0.001)
        assert hub.snapshot()["error"]
        await hub.stop()

    with caplog.at_level(logging.WARNING):
        asyncio.run(asyncio.wait_for(go(), 5))
    assert sum("refresh failed" in r.message for r in caplog.records) == 1
