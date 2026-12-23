"""DeviceHub: every paired Bluetooth device, generic controls, vendor sessions.

Runs on the app's asyncio loop. Polls Windows every POLL_S seconds (paired
devices + connection state via WinRT, audio endpoints via Core Audio), keeps
one vendor session per connected device that a plugin recognises, and pushes
a JSON snapshot to the UI whenever something changes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from .storage import Storage
from .vendors.base import VendorError, VendorPlugin, VendorSession
from .win.audio import AudioError, AudioService, Endpoint
from .win.bt import BtDevice, BtService, masked

log = logging.getLogger(__name__)

POLL_S = 2.5
BATTERY_TTL_S = 30.0
CONNECT_WAIT_S = 15.0
DISCOVERY_S = 20.0
AUDIO_KINDS = frozenset({"headphones", "earbuds", "headset", "speaker", "audio", "car", "microphone"})


class HubError(Exception):
    """Short Korean message for the UI."""


class DeviceHub:
    def __init__(self, storage: Storage, audio: AudioService, emit: Callable[[dict], None],
                 plugins: list[VendorPlugin]):
        self._storage = storage
        self._audio = audio
        self._emit_raw = emit
        self._plugins = plugins
        self._bt = BtService()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._refresh_lock = asyncio.Lock()
        self._devices: dict[str, BtDevice] = {}
        self._endpoints: list[Endpoint] = []
        self._battery: dict[str, tuple[int | None, float]] = {}
        self._sessions: dict[str, VendorSession] = {}
        self._busy: dict[str, str] = {}
        self._discovery: dict[str, Any] = {"running": False, "found": []}
        self._pairing: set[str] = set()
        self._last_json = ""
        self._emit_scheduled = False
        self._ready = False
        self._error: str | None = None

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._running = True
        self._task = asyncio.ensure_future(self._poll())

    async def stop(self) -> None:
        self._running = False
        self._wake.set()
        for session in list(self._sessions.values()):
            try:
                await session.stop()
            except Exception:  # noqa: BLE001
                pass
        self._sessions.clear()
        if self._task:
            self._task.cancel()

    async def _poll(self) -> None:
        logged = None  # with Bluetooth off the same error comes back on every poll
        while self._running:
            try:
                await self._refresh()
                self._error = logged = None
            except Exception as exc:  # noqa: BLE001 — keep polling
                if str(exc) != logged:
                    logged = str(exc)
                    log.warning("device refresh failed: %s", exc)
                self._error = "블루투스 기기 정보를 읽지 못했어요. 블루투스가 켜져 있는지 확인해 주세요."
            self._ready = True
            self.changed()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), POLL_S)
            except TimeoutError:
                pass

    def poke(self) -> None:
        self._wake.set()

    async def _refresh(self) -> None:
        async with self._refresh_lock:
            await self._refresh_locked()

    async def _refresh_locked(self) -> None:
        assert self._loop is not None
        devices = {d.key: d for d in await self._bt.list_paired()}
        self._endpoints = await self._loop.run_in_executor(None, self._audio.list_endpoints)
        now = time.monotonic()
        for key, dev in devices.items():
            prev = self._devices.get(key)
            level, stamp = self._battery.get(key, (None, 0.0))
            state_changed = prev is None or prev.any_connected != dev.any_connected
            if state_changed or now - stamp > BATTERY_TTL_S:
                level = await self._bt.battery([dev.container_id, dev.le_container_id])
                self._battery[key] = (level, now)
            dev.battery = level
            if prev is not None and prev.any_connected != dev.any_connected:
                self._busy.pop(key, None)
        self._devices = devices
        await self._sync_sessions()

    async def _sync_sessions(self) -> None:
        for key, dev in self._devices.items():
            plugin = self._plugin_for(dev)
            session = self._sessions.get(key)
            if plugin is None or not dev.connected:
                if session is not None:
                    self._sessions.pop(key, None)
                    await session.stop()
                continue
            if session is None:
                session = plugin.create(dev, self.changed)
                self._sessions[key] = session
                log.info("starting %s module for %s", plugin.id, masked(dev.address))
                await session.start()
        for key in [k for k in self._sessions if k not in self._devices]:
            await self._sessions.pop(key).stop()

    def _plugin_for(self, dev: BtDevice) -> VendorPlugin | None:
        for plugin in self._plugins:
            try:
                if plugin.match(dev):
                    return plugin
            except Exception:  # noqa: BLE001
                continue
        return None

    # --------------------------------------------------------------- state

    def changed(self) -> None:
        if self._loop is None or self._emit_scheduled:
            return
        self._emit_scheduled = True
        self._loop.call_soon(self._flush)

    def _flush(self) -> None:
        self._emit_scheduled = False
        snap = self.snapshot()
        text = json.dumps(snap, sort_keys=True, default=str)
        if text != self._last_json:
            self._last_json = text
            self._emit_raw(snap)

    def snapshot(self) -> dict:
        devices = [self._view(d) for d in self._devices.values()]
        devices.sort(key=lambda d: (not d["connected"], d["vendor"] is None, d["name"].lower()))
        return {"ready": self._ready, "error": self._error, "devices": devices,
                "discovery": self._discovery, "selected": self._storage.get("selectedDevice")}

    def _endpoints_for(self, dev: BtDevice, flow: str = "render") -> list[Endpoint]:
        containers = {c for c in (dev.container_id, dev.le_container_id) if c}
        eps = [e for e in self._endpoints if e.flow == flow and e.container_id in containers]
        # Stereo "headphones" endpoint first, hands-free "headset" last.
        return sorted(eps, key=lambda e: (e.form_factor == "headset", e.name))

    def _view(self, dev: BtDevice) -> dict:
        render = self._endpoints_for(dev)
        main = render[0] if render else None
        plugin = self._plugin_for(dev)
        session = self._sessions.get(dev.key)
        vendor = None
        if plugin is not None:
            vendor = {**plugin.describe(), **(session.snapshot() if session else
                                             {"status": "offline", "message": None, "state": None})}
        return {
            "key": dev.key,
            "name": dev.name,
            "kind": dev.kind,
            "address": masked(dev.address if dev.address is not None else dev.le_address),
            "connected": dev.any_connected,
            "busy": self._busy.get(dev.key),
            "battery": dev.battery,
            "audio": {
                "canConnect": main is not None,
                "isAudio": dev.kind in AUDIO_KINDS or main is not None,
                "active": bool(main and main.active),
                "isOutput": any(e.is_default for e in render),
                "volume": main.volume if main else None,
                "muted": main.muted if main else None,
            },
            "vendor": vendor,
        }

    # ------------------------------------------------------------- actions

    def _device(self, key: str) -> BtDevice:
        dev = self._devices.get(key)
        if dev is None:
            raise HubError("기기를 찾을 수 없어요.")
        return dev

    async def _audio_call(self, fn, *args):
        assert self._loop is not None
        return await self._loop.run_in_executor(None, fn, *args)

    async def set_connected(self, key: str, on: bool) -> None:
        dev = self._device(key)
        render = self._endpoints_for(dev)
        if not render:
            raise HubError("이 기기는 PC에서 연결을 제어할 수 없어요. 기기에서 직접 연결해 주세요.")
        self._busy[key] = "connecting" if on else "disconnecting"
        self.changed()
        try:
            await self._audio_call(self._audio.bt_connect, render[0].id, on)
        except AudioError as exc:
            self._busy.pop(key, None)
            self.changed()
            log.info("bt connect(%s) failed: %s", on, exc)
            raise HubError("연결하지 못했어요. 기기 전원이 켜져 있는지 확인해 주세요." if on
                           else "연결을 끊지 못했어요.") from exc
        deadline = time.monotonic() + CONNECT_WAIT_S
        while time.monotonic() < deadline:
            await asyncio.sleep(1.0)
            await self._refresh()
            if self._devices.get(key) and self._devices[key].any_connected == on:
                break
        self._busy.pop(key, None)
        self.changed()
        if self._devices.get(key) and self._devices[key].any_connected != on:
            raise HubError("기기가 응답하지 않아요. 전원과 거리를 확인해 주세요." if on
                           else "기기가 아직 연결되어 있어요.")

    async def set_output(self, key: str) -> None:
        dev = self._device(key)
        render = [e for e in self._endpoints_for(dev) if e.active]
        if not render:
            raise HubError("먼저 기기를 연결해 주세요.")
        await self._audio_call(self._audio.set_default, render[0].id, True)
        await self._refresh()
        self.changed()

    async def set_volume(self, key: str, level: float | None, muted: bool | None) -> None:
        dev = self._device(key)
        render = [e for e in self._endpoints_for(dev) if e.active]
        if not render:
            raise HubError("먼저 기기를 연결해 주세요.")
        await self._audio_call(self._audio.set_volume, render[0].id, level, muted)
        for ep in self._endpoints:
            if ep.id == render[0].id:
                if level is not None:
                    ep.volume = max(0.0, min(1.0, float(level)))
                if muted is not None:
                    ep.muted = bool(muted)
        self.changed()

    def select(self, key: str | None) -> None:
        self._storage.set("selectedDevice", key)
        self.changed()

    async def vendor(self, key: str, action: str, args: list) -> Any:
        session = self._sessions.get(key)
        if session is None:
            raise HubError("기기 전용 기능은 기기가 연결된 동안에만 쓸 수 있어요.")
        try:
            return await session.invoke(action, list(args or []))
        except VendorError as exc:
            raise HubError(str(exc)) from exc

    # --------------------------------------------------- discovery/pairing

    async def discover(self) -> None:
        if self._discovery["running"]:
            return
        self._discovery = {"running": True, "found": []}
        self.changed()
        paired_names = {d.name.lower() for d in self._devices.values()}

        def found(item: dict) -> None:
            if item["name"].lower() in paired_names or not item["name"].isprintable():
                return
            if any(f["id"] == item["id"] for f in self._discovery["found"]):
                return
            self._discovery["found"].append(item)
            self.changed()

        try:
            await self._bt.discover(DISCOVERY_S, found)
        finally:
            self._discovery = {**self._discovery, "running": False}
            self.changed()

    async def pair(self, device_id: str) -> None:
        if not any(f["id"] == device_id for f in self._discovery["found"]):
            raise HubError("검색된 기기 목록에서 다시 선택해 주세요.")
        if device_id in self._pairing:
            return
        self._pairing.add(device_id)
        try:
            ok, status = await self._bt.pair(device_id)
        finally:
            self._pairing.discard(device_id)
        if not ok:
            log.info("pairing failed: %s", status)
            raise HubError("페어링하지 못했어요. 기기를 페어링 모드로 두고 다시 시도하거나, "
                           "Windows 블루투스 설정에서 추가해 주세요.")
        self._discovery["found"] = [f for f in self._discovery["found"] if f["id"] != device_id]
        self._bt.forget_cache()
        self.poke()

    async def unpair(self, key: str) -> None:
        dev = self._device(key)
        session = self._sessions.pop(key, None)
        if session:
            await session.stop()
        ok = False
        for device_id in (dev.classic_id, dev.le_id):
            if device_id:
                ok, status = await self._bt.unpair(device_id)
                if not ok:
                    log.info("unpair failed: %s", status)
        self._bt.forget_cache()
        if self._storage.get("selectedDevice") == key:
            self._storage.set("selectedDevice", None)
        self.poke()
        if not ok:
            raise HubError("페어링을 해제하지 못했어요. Windows 블루투스 설정에서 제거해 주세요.")
