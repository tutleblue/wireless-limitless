"""RFCOMM (Bluetooth serial) link via WinRT StreamSocket, for vendor modules.

Opens the service identified by a UUID on an already paired classic device,
runs a read loop that hands raw chunks to a callback, and serialises writes.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable

from winrt.windows.devices.bluetooth import BluetoothCacheMode, BluetoothDevice
from winrt.windows.devices.bluetooth.rfcomm import RfcommServiceId
from winrt.windows.networking.sockets import StreamSocket
from winrt.windows.storage.streams import Buffer, InputStreamOptions

from .bt import masked

log = logging.getLogger(__name__)

READ_CHUNK = 4096
CONNECT_TIMEOUT_S = 12.0
WRITE_TIMEOUT_S = 5.0


class RfcommError(Exception):
    pass


class RfcommLink:
    def __init__(self, on_data: Callable[[bytes], None], on_closed: Callable[[], None] | None = None):
        self._on_data = on_data
        self._on_closed = on_closed
        self._socket: StreamSocket | None = None
        self._reader: asyncio.Task | None = None
        self._write_lock = asyncio.Lock()
        self._closing = False
        self.service_uuid: str | None = None

    @property
    def open(self) -> bool:
        return self._socket is not None

    async def connect(self, address: int, service_uuids: list[str]) -> str:
        """Connect to the first of `service_uuids` the device offers; returns it."""
        device = await BluetoothDevice.from_bluetooth_address_async(address)
        if device is None:
            raise RfcommError("device not found")
        try:
            last_error: Exception | None = None
            for service_uuid in service_uuids:
                sid = RfcommServiceId.from_uuid(uuid.UUID(service_uuid))
                result = await device.get_rfcomm_services_for_id_with_cache_mode_async(sid, BluetoothCacheMode.UNCACHED)
                services = list(result.services)
                if not services:
                    continue
                service = services[0]
                sock = StreamSocket()
                try:
                    await asyncio.wait_for(
                        sock.connect_async(service.connection_host_name, service.connection_service_name),
                        CONNECT_TIMEOUT_S)
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    sock.close()
                    continue
                self._socket = sock
                self.service_uuid = service_uuid
                self._closing = False
                self._reader = asyncio.ensure_future(self._read_loop())
                log.info("rfcomm %s connected to %s", service_uuid[:8], masked(address))
                return service_uuid
            raise RfcommError(f"no usable RFCOMM service ({last_error or 'not offered'})")
        finally:
            device.close()

    async def _read_loop(self) -> None:
        sock = self._socket
        try:
            while sock is not None and not self._closing:
                buf = Buffer(READ_CHUNK)
                result = await sock.input_stream.read_async(buf, READ_CHUNK, InputStreamOptions.PARTIAL)
                data = bytes(memoryview(result))
                if not data:
                    break  # remote closed
                try:
                    self._on_data(data)
                except Exception:  # noqa: BLE001 — a parser bug must not kill the link
                    log.exception("rfcomm data handler failed")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if not self._closing:
                log.info("rfcomm read ended: %s", exc)
        finally:
            if not self._closing:
                await self.close()
                if self._on_closed:
                    self._on_closed()

    async def send(self, data: bytes) -> None:
        sock = self._socket
        if sock is None:
            raise RfcommError("not connected")
        async with self._write_lock:
            buf = Buffer(len(data))
            buf.length = len(data)
            memoryview(buf)[:] = data
            try:
                await asyncio.wait_for(sock.output_stream.write_async(buf), WRITE_TIMEOUT_S)
                await asyncio.wait_for(sock.output_stream.flush_async(), WRITE_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001
                raise RfcommError(f"write failed: {exc}") from exc

    async def close(self) -> None:
        self._closing = True
        sock, self._socket = self._socket, None
        reader, self._reader = self._reader, None
        if reader is not None and reader is not asyncio.current_task():
            reader.cancel()
        if sock is not None:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
