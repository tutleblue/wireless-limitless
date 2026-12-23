"""The object exposed to JavaScript as `window.pywebview.api`.

pywebview publishes every public method (and walks public attributes), so all
internals live in underscore attributes. Each call runs on a pywebview worker
thread; device work is forwarded to the BLE/WinRT loop and awaited.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import threading
from collections.abc import Coroutine
from typing import Any

from . import autostart, updater
from .hub import DeviceHub, HubError
from .runner import LoopThread
from .storage import Storage

log = logging.getLogger(__name__)

CALL_TIMEOUT_S = 25.0
LONG_TIMEOUT_S = 60.0
QUIT_DELAY_S = 0.6  # let the reply reach the page before the app quits for an update


class StatePusher:
    """Coalesces hub snapshots and pushes the newest one to every open page."""

    def __init__(self) -> None:
        self._windows: list = []
        self._ready: set[int] = set()
        self._latest: dict | None = None
        self._lock = threading.Lock()
        self._dirty = threading.Event()
        threading.Thread(target=self._run, name="ui-push", daemon=True).start()

    def attach(self, window) -> None:
        self._windows.append(window)

    def mark_ready(self, window) -> None:
        self._ready.add(id(window))
        self._dirty.set()

    def push_state(self, state: dict) -> None:
        with self._lock:
            self._latest = state
        self._dirty.set()

    def run_js(self, script: str) -> None:
        for window in list(self._windows):
            if id(window) not in self._ready:
                continue
            try:
                window.run_js(script)
            except Exception:  # noqa: BLE001 — window may be closing
                log.debug("run_js failed", exc_info=True)

    def _run(self) -> None:
        while True:
            self._dirty.wait()
            self._dirty.clear()
            threading.Event().wait(0.03)  # let bursts of updates coalesce
            with self._lock:
                state = self._latest
            if state is not None:
                self.run_js(f"window.WL&&window.WL.onState({json.dumps(state, default=str)})")


def _is_key(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 64 and value.replace("-", "").isalnum()


class Bridge:
    def __init__(self, loop: LoopThread, hub: DeviceHub, storage: Storage, pusher: StatePusher, version: str):
        self._loop = loop
        self._hub = hub
        self._storage = storage
        self._pusher = pusher
        self._version = version
        self._shell: dict = {}
        self._update: updater.UpdateInfo | None = None
        self._updating = threading.Lock()

    def _attach_shell(self, **callbacks) -> None:
        self._shell = callbacks

    # -------------------------------------------------------------- shell

    def show_main(self) -> dict:
        if "show_main" in self._shell:
            self._shell["show_main"]()
        return {"ok": True}

    def hide_flyout(self) -> dict:
        if "hide_flyout" in self._shell:
            self._shell["hide_flyout"]()
        return {"ok": True}

    def get_autostart(self) -> dict:
        return {"ok": True, "enabled": autostart.enabled(), "available": autostart.available()}

    def set_autostart(self, enabled: bool) -> dict:
        try:
            autostart.set_enabled(bool(enabled))
            return {"ok": True}
        except OSError:
            return {"ok": False, "error": "시작 프로그램 설정을 바꾸지 못했어요."}

    # ------------------------------------------------------------ helpers

    def _run(self, coro: Coroutine[Any, Any, Any], timeout: float = CALL_TIMEOUT_S) -> dict:
        try:
            result = self._loop.call(coro, timeout)
            return {"ok": True, "result": result} if result is not None else {"ok": True}
        except HubError as exc:
            return {"ok": False, "error": str(exc)}
        except concurrent.futures.TimeoutError:
            return {"ok": False, "error": "기기가 응답하지 않아요."}
        except Exception:  # noqa: BLE001 — surface a message, keep the app alive
            log.exception("bridge call failed")
            return {"ok": False, "error": "알 수 없는 오류가 발생했어요."}

    @staticmethod
    def _bad() -> dict:
        return {"ok": False, "error": "잘못된 요청이에요."}

    async def _snapshot(self) -> dict:
        return self._hub.snapshot()

    # ------------------------------------------------------------- reads

    def get_app_info(self) -> dict:
        return {"ok": True, "version": self._version,
                "checkUpdatesOnStart": bool(self._storage.get("checkUpdatesOnStart"))}

    def get_state(self) -> dict:
        try:
            return self._loop.call(self._snapshot(), 5)
        except Exception:  # noqa: BLE001
            log.exception("get_state failed")
            return {"ok": False}

    # ----------------------------------------------------------- devices

    def select_device(self, key: str | None) -> dict:
        if key is not None and not _is_key(key):
            return self._bad()

        async def select() -> None:
            self._hub.select(key)

        return self._run(select())

    def connect_device(self, key: str, on: bool) -> dict:
        if not _is_key(key):
            return self._bad()
        return self._run(self._hub.set_connected(key, bool(on)), LONG_TIMEOUT_S)

    def set_output(self, key: str) -> dict:
        if not _is_key(key):
            return self._bad()
        return self._run(self._hub.set_output(key))

    def set_volume(self, key: str, level: float) -> dict:
        if not _is_key(key) or not isinstance(level, (int, float)):
            return self._bad()
        return self._run(self._hub.set_volume(key, float(level), None))

    def set_mute(self, key: str, muted: bool) -> dict:
        if not _is_key(key):
            return self._bad()
        return self._run(self._hub.set_volume(key, None, bool(muted)))

    def discover(self) -> dict:
        return self._run(self._hub.discover(), LONG_TIMEOUT_S)

    def pair(self, device_id: str) -> dict:
        if not isinstance(device_id, str) or not device_id or len(device_id) > 512:
            return self._bad()
        return self._run(self._hub.pair(device_id), 90.0)

    def unpair(self, key: str) -> dict:
        if not _is_key(key):
            return self._bad()
        return self._run(self._hub.unpair(key), LONG_TIMEOUT_S)

    def vendor(self, key: str, action: str, args: list | None = None) -> dict:
        if not _is_key(key) or not isinstance(action, str) or not isinstance(args, (list, type(None))):
            return self._bad()
        return self._run(self._hub.vendor(key, action, args or []), 40.0)

    def refresh(self) -> dict:
        async def poke() -> None:
            self._hub.poke()

        return self._run(poke())

    def open_bluetooth_settings(self) -> dict:
        try:
            os.startfile("ms-settings:bluetooth")  # fixed URI, no user input
            return {"ok": True}
        except OSError:
            return {"ok": False, "error": "Windows 설정을 열지 못했어요."}

    # ----------------------------------------------------------- updates

    def set_auto_update_check(self, enabled: bool) -> dict:
        self._storage.set("checkUpdatesOnStart", bool(enabled))
        return {"ok": True}

    def check_update(self) -> dict:
        try:
            info, newer = updater.check()
        except updater.UpdateError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001
            log.exception("update check failed")
            return {"ok": False, "error": "업데이트를 확인하지 못했어요."}
        self._update = info if newer else None
        return {
            "ok": True,
            "available": newer,
            "version": info.version,
            "changelog": info.changelog,
            "canApply": newer and updater.can_self_update() and bool(info.zip_url and info.sha_url),
        }

    def apply_update(self) -> dict:
        if self._update is None:
            return {"ok": False, "error": "먼저 업데이트를 확인해 주세요."}
        if not self._updating.acquire(blocking=False):
            return {"ok": False, "error": "이미 업데이트 중이에요."}
        try:
            def progress(p: float) -> None:
                self._pusher.run_js(f"window.WL&&window.WL.onUpdateProgress({max(0.0, min(1.0, p)):.3f})")

            updater.apply(self._update, progress)
        except updater.UpdateError as exc:
            self._updating.release()
            return {"ok": False, "error": str(exc)}
        except Exception:  # noqa: BLE001
            self._updating.release()
            log.exception("update failed")
            return {"ok": False, "error": "업데이트에 실패했어요. 지금 버전은 그대로 쓸 수 있어요."}
        # Not window.destroy: closing the window only hides it to the tray, and
        # the swap helper waits for this process to end.
        threading.Timer(QUIT_DELAY_S, self._shell["quit_app"]).start()
        return {"ok": True}
