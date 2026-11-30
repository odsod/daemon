"""Find, mount and eject recorders over the udisks2 system bus.

The protocol is small so the service can be tested with a fake. The D-Bus
version reads only object properties; a file is read only after a set-up
serial in config matched (ADR-0026 "Find").
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from dbus_fast import BusType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.errors import DBusFastError

SERVICE = "org.freedesktop.UDisks2"
ROOT = "/org/freedesktop/UDisks2"
OBJECT_MANAGER = "org.freedesktop.DBus.ObjectManager"
BLOCK = "org.freedesktop.UDisks2.Block"
DRIVE = "org.freedesktop.UDisks2.Drive"
FILESYSTEM = "org.freedesktop.UDisks2.Filesystem"
OPTIONS = {"auth.no_user_interaction": Variant("b", True)}


class UdisksError(RuntimeError):
    """The system bus or udisks refused an operation."""


@dataclass(frozen=True)
class Candidate:
    """One block device with a filesystem on a drive."""

    serial: str
    block: str
    drive: str
    mount: Path | None = None


class Udisks(Protocol):
    async def candidates(self) -> list[Candidate]: ...

    async def changed(self) -> None: ...

    async def mount(self, candidate: Candidate) -> Path: ...

    async def unmount(self, candidate: Candidate) -> None: ...

    async def power_off(self, candidate: Candidate) -> None: ...

    async def close(self) -> None: ...


def _value(properties: dict[str, Any], name: str) -> Any:
    variant = properties.get(name)
    return variant.value if isinstance(variant, Variant) else variant


def _path(value: Any) -> Path | None:
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value).rstrip(b"\x00")
        return Path(os.fsdecode(raw)) if raw else None
    if isinstance(value, str):
        raw = value.rstrip("\x00")
        return Path(raw) if raw else None
    return None


def already_mounted(error: BaseException) -> bool:
    return "AlreadyMounted" in str(error)


class DBusUdisks:
    """The real source: ``GetManagedObjects`` and the ObjectManager signals."""

    def __init__(self) -> None:
        self._bus: MessageBus | None = None
        self._manager: Any = None
        self._changed = asyncio.Event()

    async def _connect(self) -> MessageBus:
        if self._bus is None:
            bus: MessageBus | None = None
            try:
                bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
                info = await bus.introspect(SERVICE, ROOT)
                proxy = bus.get_proxy_object(SERVICE, ROOT, info)
                manager = cast(Any, proxy.get_interface(OBJECT_MANAGER))
                manager.on_interfaces_added(self._wake)
                manager.on_interfaces_removed(self._wake)
            except (DBusFastError, OSError) as error:
                if bus is not None:
                    bus.disconnect()
                raise UdisksError(str(error)) from error
            self._bus, self._manager = bus, manager
        return self._bus

    def _wake(self, path: object, *args: object) -> None:
        if isinstance(path, str) and path.startswith(f"{ROOT}/jobs/"):
            return
        self._changed.set()

    async def candidates(self) -> list[Candidate]:
        await self._connect()
        self._changed.clear()
        try:
            objects = await self._manager.call_get_managed_objects()
        except DBusFastError as error:
            raise UdisksError(str(error)) from error
        drives = {
            path: interfaces[DRIVE]
            for path, interfaces in objects.items()
            if DRIVE in interfaces
        }
        found = []
        for path, interfaces in objects.items():
            block = interfaces.get(BLOCK)
            filesystem = interfaces.get(FILESYSTEM)
            if block is None or filesystem is None:
                continue
            drive_path = _value(block, "Drive")
            drive = drives.get(drive_path) if isinstance(drive_path, str) else None
            if drive is None:
                continue
            serial = _value(drive, "Serial")
            if not isinstance(serial, str) or not serial:
                continue
            mounts = [_path(item) for item in _value(filesystem, "MountPoints") or []]
            mount = next((item for item in mounts if item is not None), None)
            found.append(Candidate(serial, path, drive_path, mount))
        return found

    async def mount(self, candidate: Candidate) -> Path:
        if candidate.mount is not None:
            return candidate.mount
        try:
            interface = await self._filesystem(candidate.block)
            result = await interface.call_mount(OPTIONS)
        except DBusFastError as error:
            if already_mounted(error):
                mounts = await self._mounts(candidate.block)
                if mounts is not None:
                    return mounts
            raise UdisksError(str(error)) from error
        path = _path(result)
        if path is None:
            raise UdisksError(f"udisks returned no mount point for {candidate.block}")
        return path

    async def unmount(self, candidate: Candidate) -> None:
        try:
            interface = await self._filesystem(candidate.block)
            await interface.call_unmount(OPTIONS)
        except DBusFastError as error:
            raise UdisksError(str(error)) from error

    async def power_off(self, candidate: Candidate) -> None:
        try:
            bus = await self._connect()
            info = await bus.introspect(SERVICE, candidate.drive)
            proxy = bus.get_proxy_object(SERVICE, candidate.drive, info)
            interface = cast(Any, proxy.get_interface(DRIVE))
            await interface.call_power_off(OPTIONS)
        except DBusFastError as error:
            raise UdisksError(str(error)) from error

    async def _filesystem(self, block: str) -> Any:
        bus = await self._connect()
        info = await bus.introspect(SERVICE, block)
        proxy = bus.get_proxy_object(SERVICE, block, info)
        return cast(Any, proxy.get_interface(FILESYSTEM))

    async def _mounts(self, block: str) -> Path | None:
        try:
            interface = await self._filesystem(block)
            values = await interface.get_mount_points()
        except DBusFastError as error:
            raise UdisksError(str(error)) from error
        for value in values or []:
            path = _path(value)
            if path is not None:
                return path
        return None

    async def changed(self) -> None:
        await self._connect()
        await self._changed.wait()

    async def close(self) -> None:
        if self._bus is not None:
            self._bus.disconnect()
            self._bus = None
            self._manager = None
