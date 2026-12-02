"""Plugin interfaces shared by every vendor module.

A plugin decides whether it can drive a paired device (`match`) and creates a
session. Sessions run on the app's asyncio loop, expose a JSON snapshot for
the UI and accept whitelisted actions. Most brands render with the generic
"schema" UI (noise / eq / toggles cards); QCY keeps its dedicated screens.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from ..win.bt import BtDevice

log = logging.getLogger(__name__)


class VendorError(Exception):
    """Carries a short Korean message that can be shown to the user."""


class VendorPlugin(ABC):
    id: str = ""
    name: str = ""
    experimental: bool = True
    ui: str = "schema"  # "schema" | "qcy"

    @abstractmethod
    def match(self, dev: BtDevice) -> bool: ...

    @abstractmethod
    def create(self, dev: BtDevice, emit: Callable[[], None]) -> VendorSession: ...

    def describe(self) -> dict:
        return {"id": self.id, "name": self.name, "experimental": self.experimental, "ui": self.ui}


class VendorSession(ABC):
    ACTIONS: frozenset[str] = frozenset()

    def __init__(self, plugin: VendorPlugin, dev: BtDevice, emit: Callable[[], None]):
        self.plugin = plugin
        self.dev = dev
        self._emit = emit
        self.status = "idle"  # idle | connecting | connected | error | stopped
        self.message: str | None = None

    def changed(self) -> None:
        self._emit()

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    def snapshot(self) -> dict: ...

    async def invoke(self, action: str, args: list) -> Any:
        if action not in self.ACTIONS:
            raise VendorError("지원하지 않는 동작이에요.")
        return await getattr(self, action)(*args)


class SchemaSession(VendorSession):
    """Base for brands rendered with the generic cards.

    Subclasses fill `caps` (what to render) and keep `state` current:
      caps  = {"battery": bool, "noise": {"modes": [...], "levels": {...}} | None,
               "eq": {"presets": [...]} | None, "toggles": [{"key", "label"}], "note": str}
      state = {"battery": {...} | None, "noise": {"mode", "level"} | None,
               "eq": {"preset"} | None, "toggles": {key: bool}}
    """

    ACTIONS = frozenset({"set_noise", "set_eq", "set_toggle", "refresh"})

    def __init__(self, plugin: VendorPlugin, dev: BtDevice, emit: Callable[[], None]):
        super().__init__(plugin, dev, emit)
        self.caps: dict = {"battery": False, "noise": None, "eq": None, "toggles": [], "note": ""}
        self.state: dict = {"battery": None, "noise": None, "eq": None, "toggles": {}}
        self._task: asyncio.Task | None = None

    def snapshot(self) -> dict:
        return {"status": self.status, "message": self.message, "caps": self.caps, "state": self.state}

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        self.status, self.message = "connecting", None
        self.changed()
        try:
            await self.open()
            self.status = "connected"
            self.changed()
            await self.refresh()
        except VendorError as exc:
            self.status, self.message = "error", str(exc)
            self.changed()
        except Exception as exc:  # noqa: BLE001 — never crash the hub
            log.warning("%s session failed: %s", self.plugin.id, exc)
            self.status, self.message = "error", "기기 전용 기능에 연결하지 못했어요."
            self.changed()

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        try:
            await self.close()
        except Exception:  # noqa: BLE001
            pass
        self.status = "stopped"
        self.changed()

    async def open(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        return None

    async def refresh(self) -> None:
        return None

    async def set_noise(self, mode: str, level: int | None = None) -> None:
        raise VendorError("이 기기는 소음 제어를 지원하지 않아요.")

    async def set_eq(self, preset: str) -> None:
        raise VendorError("이 기기는 이퀄라이저를 지원하지 않아요.")

    async def set_toggle(self, key: str, on: bool) -> None:
        raise VendorError("지원하지 않는 설정이에요.")

    def require_connected(self) -> None:
        if self.status != "connected":
            raise VendorError("기기 전용 기능이 아직 연결되지 않았어요.")
