"""Local link: lets another app of the same user (Deskit widget) show and switch noise control.

A named pipe, not a socket: no port is opened, and clients that come in through
Windows file sharing are turned away. One JSON object per line. Clients get data only after asking.

  -> {"id": 1, "cmd": "watch"}                          <- {"id": 1, "ok": true, "state": {...}}
                                                        <- {"event": "state", "state": {...}}   (on change)
  -> {"id": 2, "cmd": "noise", "device": "ab12", "mode": "anc"}   <- {"id": 2, "ok": true}
  -> {"id": 3, "cmd": "open"}                           <- {"id": 3, "ok": true}

Only these commands exist. Resets, renaming, pairing and the like stay in this
app's own window. Bluetooth addresses never leave the process: devices are
identified by a salted hash that changes on every start.
"""

from __future__ import annotations

import asyncio
import ctypes
import getpass
import hashlib
import json
import logging
import secrets
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

from .hub import DeviceHub, HubError

log = logging.getLogger(__name__)

VERSION = 1
MAX_LINE = 4096
MAX_CLIENTS = 4
ERROR_PIPE_LOCAL = 229
QCY_MODES = (("anc", "노이즈 캔슬링"), ("transparency", "주변음"), ("normal", "일반"))
DEFAULT_ANC = {"mode": "anc", "scene": "adaptive", "level": None}
DEFAULT_TRANSPARENCY = {"mode": "transparency", "vocal": False, "level": 4}


def pipe_name() -> str:
    return rf"\\.\pipe\WirelessLimitless-{getpass.getuser().lower()}"


def is_remote(pipe_handle: int) -> bool:
    """True unless Windows says the client runs on this PC.

    asyncio creates the pipe without PIPE_REJECT_REMOTE_CLIENTS, so check each client.
    """
    get_name = ctypes.WinDLL("kernel32", use_last_error=True).GetNamedPipeClientComputerNameW
    get_name.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.ULONG]
    get_name.restype = wintypes.BOOL
    name = ctypes.create_unicode_buffer(256)
    return bool(get_name(pipe_handle, name, ctypes.sizeof(name))) or ctypes.get_last_error() != ERROR_PIPE_LOCAL


