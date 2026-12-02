"""Windows Core Audio helpers for Bluetooth audio devices.

Everything COM runs on one dedicated MTA worker thread (see `AudioService`),
so callers on any thread just submit work. Features:

* list render/capture endpoints with their device ContainerId (links an
  endpoint to a Bluetooth device), state, form factor, default roles
* set the default endpoint (IPolicyConfig — the same undocumented interface
  the Windows sound settings use)
* volume / mute (IAudioEndpointVolume)
* connect / disconnect a Bluetooth audio device: endpoint topology -> KS
  filter -> IKsControl with KSPROPSETID_BtAudio ONESHOT_RECONNECT/DISCONNECT,
  which is what the "Connect" button in the Windows sound settings does.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import logging
import sys
import threading
import uuid
from ctypes import POINTER, Structure, byref, c_float, c_int, c_longlong, c_ushort, c_void_p, sizeof
from ctypes.wintypes import BOOL, DWORD, LPCWSTR, UINT, ULONG
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

E_RENDER, E_CAPTURE, E_ALL = 0, 1, 2
ROLE_CONSOLE, ROLE_MULTIMEDIA, ROLE_COMMUNICATIONS = 0, 1, 2
STATE_ACTIVE, STATE_DISABLED, STATE_NOTPRESENT, STATE_UNPLUGGED = 1, 2, 4, 8
FORM_FACTORS = {0: "network", 1: "speakers", 2: "line", 3: "headphones", 4: "microphone", 5: "headset",
                6: "handset", 7: "digital", 8: "spdif", 9: "display", 10: "unknown"}


class AudioError(Exception):
    pass


@dataclass
class Endpoint:
    id: str
    name: str
    flow: str  # "render" | "capture"
    state: int
    container_id: str | None
    form_factor: str
    is_default: bool = False
    is_default_comm: bool = False
    volume: float | None = None
    muted: bool | None = None
    extra: dict = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.state == STATE_ACTIVE


class _Com:
    """COM interface definitions, built lazily on the worker thread."""

    def __init__(self) -> None:
        sys.coinit_flags = 0  # COINIT_MULTITHREADED for the thread importing comtypes
        import comtypes
        from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        self.comtypes = comtypes
        self.GUID = GUID

        class PROPERTYKEY(Structure):
            _fields_ = [("fmtid", GUID), ("pid", DWORD)]

        class PROPVARIANT(Structure):
            _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
                        ("p1", c_void_p), ("p2", c_void_p)]

        class IPropertyStore(IUnknown):
            _iid_ = GUID("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")
            _methods_ = [
                COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(DWORD), "c")),
                COMMETHOD([], HRESULT, "GetAt", (["in"], DWORD, "i"), (["out"], POINTER(PROPERTYKEY), "k")),
                COMMETHOD([], HRESULT, "GetValue", (["in"], POINTER(PROPERTYKEY), "k"), (["in"], POINTER(PROPVARIANT), "v")),
                COMMETHOD([], HRESULT, "SetValue", (["in"], POINTER(PROPERTYKEY), "k"), (["in"], POINTER(PROPVARIANT), "v")),
                COMMETHOD([], HRESULT, "Commit"),
            ]

        class IMMDevice(IUnknown):
            _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
            _methods_ = [
                COMMETHOD([], HRESULT, "Activate", (["in"], POINTER(GUID), "iid"), (["in"], DWORD, "ctx"),
                          (["in"], c_void_p, "params"), (["out"], POINTER(POINTER(IUnknown)), "out")),
                COMMETHOD([], HRESULT, "OpenPropertyStore", (["in"], DWORD, "access"),
                          (["out"], POINTER(POINTER(IPropertyStore)), "store")),
                COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(c_void_p), "id")),
                COMMETHOD([], HRESULT, "GetState", (["out"], POINTER(DWORD), "state")),
            ]

        class IMMDeviceCollection(IUnknown):
            _iid_ = GUID("{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}")
            _methods_ = [
                COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(UINT), "n")),
                COMMETHOD([], HRESULT, "Item", (["in"], UINT, "i"), (["out"], POINTER(POINTER(IMMDevice)), "dev")),
            ]

        class IMMDeviceEnumerator(IUnknown):
            _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            _methods_ = [
                COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], c_int, "flow"), (["in"], DWORD, "mask"),
                          (["out"], POINTER(POINTER(IMMDeviceCollection)), "col")),
                COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], c_int, "flow"), (["in"], c_int, "role"),
                          (["out"], POINTER(POINTER(IMMDevice)), "dev")),
                COMMETHOD([], HRESULT, "GetDevice", (["in"], LPCWSTR, "id"), (["out"], POINTER(POINTER(IMMDevice)), "dev")),
                COMMETHOD([], HRESULT, "RegisterEndpointNotificationCallback", (["in"], c_void_p, "cb")),
                COMMETHOD([], HRESULT, "UnregisterEndpointNotificationCallback", (["in"], c_void_p, "cb")),
            ]

        ctx_ptr = POINTER(GUID)

        class IAudioEndpointVolume(IUnknown):
            _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
            _methods_ = [
                COMMETHOD([], HRESULT, "RegisterControlChangeNotify", (["in"], c_void_p, "n")),
                COMMETHOD([], HRESULT, "UnregisterControlChangeNotify", (["in"], c_void_p, "n")),
                COMMETHOD([], HRESULT, "GetChannelCount", (["out"], POINTER(UINT), "n")),
                COMMETHOD([], HRESULT, "SetMasterVolumeLevel", (["in"], c_float, "db"), (["in"], ctx_ptr, "ctx")),
                COMMETHOD([], HRESULT, "SetMasterVolumeLevelScalar", (["in"], c_float, "v"), (["in"], ctx_ptr, "ctx")),
                COMMETHOD([], HRESULT, "GetMasterVolumeLevel", (["out"], POINTER(c_float), "db")),
                COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "v")),
                COMMETHOD([], HRESULT, "SetChannelVolumeLevel", (["in"], UINT, "c"), (["in"], c_float, "db"), (["in"], ctx_ptr, "ctx")),
                COMMETHOD([], HRESULT, "SetChannelVolumeLevelScalar", (["in"], UINT, "c"), (["in"], c_float, "v"), (["in"], ctx_ptr, "ctx")),
                COMMETHOD([], HRESULT, "GetChannelVolumeLevel", (["in"], UINT, "c"), (["out"], POINTER(c_float), "db")),
                COMMETHOD([], HRESULT, "GetChannelVolumeLevelScalar", (["in"], UINT, "c"), (["out"], POINTER(c_float), "v")),
                COMMETHOD([], HRESULT, "SetMute", (["in"], BOOL, "m"), (["in"], ctx_ptr, "ctx")),
                COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(BOOL), "m")),
                COMMETHOD([], HRESULT, "GetVolumeStepInfo", (["out"], POINTER(UINT), "s"), (["out"], POINTER(UINT), "n")),
                COMMETHOD([], HRESULT, "VolumeStepUp", (["in"], ctx_ptr, "ctx")),
                COMMETHOD([], HRESULT, "VolumeStepDown", (["in"], ctx_ptr, "ctx")),
                COMMETHOD([], HRESULT, "QueryHardwareSupport", (["out"], POINTER(DWORD), "m")),
                COMMETHOD([], HRESULT, "GetVolumeRange", (["out"], POINTER(c_float), "lo"), (["out"], POINTER(c_float), "hi"),
                          (["out"], POINTER(c_float), "step")),
            ]

        class IPolicyConfig(IUnknown):
            _iid_ = GUID("{F8679F50-850A-41CF-9C72-430F290290C8}")
            _methods_ = [
                COMMETHOD([], HRESULT, "GetMixFormat", (["in"], LPCWSTR, "d"), (["in"], c_void_p, "f")),
                COMMETHOD([], HRESULT, "GetDeviceFormat", (["in"], LPCWSTR, "d"), (["in"], BOOL, "b"), (["in"], c_void_p, "f")),
                COMMETHOD([], HRESULT, "ResetDeviceFormat", (["in"], LPCWSTR, "d")),
                COMMETHOD([], HRESULT, "SetDeviceFormat", (["in"], LPCWSTR, "d"), (["in"], c_void_p, "a"), (["in"], c_void_p, "b")),
                COMMETHOD([], HRESULT, "GetProcessingPeriod", (["in"], LPCWSTR, "d"), (["in"], BOOL, "b"),
                          (["in"], POINTER(c_longlong), "a"), (["in"], POINTER(c_longlong), "c")),
                COMMETHOD([], HRESULT, "SetProcessingPeriod", (["in"], LPCWSTR, "d"), (["in"], POINTER(c_longlong), "p")),
                COMMETHOD([], HRESULT, "GetShareMode", (["in"], LPCWSTR, "d"), (["in"], c_void_p, "m")),
                COMMETHOD([], HRESULT, "SetShareMode", (["in"], LPCWSTR, "d"), (["in"], c_void_p, "m")),
                COMMETHOD([], HRESULT, "GetPropertyValue", (["in"], LPCWSTR, "d"), (["in"], c_void_p, "k"), (["in"], c_void_p, "v")),
                COMMETHOD([], HRESULT, "SetPropertyValue", (["in"], LPCWSTR, "d"), (["in"], c_void_p, "k"), (["in"], c_void_p, "v")),
                COMMETHOD([], HRESULT, "SetDefaultEndpoint", (["in"], LPCWSTR, "d"), (["in"], c_int, "role")),
                COMMETHOD([], HRESULT, "SetEndpointVisibility", (["in"], LPCWSTR, "d"), (["in"], BOOL, "v")),
            ]

        class IKsControl(IUnknown):
            _iid_ = GUID("{28F54685-06FD-11D2-B27A-00A0C9223196}")
            _methods_ = [
                COMMETHOD([], HRESULT, "KsProperty", (["in"], c_void_p, "prop"), (["in"], ULONG, "plen"),
                          (["in"], c_void_p, "data"), (["in"], ULONG, "dlen"), (["out"], POINTER(ULONG), "ret")),
                COMMETHOD([], HRESULT, "KsMethod", (["in"], c_void_p, "m"), (["in"], ULONG, "ml"),
                          (["in"], c_void_p, "d"), (["in"], ULONG, "dl"), (["out"], POINTER(ULONG), "r")),
                COMMETHOD([], HRESULT, "KsEvent", (["in"], c_void_p, "e"), (["in"], ULONG, "el"),
                          (["in"], c_void_p, "d"), (["in"], ULONG, "dl"), (["out"], POINTER(ULONG), "r")),
            ]

        class IPart(IUnknown):
            _iid_ = GUID("{AE2DE0E4-5BCA-4F2D-AA46-5D13F8FDB3A9}")
            _methods_ = [
                COMMETHOD([], HRESULT, "GetName", (["out"], POINTER(c_void_p), "n")),
                COMMETHOD([], HRESULT, "GetLocalId", (["out"], POINTER(UINT), "i")),
                COMMETHOD([], HRESULT, "GetGlobalId", (["out"], POINTER(c_void_p), "g")),
                COMMETHOD([], HRESULT, "GetPartType", (["out"], POINTER(c_int), "t")),
                COMMETHOD([], HRESULT, "GetSubType", (["out"], POINTER(GUID), "s")),
                COMMETHOD([], HRESULT, "GetControlInterfaceCount", (["out"], POINTER(UINT), "n")),
                COMMETHOD([], HRESULT, "GetControlInterface", (["in"], UINT, "i"), (["out"], POINTER(c_void_p), "c")),
                COMMETHOD([], HRESULT, "EnumPartsIncoming", (["out"], POINTER(c_void_p), "p")),
                COMMETHOD([], HRESULT, "EnumPartsOutgoing", (["out"], POINTER(c_void_p), "p")),
                COMMETHOD([], HRESULT, "GetTopologyObject", (["out"], POINTER(c_void_p), "t")),
                COMMETHOD([], HRESULT, "Activate", (["in"], DWORD, "ctx"), (["in"], POINTER(GUID), "iid"),
                          (["out"], POINTER(POINTER(IUnknown)), "out")),
                COMMETHOD([], HRESULT, "RegisterControlChangeCallback", (["in"], POINTER(GUID), "g"), (["in"], c_void_p, "c")),
                COMMETHOD([], HRESULT, "UnregisterControlChangeCallback", (["in"], c_void_p, "c")),
            ]

        class IConnector(IUnknown):
            _iid_ = GUID("{9C2C4058-23F5-41DE-877A-DF3AF236A09E}")
            _methods_ = [
                COMMETHOD([], HRESULT, "GetType", (["out"], POINTER(c_int), "t")),
                COMMETHOD([], HRESULT, "GetDataFlow", (["out"], POINTER(c_int), "f")),
                COMMETHOD([], HRESULT, "ConnectTo", (["in"], c_void_p, "c")),
                COMMETHOD([], HRESULT, "Disconnect"),
                COMMETHOD([], HRESULT, "IsConnected", (["out"], POINTER(BOOL), "b")),
                COMMETHOD([], HRESULT, "GetConnectedTo", (["out"], POINTER(POINTER(IUnknown)), "c")),
                COMMETHOD([], HRESULT, "GetConnectorIdConnectedTo", (["out"], POINTER(c_void_p), "s")),
                COMMETHOD([], HRESULT, "GetDeviceIdConnectedTo", (["out"], POINTER(c_void_p), "s")),
            ]

        class IDeviceTopology(IUnknown):
            _iid_ = GUID("{2A07407E-6497-4A18-9787-32F79BD0D98F}")
            _methods_ = [
                COMMETHOD([], HRESULT, "GetConnectorCount", (["out"], POINTER(UINT), "n")),
                COMMETHOD([], HRESULT, "GetConnector", (["in"], UINT, "i"), (["out"], POINTER(POINTER(IConnector)), "c")),
                COMMETHOD([], HRESULT, "GetSubunitCount", (["out"], POINTER(UINT), "n")),
                COMMETHOD([], HRESULT, "GetSubunit", (["in"], UINT, "i"), (["out"], POINTER(c_void_p), "s")),
                COMMETHOD([], HRESULT, "GetPartById", (["in"], UINT, "i"), (["out"], POINTER(c_void_p), "p")),
                COMMETHOD([], HRESULT, "GetDeviceId", (["out"], POINTER(c_void_p), "s")),
                COMMETHOD([], HRESULT, "GetSignalPath", (["in"], c_void_p, "a"), (["in"], c_void_p, "b"),
                          (["in"], BOOL, "r"), (["out"], POINTER(c_void_p), "p")),
            ]

        class KSPROPERTY(Structure):
            _fields_ = [("Set", GUID), ("Id", ULONG), ("Flags", ULONG)]

        self.PROPERTYKEY, self.PROPVARIANT = PROPERTYKEY, PROPVARIANT
        self.IMMDevice, self.IMMDeviceEnumerator = IMMDevice, IMMDeviceEnumerator
        self.IAudioEndpointVolume, self.IPolicyConfig = IAudioEndpointVolume, IPolicyConfig
        self.IKsControl, self.IPart, self.IConnector, self.IDeviceTopology = IKsControl, IPart, IConnector, IDeviceTopology
        self.KSPROPERTY = KSPROPERTY
        self.enumerator = comtypes.CoCreateInstance(
            GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), interface=IMMDeviceEnumerator,
            clsctx=comtypes.CLSCTX_INPROC_SERVER)

        def pkey(fmtid: str, pid: int):
            return PROPERTYKEY(GUID(fmtid), pid)

        self.PKEY_FRIENDLY_NAME = pkey("{A45C254E-DF1C-4EFD-8020-67D146A850E0}", 14)
        self.PKEY_CONTAINER_ID = pkey("{8C7ED206-3F8A-4827-B3AB-AE9E1FAEFC6C}", 2)
        self.PKEY_FORM_FACTOR = pkey("{1DA5D803-D492-4EDD-8C23-E0C0FFEE7F0E}", 0)
        self.PKEY_ADAPTER_NAME = pkey("{026E516E-B814-414B-83CD-856D6FEF4822}", 2)
        self.KSPROPSETID_BT_AUDIO = GUID("{7FA06C40-B8F6-4C7E-8556-E8C33A12E54D}")

    # -------------------------------------------------------------- helpers

    @staticmethod
    def take_wstr(ptr: int | None) -> str:
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            ctypes.windll.ole32.CoTaskMemFree(ctypes.c_void_p(ptr))

    def prop(self, store, key):
        pv = self.PROPVARIANT()
        store.GetValue(byref(key), byref(pv))
        try:
            if pv.vt == 31 and pv.p1:  # VT_LPWSTR
                return ctypes.wstring_at(pv.p1)
            if pv.vt == 72 and pv.p1:  # VT_CLSID
                raw = ctypes.string_at(pv.p1, 16)
                return "{" + str(uuid.UUID(bytes_le=raw)).upper() + "}"
            if pv.vt == 19:  # VT_UI4
                return pv.p1 & 0xFFFFFFFF if pv.p1 is not None else 0
            return None
        finally:
            ctypes.oledll.ole32.PropVariantClear(byref(pv))

    def device_id(self, dev) -> str:
        return self.take_wstr(dev.GetId())


class AudioService:
    """Runs all Core Audio work on one MTA thread; methods are thread-safe."""

    def __init__(self) -> None:
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio")
        self._com: _Com | None = None
        self._lock = threading.Lock()

    def _c(self) -> _Com:
        if self._com is None:
            self._com = _Com()
        return self._com

    def call(self, fn, *args, timeout: float = 10.0):
        return self._pool.submit(fn, *args).result(timeout)

    # ------------------------------------------------------------ queries

    def list_endpoints(self) -> list[Endpoint]:
        return self.call(self._list_endpoints)

    def _list_endpoints(self) -> list[Endpoint]:
        c = self._c()
        defaults: dict[tuple[int, int], str] = {}
        for flow in (E_RENDER, E_CAPTURE):
            for role in (ROLE_MULTIMEDIA, ROLE_COMMUNICATIONS):
                try:
                    defaults[(flow, role)] = c.device_id(c.enumerator.GetDefaultAudioEndpoint(flow, role))
                except Exception:  # noqa: BLE001 — no default device for this flow
                    pass
        out: list[Endpoint] = []
        for flow, flow_name in ((E_RENDER, "render"), (E_CAPTURE, "capture")):
            col = c.enumerator.EnumAudioEndpoints(flow, STATE_ACTIVE | STATE_UNPLUGGED)
            for i in range(col.GetCount()):
                dev = col.Item(i)
                try:
                    dev_id = c.device_id(dev)
                    store = dev.OpenPropertyStore(0)
                    ff = c.prop(store, c.PKEY_FORM_FACTOR)
                    ep = Endpoint(
                        id=dev_id,
                        name=c.prop(store, c.PKEY_FRIENDLY_NAME) or "",
                        flow=flow_name,
                        state=dev.GetState(),
                        container_id=c.prop(store, c.PKEY_CONTAINER_ID),
                        form_factor=FORM_FACTORS.get(ff if isinstance(ff, int) else 10, "unknown"),
                        is_default=defaults.get((flow, ROLE_MULTIMEDIA)) == dev_id,
                        is_default_comm=defaults.get((flow, ROLE_COMMUNICATIONS)) == dev_id,
                    )
                    ep.extra["adapter"] = c.prop(store, c.PKEY_ADAPTER_NAME) or ""
                    if ep.active:
                        vol = self._volume_iface(dev)
                        ep.volume = round(vol.GetMasterVolumeLevelScalar(), 3)
                        ep.muted = bool(vol.GetMute())
                    out.append(ep)
                except Exception as exc:  # noqa: BLE001 — skip odd endpoints
                    log.debug("endpoint %d skipped: %s", i, exc)
        return out

    def _volume_iface(self, dev):
        c = self._c()
        unk = dev.Activate(byref(c.IAudioEndpointVolume._iid_), 0x17, None)
        return unk.QueryInterface(c.IAudioEndpointVolume)

    # ------------------------------------------------------------ actions

    def set_default(self, endpoint_id: str, communications: bool = True) -> None:
        self.call(self._set_default, endpoint_id, communications)

    def _set_default(self, endpoint_id: str, communications: bool) -> None:
        c = self._c()
        policy = c.comtypes.CoCreateInstance(
            c.GUID("{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}"), interface=c.IPolicyConfig,
            clsctx=c.comtypes.CLSCTX_ALL)
        roles = (ROLE_CONSOLE, ROLE_MULTIMEDIA) + ((ROLE_COMMUNICATIONS,) if communications else ())
        for role in roles:
            policy.SetDefaultEndpoint(endpoint_id, role)

    def set_volume(self, endpoint_id: str, level: float | None = None, mute: bool | None = None) -> None:
        self.call(self._set_volume, endpoint_id, level, mute)

    def _set_volume(self, endpoint_id: str, level: float | None, mute: bool | None) -> None:
        c = self._c()
        vol = self._volume_iface(c.enumerator.GetDevice(endpoint_id))
        if level is not None:
            vol.SetMasterVolumeLevelScalar(max(0.0, min(1.0, float(level))), None)
        if mute is not None:
            vol.SetMute(bool(mute), None)

    def bt_connect(self, endpoint_id: str, connect: bool) -> None:
        """ONESHOT_RECONNECT / ONESHOT_DISCONNECT on the endpoint's Bluetooth KS filter."""
        self.call(self._bt_connect, endpoint_id, connect, timeout=20.0)

    def _ks_control(self, endpoint_id: str):
        """IKsControl of the Bluetooth KS filter behind an endpoint.

        endpoint -> IDeviceTopology -> connector 0 -> id of the device it is
        connected to ("{2}.\\\\?\\bthenum#..." for Bluetooth audio) -> IMMDevice for
        that filter -> Activate(IKsControl). Refuses non-Bluetooth filters so a
        Bluetooth property set is never sent to e.g. the built-in sound card.
        """
        c = self._c()
        dev = c.enumerator.GetDevice(endpoint_id)
        topo = dev.Activate(byref(c.IDeviceTopology._iid_), 0x17, None).QueryInterface(c.IDeviceTopology)
        connector = topo.GetConnector(0)
        filter_id = c.take_wstr(connector.GetDeviceIdConnectedTo())
        if "bthenum#" not in filter_id.lower() and "bthhfenum#" not in filter_id.lower():
            raise AudioError("not a Bluetooth audio endpoint")
        filter_dev = c.enumerator.GetDevice(filter_id)
        return filter_dev.Activate(byref(c.IKsControl._iid_), 0x17, None).QueryInterface(c.IKsControl)

    def ks_available(self, endpoint_id: str) -> bool:
        def probe() -> bool:
            try:
                self._ks_control(endpoint_id)
                return True
            except Exception as exc:  # noqa: BLE001
                log.debug("no KS control for endpoint: %s", exc)
                return False
        return self.call(probe)

    def _bt_connect(self, endpoint_id: str, connect: bool) -> None:
        c = self._c()
        ks = self._ks_control(endpoint_id)
        prop = c.KSPROPERTY(c.KSPROPSETID_BT_AUDIO, 0 if connect else 1, 0x1)  # KSPROPERTY_TYPE_GET
        try:
            ks.KsProperty(ctypes.addressof(prop), sizeof(prop), None, 0)
        except Exception as exc:  # noqa: BLE001
            raise AudioError(str(exc)) from exc

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)
