"""Application bootstrap: logging, single instance, BLE thread, window."""

from __future__ import annotations

import ctypes
import logging
import logging.handlers
import os
import sys
import time

import webview

from . import config, paths, updater
from .bridge import Bridge, StatePusher
from .hub import DeviceHub
from .local_link import LocalLink
from .runner import LoopThread
from .storage import Storage
from .vendors.registry import all_plugins
from .win import tray
from .win.audio import AudioService

log = logging.getLogger("wireless_limitless")

_MUTEX_NAME = f"Local\\{config.APP_ID}.SingleInstance"
_ERROR_ALREADY_EXISTS = 183
_mutex_handle = None


def _setup_logging() -> None:
    handler = logging.handlers.RotatingFileHandler(
        paths.log_dir() / "app.log", maxBytes=512 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if not paths.is_frozen():
        root.addHandler(logging.StreamHandler())
    # Third-party debug output can include full device addresses.
    for noisy in ("bleak", "pywebview", "webview"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _acquire_single_instance() -> bool:
    global _mutex_handle
    kernel32 = ctypes.windll.kernel32
    _mutex_handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if kernel32.GetLastError() != _ERROR_ALREADY_EXISTS:
        return True
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(None, config.APP_NAME)
    if hwnd:
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
    return False


FLYOUT_SIZE = (360, 304)


def main() -> int:
    _setup_logging()
    if not _acquire_single_instance():
        return 0
    version = updater.current_version()
    start_in_tray = "--tray" in sys.argv
    log.info("%s %s starting (frozen=%s, tray=%s)", config.APP_NAME, version, paths.is_frozen(), start_in_tray)

    storage = Storage()
    ble = LoopThread()
    ble.start()
    pusher = StatePusher()
    audio = AudioService()
    link = LocalLink(open_window=lambda: show_main())

    def on_state(snap: dict) -> None:
        pusher.push_state(snap)
        link.publish(snap)

    hub = DeviceHub(storage, audio, on_state, all_plugins(storage))
    ble.call(hub.start(), 5)
    ble.call(link.start(hub), 5)
    bridge = Bridge(ble, hub, storage, pusher, version)

    window = webview.create_window(
        config.APP_NAME,
        url=paths.ui_index().as_uri(),  # file:// URL -> pywebview starts no HTTP server
        js_api=bridge,
        width=config.WINDOW_SIZE[0],
        height=config.WINDOW_SIZE[1],
        min_size=config.WINDOW_MIN_SIZE,
        background_color=config.WINDOW_BACKGROUND,
        hidden=start_in_tray,
    )
    flyout = webview.create_window(
        f"{config.APP_NAME} 빠른 설정",
        url=paths.flyout_page().as_uri(),
        js_api=bridge,
        width=FLYOUT_SIZE[0],
        height=FLYOUT_SIZE[1],
        resizable=False,
        frameless=True,
        easy_drag=False,
        on_top=True,
        hidden=True,
        focus=True,
        background_color="#242424",
    )
    for w in (window, flyout):
        pusher.attach(w)
        w.events.loaded += (lambda w=w: pusher.mark_ready(w))

    state = {"quitting": False, "flyout_hidden_at": 0.0, "flyout_visible": False}

    def show_main() -> None:
        hide_flyout(force=True)
        window.show()
        window.restore()

    def hide_flyout(force: bool = False) -> None:
        # Showing a window can bounce focus once; ignore blur-driven hides right after show.
        if not force and time.monotonic() - state.get("flyout_shown_at", 0.0) < 0.6:
            return
        if state["flyout_visible"]:
            log.info("flyout hide")
            state["flyout_visible"] = False
            state["flyout_hidden_at"] = time.monotonic()
            flyout.hide()

    def toggle_flyout(_x: int, _y: int) -> None:
        # A tray click first blurs (and hides) an open flyout; don't reopen it.
        if state["flyout_visible"] or time.monotonic() - state["flyout_hidden_at"] < 0.4:
            hide_flyout(force=True)
            return
        left, top, right, bottom = tray.work_area()
        scale = tray.system_scale()
        margin = round(12 * scale)
        x = right - round(FLYOUT_SIZE[0] * scale) - margin
        y = bottom - round(FLYOUT_SIZE[1] * scale) - margin
        flyout.move(round(x / scale), round(y / scale))
        state["flyout_shown_at"] = time.monotonic()
        flyout.show()
        state["flyout_visible"] = True
        log.info("flyout show at %d,%d (scale %.2f)", x, y, scale)
        ble.submit(_poke(hub))

    def quit_app() -> None:
        state["quitting"] = True
        tray_icon.stop()
        for w in (flyout, window):
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass

    def on_closing():
        if state["quitting"]:
            return True
        window.hide()  # keep running in the tray
        return False

    window.events.closing += on_closing
    bridge._attach_shell(show_main=show_main, hide_flyout=hide_flyout, quit_app=quit_app)
    tray_icon = tray.TrayIcon(config.APP_NAME, str(paths.icon_file()), toggle_flyout, show_main, quit_app)
    tray_icon.start()

    try:
        webview.start(gui="edgechromium", debug=os.environ.get("WL_DEBUG") == "1", private_mode=True)
    finally:
        tray_icon.stop()
        try:
            ble.call(link.stop(), 2)
            ble.call(hub.stop(), 10)
        except Exception:  # noqa: BLE001
            log.warning("hub did not stop cleanly", exc_info=True)
        audio.close()
        ble.stop()
        log.info("exited")
    return 0


async def _poke(hub: DeviceHub) -> None:
    hub.poke()


if __name__ == "__main__":
    sys.exit(main())
