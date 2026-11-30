"""One recorder run: mount, import each file, eject, and notify (ADR-0026)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from odsod_daemon.components.recorder import profiles
from odsod_daemon.components.recorder.config import Device, RecorderConfig
from odsod_daemon.components.recorder.contract import PlaceResult, Recording
from odsod_daemon.components.recorder.place import place
from odsod_daemon.components.recorder.udisks import (
    Candidate,
    DBusUdisks,
    Udisks,
    UdisksError,
)
from odsod_daemon.lib import config, healthfile, paths, ssh

log = logging.getLogger(__name__)

SERVICE = "pipeline"
MOUNT = "recorder-mount"
CLOCK = "recorder-clock"
FILE = "recorder-file"
DISK = "recorder-disk"
MOUNT_FIX = "run sudo odsodctl install --system"
CHUNK = 1 << 20

Notify = Callable[[str], Awaitable[None]]
Deliver = Callable[[Recording, asyncio.subprocess.Process], Awaitable[PlaceResult]]
Status = Literal["placed", "done", "skipped", "file-error", "stopped", "unreachable"]


class Unreachable(Exception):
    """The satellite could not reach the base."""


@dataclass(frozen=True)
class Outcome:
    status: Status
    detail: str = ""


async def send(message: str) -> None:
    process: asyncio.subprocess.Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            "notify-send",
            "Recorder",
            message,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async with asyncio.timeout(2):
            await process.wait()
    except OSError, TimeoutError:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()


async def run(
    settings: RecorderConfig,
    *,
    once: bool = False,
    udisks: Udisks | None = None,
    notify: Notify = send,
) -> None:
    common = config.load_common()
    devices = {device.serial: device for device in settings.devices}
    roots = paths.roots().ensure()
    health = healthfile.HealthFile(roots.run / "health/pipeline.json", SERVICE)
    zone = profiles.local_zone()
    bus = udisks if udisks is not None else DBusUdisks()
    try:
        while True:
            for candidate in await bus.candidates():
                device = devices.get(candidate.serial)
                if device is None:
                    continue
                await _device(
                    bus, device, candidate, common, roots, health, notify, zone
                )
            if once:
                return
            await bus.changed()
    finally:
        await bus.close()


async def _device(
    bus: Udisks,
    device: Device,
    candidate: Candidate,
    common: config.CommonSection,
    roots: paths.Roots,
    health: healthfile.HealthFile,
    notify: Notify,
    zone: ZoneInfo,
) -> None:
    try:
        mount = await bus.mount(candidate)
    except (OSError, UdisksError) as error:
        log.warning("mount %s: %s", device.name, error)
        health.set(
            MOUNT,
            f"Cannot mount the recorder {device.name}: {error}",
            key=device.name,
            fix=MOUNT_FIX,
        )
        health.rewrite()
        return
    health.clear(MOUNT, key=device.name)
    health.clear(DISK)
    _clear_warnings(health, device.name)
    profile = profiles.PROFILES[device.profile]
    host = config.host_name()
    placed = 0
    kept = 0
    seconds = 0.0
    unreachable = False
    try:
        try:
            files = await asyncio.to_thread(profile.paths, mount)
        except OSError as error:
            log.warning("list %s: %s", mount, error)
            files = []
        recordings: list[tuple[Path, Recording]] = []
        for path in files:
            try:
                meta = await asyncio.to_thread(
                    profile.recording, mount, path, host, zone
                )
            except (OSError, profiles.ProfileError) as error:
                log.warning("%s: %s", path, error)
                health.set(
                    FILE,
                    f"{_relative(mount, path)}: {error}",
                    key=_key(device, mount, path),
                )
                kept += 1
                continue
            recordings.append((path, meta))
        recordings.sort(key=lambda item: item[1].start)
        for path, meta in recordings:
            outcome = await _file(device, path, meta, common, roots)
            if outcome.status == "unreachable":
                log.warning("place %s: %s", path, outcome.detail)
                unreachable = True
                kept += 1
                break
            if outcome.status == "stopped":
                if "No space" in outcome.detail:
                    health.set(
                        DISK,
                        f"Could not place {_relative(mount, path)}: {outcome.detail}",
                    )
                else:
                    log.warning("place %s: %s", path, outcome.detail)
                kept += 1
                break
            if outcome.status == "file-error":
                health.set(
                    FILE,
                    f"{_relative(mount, path)}: {outcome.detail or 'ffmpeg failed'}",
                    key=_key(device, mount, path),
                )
                kept += 1
                continue
            if outcome.status == "skipped":
                health.set(
                    CLOCK,
                    f"{_relative(mount, path)}: {outcome.detail}",
                    key=_key(device, mount, path),
                )
                kept += 1
                continue
            await asyncio.to_thread(_delete, path)
            placed += 1
            seconds += meta.length_s
    finally:
        ejected = await _eject(bus, candidate)
        health.rewrite()
    await notify(_message(placed, kept, seconds, unreachable, ejected))


def _message(
    placed: int, kept: int, seconds: float, unreachable: bool, ejected: bool
) -> str:
    if not ejected:
        return "Recorder: eject failed. Eject it by hand."
    if unreachable:
        return "Recorder: base not reachable. Recordings kept."
    hours = int(seconds // 3600)
    minutes = int(seconds % 3600 // 60)
    text = f"Recorder: placed {placed} recordings ({hours} h {minutes} min)."
    if kept:
        text += f" {kept} kept on the recorder."
    return text + " Safe to unplug."


async def _file(
    device: Device,
    source: Path,
    meta: Recording,
    common: config.CommonSection,
    roots: paths.Roots,
) -> Outcome:
    process = await ffmpeg(source)
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("ffmpeg has no pipes")
    stderr = asyncio.create_task(process.stderr.read())
    if common.role == "satellite" and common.base:
        deliver: Deliver = _remote_delivery(roots, common.base, device)
    else:
        deliver = _local_delivery(device)
    result: PlaceResult | None = None
    failure: Exception | None = None
    unreachable = False
    early = False
    try:
        result = await deliver(meta, process)
    except Unreachable as error:
        unreachable = True
        failure = error
    except Exception as error:
        failure = error
    finally:
        early = process.returncode is None
        if early:
            process.terminate()
        await process.wait()
        detail = (await stderr).decode(errors="replace").strip()
    if unreachable:
        return Outcome("unreachable", detail or str(failure))
    ffmpeg_failed = not early and process.returncode != 0
    if result is not None:
        if result.result == "skipped":
            return Outcome("skipped", result.reason or "skipped")
        if ffmpeg_failed:
            return Outcome("file-error", detail)
        return Outcome(result.result)
    if ffmpeg_failed:
        return Outcome("file-error", detail)
    return Outcome("stopped", str(failure) if failure is not None else detail)


def _local_delivery(device: Device) -> Deliver:
    async def deliver(
        meta: Recording, process: asyncio.subprocess.Process
    ) -> PlaceResult:
        if process.stdout is None:
            raise RuntimeError("ffmpeg has no stdout")
        return await place(device.name, meta, process.stdout)

    return deliver


def _remote_delivery(roots: paths.Roots, base: str, device: Device) -> Deliver:
    async def deliver(
        meta: Recording, process: asyncio.subprocess.Process
    ) -> PlaceResult:
        return await _remote(roots, base, device, meta, process)

    return deliver


async def _remote(
    roots: paths.Roots,
    base: str,
    device: Device,
    meta: Recording,
    source: asyncio.subprocess.Process,
) -> PlaceResult:
    session = await asyncio.create_subprocess_exec(
        *remote_command(roots, base, device, meta),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    if source.stdout is None:
        raise RuntimeError("ffmpeg has no stdout")
    if session.stdin is None or session.stdout is None or session.stderr is None:
        raise RuntimeError("ssh has no stdio pipes")
    pump = asyncio.create_task(_pump(source.stdout, session.stdin))
    try:
        out, err = await asyncio.gather(session.stdout.read(), session.stderr.read())
        code = await session.wait()
    finally:
        if not pump.done():
            pump.cancel()
        with contextlib.suppress(asyncio.CancelledError, OSError):
            await pump
    text = out.decode(errors="replace").strip().splitlines()
    detail = err.decode(errors="replace").strip()
    if code == 255:
        raise Unreachable(detail)
    if code != 0 or not text:
        raise RuntimeError(detail or f"ssh exit {code}")
    try:
        return PlaceResult.model_validate_json(text[-1])
    except ValueError as error:
        raise RuntimeError(f"bad place output: {error}") from error


async def _pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    try:
        while data := await source.read(CHUNK):
            sink.write(data)
            await sink.drain()
    except BrokenPipeError, ConnectionResetError:
        pass
    finally:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            sink.close()
            await sink.wait_closed()


def remote_command(
    roots: paths.Roots, base: str, device: Device, meta: Recording
) -> list[str]:
    remote = " ".join(
        shlex.quote(part)
        for part in (
            "odsodctl",
            "recorder",
            "place",
            "--name",
            device.name,
            "--meta",
            meta.model_dump_json(),
        )
    )
    return [*shlex.split(ssh.command(roots.run / "recorder-ssh")), base, remote]


async def ffmpeg(source: Path) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "s16le",
        "-",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def _eject(bus: Udisks, candidate: Candidate) -> bool:
    try:
        await bus.unmount(candidate)
        await bus.power_off(candidate)
        return True
    except (OSError, UdisksError) as error:
        log.warning("eject %s: %s", candidate.block, error)
        return False


def _clear_warnings(health: healthfile.HealthFile, name: str) -> None:
    prefix = f"{name}:"
    for fault in list(health.faults):
        if fault.code in (CLOCK, FILE) and (fault.key or "").startswith(prefix):
            health.clear(fault.code, key=fault.key)


def _key(device: Device, mount: Path, path: Path) -> str:
    return f"{device.name}:{_relative(mount, path)}"


def _relative(mount: Path, path: Path) -> str:
    try:
        return str(path.relative_to(mount))
    except ValueError:
        return str(path)


def _delete(path: Path) -> None:
    path.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
