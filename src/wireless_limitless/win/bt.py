"""WinRT Bluetooth services: paired devices, battery, SDP/GATT info, discovery,
pairing and unpairing. All coroutines run on the app's asyncio (BLE) loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

import winrt.system as wsys
from winrt.windows.devices.bluetooth import (
    BluetoothCacheMode,
    BluetoothConnectionStatus,
    BluetoothDevice,
    BluetoothLEDevice,
)
from winrt.windows.devices.enumeration import (
    DeviceInformation,
    DeviceInformationKind,
    DevicePairingKinds,
    DevicePairingResultStatus,
    DeviceUnpairingResultStatus,
)

log = logging.getLogger(__name__)

P_CONTAINER = "System.Devices.Aep.ContainerId"
P_CONNECTED = "System.Devices.Aep.IsConnected"
P_BATTERY = "{104EA319-6EE2-4701-BD47-8DDBF425BBE5} 2"  # DEVPKEY_Bluetooth_Battery (DEVPROP_TYPE_BYTE)
AEP_PROPS = [P_CONTAINER, P_CONNECTED]

CLASSIC_PROTOCOL = "{E0CBF06C-CD8B-4647-BB8A-263B43F0F974}"
LE_PROTOCOL = "{BB7BB05E-5972-42B5-94FC-76EAA7084D49}"

# Bluetooth Class of Device -> coarse kind used for icons and feature gating.
_MAJOR_KIND = {1: "computer", 2: "phone", 3: "network", 5: "input", 6: "imaging", 7: "wearable", 8: "toy", 9: "health"}
_AUDIO_MINOR = {1: "headset", 2: "handsfree", 4: "microphone", 5: "speaker", 6: "headphones", 7: "speaker",
                8: "car", 10: "speaker", 11: "speaker"}


def format_address(addr: int) -> str:
    h = f"{addr:012X}"
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


def masked(addr: int | str | None) -> str:
    if addr is None:
        return "-"
    text = format_address(addr) if isinstance(addr, int) else addr
    parts = text.split(":")
    return ":".join(["**"] * 4 + parts[-2:]) if len(parts) == 6 else "**"


def _prop(info, key: str, unbox: Callable):
    try:
        props = info.properties
        if not props.has_key(key):
            return None
        value = props.lookup(key)
        return None if value is None else unbox(value)
    except Exception:  # noqa: BLE001 — property missing or of another type
        return None


def _kind_from_cod(major: int, minor: int, name: str) -> str:
    if major == 4:  # audio/video
        kind = _AUDIO_MINOR.get(minor, "audio")
        lowered = name.lower()
        if kind in ("headset", "headphones", "handsfree") and any(k in lowered for k in ("buds", "pods", "earbud", " ear", "freebuds", "wf-")):
            return "earbuds"
        return "headphones" if kind in ("headset", "handsfree") else kind
    if major == 5:
        return "keyboard" if minor & 0x10 else ("mouse" if minor & 0x20 else "input")
    return _MAJOR_KIND.get(major, "other")


@dataclass
class BtDevice:
    key: str  # "bt-<classic address hex>" or "le-<le address hex>" for LE-only devices
    name: str
    address: int | None = None  # classic address
    le_address: int | None = None
    kind: str = "other"
    connected: bool = False
    le_connected: bool = False
    container_id: str | None = None
    le_container_id: str | None = None
    rfcomm_uuids: list[str] = field(default_factory=list)
    gatt_uuids: list[str] = field(default_factory=list)
    classic_id: str | None = None
    le_id: str | None = None
    battery: int | None = None

    @property
    def any_connected(self) -> bool:
        return self.connected or self.le_connected


class BtService:
    def __init__(self) -> None:
        self._sdp_cache: dict[str, list[str]] = {}
        self._gatt_cache: dict[str, list[str]] = {}
        self._cod_cache: dict[str, tuple[int, int, int]] = {}

    # ----------------------------------------------------------- paired list

    async def list_paired(self) -> list[BtDevice]:
        classic = await DeviceInformation.find_all_async_aqs_filter_and_additional_properties(
            BluetoothDevice.get_device_selector_from_pairing_state(True), AEP_PROPS)
        le = await DeviceInformation.find_all_async_aqs_filter_and_additional_properties(
            BluetoothLEDevice.get_device_selector_from_pairing_state(True), AEP_PROPS)

        devices: dict[str, BtDevice] = {}
        for info in classic:
            dev = await self._classic(info)
            if dev is not None:
                devices[dev.key] = dev
        for info in le:
            await self._merge_le(info, devices)
        return list(devices.values())

    async def _classic(self, info) -> BtDevice | None:
        cached = self._cod_cache.get(info.id)
        if cached is None:
            bt = await BluetoothDevice.from_id_async(info.id)
            if bt is None:
                return None
            cod = bt.class_of_device
            cached = (bt.bluetooth_address, cod.major_class, cod.minor_class)
            self._cod_cache[info.id] = cached
            bt.close()
        address, major, minor = cached
        name = info.name or format_address(address)
        dev = BtDevice(
            key=f"bt-{address:012x}", name=name, address=address,
            kind=_kind_from_cod(int(major), int(minor), name),
            connected=bool(_prop(info, P_CONNECTED, wsys.unbox_boolean)),
            container_id=_guid(_prop(info, P_CONTAINER, wsys.unbox_guid)),
            classic_id=info.id,
        )
        dev.rfcomm_uuids = await self._sdp(info.id)
        return dev

    async def _merge_le(self, info, devices: dict[str, BtDevice]) -> None:
        le = await BluetoothLEDevice.from_id_async(info.id)
        if le is None:
            return
        address = le.bluetooth_address
        name = info.name or le.name or format_address(address)
        le.close()
        container = _guid(_prop(info, P_CONTAINER, wsys.unbox_guid))
        connected = bool(_prop(info, P_CONNECTED, wsys.unbox_boolean))
        bare = name.removeprefix("LE-").removeprefix("LE_").strip().lower()
        target = next((d for d in devices.values() if container and d.container_id == container), None) or \
            next((d for d in devices.values() if d.name.strip().lower() == bare), None)
        if target is None:
            target = BtDevice(key=f"le-{address:012x}", name=name, kind="other")
            devices[target.key] = target
        target.le_address = address
        target.le_connected = connected
        target.le_container_id = container
        target.le_id = info.id
        target.gatt_uuids = await self._gatt(info.id)

    async def _sdp(self, device_id: str) -> list[str]:
        if device_id not in self._sdp_cache:
            uuids: list[str] = []
            try:
                bt = await BluetoothDevice.from_id_async(device_id)
                res = await bt.get_rfcomm_services_with_cache_mode_async(BluetoothCacheMode.CACHED)
                uuids = sorted({str(s.service_id.uuid).lower() for s in res.services})
                bt.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("sdp lookup failed: %s", exc)
            self._sdp_cache[device_id] = uuids
        return self._sdp_cache[device_id]

    async def _gatt(self, device_id: str) -> list[str]:
        if device_id not in self._gatt_cache:
            uuids: list[str] = []
            try:
                le = await BluetoothLEDevice.from_id_async(device_id)
                res = await le.get_gatt_services_with_cache_mode_async(BluetoothCacheMode.CACHED)
                uuids = sorted({str(s.uuid).lower() for s in res.services})
                le.close()
            except Exception as exc:  # noqa: BLE001
                log.debug("gatt lookup failed: %s", exc)
            self._gatt_cache[device_id] = uuids
        return self._gatt_cache[device_id]

    def forget_cache(self, device_id: str | None = None) -> None:
        for cache in (self._sdp_cache, self._gatt_cache, self._cod_cache):
            if device_id is None:
                cache.clear()
            else:
                cache.pop(device_id, None)

    # --------------------------------------------------------------- battery

    async def battery(self, container_ids: list[str]) -> int | None:
        """Battery % Windows reports for any devnode in the given containers."""
        best: int | None = None
        for cid in {c for c in container_ids if c}:
            try:
                nodes = await DeviceInformation.find_all_async_with_kind_aqs_filter_and_additional_properties(
                    f'System.Devices.ContainerId:="{cid}"', [P_BATTERY], DeviceInformationKind.DEVICE)
            except Exception as exc:  # noqa: BLE001
                log.debug("battery query failed: %s", exc)
                continue
            for node in nodes:
                level = _prop(node, P_BATTERY, wsys.unbox_uint8)
                if level is not None and 0 < level <= 100:
                    best = level if best is None else max(best, level)
        return best

    # ------------------------------------------------------ discovery/pairing

    async def discover(self, seconds: float, on_found: Callable[[dict], None]) -> None:
        """Scan for nearby unpaired classic and LE devices (names only)."""
        seen: set[str] = set()
        watchers = []
        for aqs, transport in ((BluetoothDevice.get_device_selector_from_pairing_state(False), "classic"),
                               (BluetoothLEDevice.get_device_selector_from_pairing_state(False), "le")):
            watcher = DeviceInformation.create_watcher_aqs_filter_and_additional_properties(aqs, AEP_PROPS)

            def added(_w, info, transport=transport):
                if not info.name or info.id in seen:
                    return
                seen.add(info.id)
                on_found({"id": info.id, "name": info.name, "transport": transport})

            watcher.add_added(added)
            watcher.add_updated(lambda _w, _u: None)
            watcher.add_removed(lambda _w, _u: None)
            watcher.start()
            watchers.append(watcher)
        try:
            await asyncio.sleep(seconds)
        finally:
            for watcher in watchers:
                try:
                    watcher.stop()
                except Exception:  # noqa: BLE001
                    pass

    async def pair(self, device_id: str) -> tuple[bool, str]:
        info = await DeviceInformation.create_from_id_async(device_id)
        custom = info.pairing.custom

        def on_request(_sender, args):
            # Headphones/speakers use "Just Works" (ConfirmOnly); accept that only.
            if args.pairing_kind == DevicePairingKinds.CONFIRM_ONLY:
                args.accept()

        token = custom.add_pairing_requested(on_request)
        try:
            result = await custom.pair_async(DevicePairingKinds.CONFIRM_ONLY)
        finally:
            custom.remove_pairing_requested(token)
        status = result.status
        ok = status in (DevicePairingResultStatus.PAIRED, DevicePairingResultStatus.ALREADY_PAIRED)
        return ok, _enum_name(status)

    async def unpair(self, device_id: str) -> tuple[bool, str]:
        info = await DeviceInformation.create_from_id_async(device_id)
        result = await info.pairing.unpair_async()
        ok = result.status in (DeviceUnpairingResultStatus.UNPAIRED, DeviceUnpairingResultStatus.ALREADY_UNPAIRED)
        return ok, _enum_name(result.status)

    @staticmethod
    async def is_connected(address: int) -> bool:
        bt = await BluetoothDevice.from_bluetooth_address_async(address)
        if bt is None:
            return False
        try:
            return bt.connection_status == BluetoothConnectionStatus.CONNECTED
        finally:
            bt.close()


def _guid(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip("{}").upper()
    return "{" + text + "}" if text and text != "00000000-0000-0000-0000-000000000000" else None


def _enum_name(value) -> str:
    return getattr(value, "name", str(value))