class LocalLink:
    def __init__(self, open_window: Callable[[], None] | None = None, name: str | None = None):
        self._name = name or pipe_name()
        self._open_window = open_window
        self._hub: DeviceHub | None = None
        self._server = None
        self._clients: set[_Client] = set()
        self._salt = secrets.token_bytes(16)
        self._last_anc: dict[str, dict] = {}
        self._last_view = ""

    async def start(self, hub: DeviceHub) -> None:
        self._hub = hub
        loop = asyncio.get_running_loop()
        try:
            [self._server] = await loop.start_serving_pipe(lambda: _Client(self), self._name)
        except (OSError, AttributeError) as exc:
            # The app works without the link, e.g. when another process owns the name.
            log.warning("local link unavailable: %s", exc)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for client in list(self._clients):
            client.close()

    # --------------------------------------------------------------- state

    def _id(self, key: str) -> str:
        return hashlib.sha256(self._salt + key.encode()).hexdigest()[:12]

    def _noise(self, dev: dict) -> dict | None:
        vendor = dev.get("vendor")
        if not vendor:
            return None
        state = vendor.get("state") or {}
        live = vendor.get("status") == "connected"
        if vendor.get("ui") == "qcy":
            anc = state.get("anc") or {}
            return {"modes": [{"key": k, "label": v} for k, v in QCY_MODES], "mode": anc.get("mode"),
                    "pending": bool(state.get("ancPending")), "live": live, "message": vendor.get("message")}
        caps = vendor.get("caps") or {}
        if not caps.get("noise"):
            return None
        return {"modes": [{"key": m["key"], "label": m["label"]} for m in caps["noise"].get("modes", [])],
                "mode": (state.get("noise") or {}).get("mode"), "pending": False, "live": live,
                "message": vendor.get("message")}

    def view(self, snap: dict) -> dict:
        devices = []
        for dev in snap.get("devices", []):
            if not dev.get("connected") or not dev.get("audio", {}).get("isAudio"):
                continue
            vendor_state = (dev.get("vendor") or {}).get("state") or {}
            parts = vendor_state.get("battery")
            devices.append({
                "id": self._id(dev["key"]),
                "name": dev["name"],
                "kind": dev.get("kind"),
                "output": bool(dev["audio"].get("isOutput")),
                "percent": dev.get("battery"),
                "parts": parts if isinstance(parts, dict) else None,
                "noise": self._noise(dev),
            })
        devices.sort(key=lambda d: (not d["output"], d["noise"] is None))
        return {"version": VERSION, "ready": bool(snap.get("ready")), "error": snap.get("error"), "devices": devices}

    def publish(self, snap: dict) -> None:
        """Called on the hub's loop whenever its snapshot changes."""
        for dev in snap.get("devices", []):
            anc = ((dev.get("vendor") or {}).get("state") or {}).get("anc")
            if isinstance(anc, dict) and anc.get("mode") == "anc":
                self._last_anc[dev["key"]] = anc
        view = self.view(snap)
        text = json.dumps(view, sort_keys=True, default=str)
        if text == self._last_view:
            return
        self._last_view = text
        for client in list(self._clients):
            if client.watching:
                client.send({"event": "state", "state": view})

    # ------------------------------------------------------------ commands

    async def handle(self, client: _Client, msg: dict) -> dict:
        assert self._hub is not None
        cmd = msg.get("cmd")
        if cmd == "watch":
            client.watching = True
            self._hub.poke()
            return {"ok": True, "state": self.view(self._hub.snapshot())}
        if cmd == "noise":
            return await self._set_noise(msg.get("device"), msg.get("mode"))
        if cmd == "open":
            if self._open_window is not None:
                await asyncio.get_running_loop().run_in_executor(None, self._open_window)
            return {"ok": True}
        return {"ok": False, "error": "지원하지 않는 요청이에요."}

    async def _set_noise(self, device: Any, mode: Any) -> dict:
        assert self._hub is not None
        dev = next((d for d in self._hub.snapshot()["devices"] if self._id(d["key"]) == device), None)
        noise = self._noise(dev) if dev else None
        if noise is None or mode not in {m["key"] for m in noise["modes"]}:
            return {"ok": False, "error": "이 기기에서는 바꿀 수 없어요."}
        try:
            if dev["vendor"]["ui"] == "qcy":
                await self._hub.vendor(dev["key"], "set_anc", [self._anc_payload(dev, mode)])
            else:
                await self._hub.vendor(dev["key"], "set_noise", [mode, None])
        except HubError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True}

    def _anc_payload(self, dev: dict, mode: str) -> dict:
        """Keep the scene and level the user chose in this app, like the tray panel does."""
        if mode == "anc":
            return self._last_anc.get(dev["key"]) or DEFAULT_ANC
        if mode == "transparency":
            current = (dev["vendor"].get("state") or {}).get("anc") or {}
            return current if current.get("mode") == "transparency" else DEFAULT_TRANSPARENCY
        return {"mode": "normal"}


class _Client(asyncio.Protocol):
    def __init__(self, link: LocalLink):
        self._link = link
        self._transport: asyncio.Transport | None = None
        self._buffer = b""
        self._tasks: set[asyncio.Task] = set()
        self.watching = False

    def connection_made(self, transport) -> None:
        self._transport = transport
        if len(self._link._clients) >= MAX_CLIENTS or is_remote(transport.get_extra_info("pipe").fileno()):
            transport.close()
            return
        self._link._clients.add(self)

    def connection_lost(self, _exc) -> None:
        self._link._clients.discard(self)
        self._transport = None

    def data_received(self, data: bytes) -> None:
        self._buffer += data
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            if line.strip():
                task = asyncio.ensure_future(self._reply(line))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        if len(self._buffer) > MAX_LINE:
            self.close()

    async def _reply(self, line: bytes) -> None:
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict):
                raise ValueError("not an object")
        except ValueError:
            self.close()
            return
        try:
            result = await self._link.handle(self, msg)
        except Exception:  # noqa: BLE001 — a client must never take the app down
            log.exception("local link command failed")
            result = {"ok": False, "error": "알 수 없는 오류가 발생했어요."}
        self.send({"id": msg.get("id"), **result})

    def send(self, message: dict) -> None:
        if self._transport is not None:
            self._transport.write(json.dumps(message, ensure_ascii=False, default=str).encode() + b"\n")

    def close(self) -> None:
        if self._transport is not None:
            self._transport.close()
