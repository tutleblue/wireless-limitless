"""Optional "start with Windows" via the per-user Run key (installed exe only)."""

from __future__ import annotations

import winreg

from . import config, paths

_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_NAME = config.APP_ID


def available() -> bool:
    return paths.install_dir() is not None


def _command() -> str:
    folder = paths.install_dir()
    assert folder is not None
    return f'"{folder / config.EXE_NAME}" --tray'


def enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
            value, _ = winreg.QueryValueEx(key, _NAME)
            return bool(value)
    except OSError:
        return False


def set_enabled(on: bool) -> None:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            if not available():
                raise OSError("not installed")
            winreg.SetValueEx(key, _NAME, 0, winreg.REG_SZ, _command())
        else:
            try:
                winreg.DeleteValue(key, _NAME)
            except FileNotFoundError:
                pass
