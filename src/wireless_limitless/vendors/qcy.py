"""QCY plugin: wraps the verified HT08 DeviceController (BLE, service 0xA001)."""

from __future__ import annotations

from collections.abc import Callable

from ..controller import CommandError, DeviceController
from ..storage import Storage
from ..transport import TransportError
from ..win.bt import BtDevice
from .base import VendorError, VendorPlugin, VendorSession

QCY_RFCOMM_UUID = "00007033-0000-1000-8000-00805f9b34fb"


class QcyPlugin(VendorPlugin):
    id = "qcy"
    name = "QCY"
    experimental = False
    ui = "qcy"

    def __init__(self, storage: Storage):
        self._storage = storage

    def match(self, dev: BtDevice) -> bool:
        return dev.name.upper().startswith("QCY") or QCY_RFCOMM_UUID in dev.rfcomm_uuids

    def create(self, dev: BtDevice, emit: Callable[[], None]) -> VendorSession:
        return QcySession(self, dev, emit, self._storage)


class QcySession(VendorSession):
    ACTIONS = frozenset({
        "set_anc", "set_eq_preset", "set_eq_custom", "set_balance", "set_toggle", "set_wear",
        "set_tone_volume", "set_auto_off", "set_disconnect_off", "set_touch", "rename", "find",
        "reconnect", "reset_default", "factory_reset", "refresh",
    })

    def __init__(self, plugin: QcyPlugin, dev: BtDevice, emit: Callable[[], None], storage: Storage):
        super().__init__(plugin, dev, emit)
        self._ctrl = DeviceController(storage, self._on_state, target_classic=dev.address, target_le=dev.le_address)
        self._snap = self._ctrl.snapshot()

    def _on_state(self, snap: dict) -> None:
        self._snap = snap
        self.changed()

    async def start(self) -> None:
        await self._ctrl.start()

    async def stop(self) -> None:
        await self._ctrl.stop()

    def snapshot(self) -> dict:
        raw = self._snap["status"]
        status = "connected" if raw == "connected" else ("connecting" if raw in ("idle", "searching", "connecting", "syncing") else "error")
        return {"status": status, "message": self._snap.get("message"), "state": self._snap}

    async def invoke(self, action: str, args: list):
        if action not in self.ACTIONS:
            raise VendorError("지원하지 않는 동작이에요.")
        try:
            if action == "refresh":
                return await self._ctrl.refresh(light=True)
            return await getattr(self._ctrl, action)(*args)
        except CommandError as exc:
            raise VendorError(str(exc)) from exc
        except TransportError as exc:
            raise VendorError("이어버드 제어 연결이 끊겼어요. 잠시 후 다시 시도해 주세요.") from exc
