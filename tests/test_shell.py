"""App shell: updating must really quit; the tray icon must survive Explorer restarts."""

import threading
from types import SimpleNamespace

from wireless_limitless import bridge as bridge_mod
from wireless_limitless.win import tray


def make_bridge(monkeypatch, apply):
    monkeypatch.setattr(bridge_mod.updater, "apply", apply)
    monkeypatch.setattr(bridge_mod, "QUIT_DELAY_S", 0.0)
    b = bridge_mod.Bridge(None, None, None, SimpleNamespace(run_js=lambda _s: None), "1.1.1")
    b._update = object()
    return b


def test_apply_update_quits_the_whole_app(monkeypatch):
    quit_called = threading.Event()
    b = make_bridge(monkeypatch, lambda *_a: None)
    b._attach_shell(quit_app=quit_called.set)
    assert b.apply_update() == {"ok": True}
    assert quit_called.wait(2)


def test_failed_update_keeps_running_and_can_be_retried(monkeypatch):
    def boom(*_a):
        raise bridge_mod.updater.UpdateError("x")

    quit_called = threading.Event()
    b = make_bridge(monkeypatch, boom)
    b._attach_shell(quit_app=quit_called.set)
    assert b.apply_update()["error"] == "x"
    assert b.apply_update()["error"] == "x"
    assert not quit_called.wait(0.2)


def test_tray_icon_is_added_again_after_explorer_restart(monkeypatch):
    calls = []
    monkeypatch.setattr(tray, "shell32", SimpleNamespace(Shell_NotifyIconW=lambda op, _nid: calls.append(op) or 1))
    icon = tray.TrayIcon("t", None, lambda *_a: None, lambda: None, lambda: None)
    icon._nid = tray.NOTIFYICONDATAW()
    icon._wndproc(None, tray.WM_TASKBAR_CREATED, 0, 0)
    assert calls == [tray.NIM_ADD]
