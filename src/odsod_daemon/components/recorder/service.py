"""One recorder run: mount, convert, place, eject, and notify (ADR-0026).

``ffmpeg`` converts each file to a temp file before ``place`` sees a byte,
so a failed conversion never commits an import. The temp file lives under
``state/tmp/recorder/``; 8 h of audio is too much for the tmpfs ``run/``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shlex
import shutil
import tempfile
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
from odsod_daemon.lib import clock, config, healthfile, paths, ssh

log = logging.getLogger(__name__)

SERVICE = "pipeline"
MOUNT = "recorder-mount"
CLOCK = "recorder-clock"
FILE = "recorder-file"
DISK = "recorder-disk"
MOUNT_FIX = "run sudo odsodctl install --system"
CLOCK_FIX = "Set the recorder's clock."
CHUNK = 1 << 20
TEMP = "tmp/recorder"
RECONNECT_S = 5.0
# Some recorders come back on USB after a power-off: ignore them that long.
REAPPEAR_S = 60.0
MAX_RECONNECT_S = 60.0

Notify = Callable[[str], Awaitable[None]]
Deliver = Callable[[Recording, Path], Awaitable[PlaceResult]]
Status = Literal[
    "placed", "done", "skipped", "file-error", "stopped", "unreachable", "unplugged"
]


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
    owned = udisks is None
    bus = DBusUdisks() if udisks is None else udisks
    handled: set[str] = set()
    ejected: dict[str, float] = {}
    backoff = RECONNECT_S

    async def recover(error: Exception) -> None:
        nonlocal bus, backoff
        log.warning("recorder udisks: %s", error)
        await bus.close()
        if owned:
            bus = DBusUdisks()
        await clock.sleep(backoff)
        backoff = min(backoff * 2, MAX_RECONNECT_S)

    try:
        while True:
            try:
                candidates = await bus.candidates()
            except (UdisksError, OSError) as error:
                if once:
                    log.warning("recorder udisks: %s", error)
                    return
                await recover(error)
                continue
            handled.intersection_update({candidate.block for candidate in candidates})
            for candidate in candidates:
                if candidate.block in handled:
                    continue
                device = devices.get(candidate.serial)
                if device is None:
                    continue
                handled.add(candidate.block)
                since = clock.monotonic() - ejected.get(candidate.serial, -REAPPEAR_S)
                if since < REAPPEAR_S:
                    log.info("recorder %s back after eject: ignored", device.name)
                    continue
                if await _device(
                    bus, device, candidate, common, roots, health, notify, zone
                ):
                    ejected[candidate.serial] = clock.monotonic()
            if once:
                return
            try:
                await bus.changed()
            except (UdisksError, OSError) as error:
                await recover(error)
            else:
                backoff = RECONNECT_S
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
) -> bool:
    """Run one plug-in; true when the device was ejected after a full run."""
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
        return False
    health.clear(MOUNT, key=device.name)
    health.clear(DISK)
    _clear_warnings(health, device.name)
    await asyncio.to_thread(_clean_temp, roots.state)
    profile = profiles.PROFILES[device.profile]
    host = config.host_name()
    placed = 0
    kept = 0
    unreachable = False
    unplugged = False
    try:
        try:
            files = await asyncio.to_thread(profile.paths, mount)
        except (OSError, ValueError) as error:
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
        if recordings:
            await notify(
                _sending(len(recordings), sum(meta.length_s for _, meta in recordings))
            )
        for path, meta in recordings:
            outcome = await _file(device, path, meta, common, roots, mount)
            if outcome.status == "unplugged":
                log.warning("unplugged during %s", _relative(mount, path))
                unplugged = True
                kept += 1
                break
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
                relative = _relative(mount, path)
                if outcome.detail == "expired":
                    health.set(
                        FILE,
                        f"{relative}: older than the audio period; delete it "
                        "from the recorder by hand.",
                        key=_key(device, mount, path),
                    )
                elif outcome.detail in ("future", "overlap"):
                    health.set(
                        CLOCK,
                        f"{relative}: {outcome.detail}. {CLOCK_FIX}",
                        key=_key(device, mount, path),
                    )
                kept += 1
                continue
            await asyncio.to_thread(_delete, path)
            placed += 1
    finally:
        ejected = await _eject(bus, candidate)
        health.rewrite()
    await notify(_message(placed, kept, unreachable, ejected, unplugged))
    return ejected and not unplugged


def _sending(count: int, seconds: float) -> str:
    noun = "recording" if count == 1 else "recordings"
    hours = int(seconds // 3600)
    minutes = int(seconds % 3600 // 60)
    return f"Recorder: sending {count} {noun} ({hours} h {minutes} min) to the base"


def _message(
    sent: int,
    kept: int,
    unreachable: bool,
    ejected: bool,
    unplugged: bool,
) -> str:
    if unplugged:
        return "Recorder: unplugged during transfer. Plug in again."
    if not ejected:
        return "Recorder: eject failed. Eject it by hand."
    if unreachable:
        return "Recorder: base not reachable. Recordings kept."
    noun = "recording" if sent == 1 else "recordings"
    text = f"Recorder: sent {sent} {noun}."
    if kept:
        text += f" {kept} kept on the recorder."
    return text + " Safe to unplug."


async def _file(
    device: Device,
    source: Path,
    meta: Recording,
    common: config.CommonSection,
    roots: paths.Roots,
    mount: Path,
) -> Outcome:
    temp = await asyncio.to_thread(_temp_file, roots.state)
    try:
        process = await convert(source, temp)
        if process.stderr is None:
            raise RuntimeError("ffmpeg has no stderr")
        detail = (await process.stderr.read()).decode(errors="replace").strip()
        if await process.wait() != 0:
            if _gone(source, mount):
                return Outcome("unplugged")
            return Outcome("file-error", detail)
        size = (await asyncio.to_thread(temp.stat)).st_size
        meta = meta.model_copy(update={"pcm_bytes": size})
        if common.role == "satellite" and common.base:
            deliver: Deliver = _remote_delivery(roots, common.base, device)
        else:
            deliver = _local_delivery(device)
        try:
            result = await deliver(meta, temp)
        except Unreachable as error:
            return Outcome("unreachable", str(error))
        except Exception as error:
            if _gone(source, mount):
                return Outcome("unplugged")
            return Outcome("stopped", str(error))
        return Outcome(result.result, result.reason or "")
    finally:
        await asyncio.to_thread(_remove, temp)


def _local_delivery(device: Device) -> Deliver:
    async def deliver(meta: Recording, source: Path) -> PlaceResult:
        stream = _FileStream(source)
        try:
            return await place(device.name, meta, stream)
        finally:
            stream.close()

    return deliver


def _remote_delivery(roots: paths.Roots, base: str, device: Device) -> Deliver:
    async def deliver(meta: Recording, source: Path) -> PlaceResult:
        return await _remote(roots, base, device, meta, source)

    return deliver


async def _remote(
    roots: paths.Roots,
    base: str,
    device: Device,
    meta: Recording,
    source: Path,
) -> PlaceResult:
    session = await asyncio.create_subprocess_exec(
        *remote_command(roots, base, device, meta),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    if session.stdin is None or session.stdout is None or session.stderr is None:
        raise RuntimeError("ssh has no stdio pipes")
    pump = asyncio.create_task(_pump_file(source, session.stdin))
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
        raise RuntimeError(_error_reason(text) or detail or f"ssh exit {code}")
    try:
        return PlaceResult.model_validate_json(text[-1])
    except ValueError as error:
        raise RuntimeError(f"bad place output: {error}") from error


def _error_reason(lines: list[str]) -> str:
    for line in reversed(lines):
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("result") == "error":
            return str(payload.get("reason") or "")
    return ""


async def _pump_file(source: Path, sink: asyncio.StreamWriter) -> None:
    handle = await asyncio.to_thread(source.open, "rb")
    try:
        while data := await asyncio.to_thread(handle.read, CHUNK):
            sink.write(data)
            await sink.drain()
    except BrokenPipeError, ConnectionResetError:
        pass
    finally:
        with contextlib.suppress(OSError):
            await asyncio.to_thread(handle.close)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            sink.close()
            await sink.wait_closed()


class _FileStream:
    """Read a converted temp file in a thread, for ``place``."""

    def __init__(self, path: Path) -> None:
        self.handle = path.open("rb")

    async def read(self, n: int = -1) -> bytes:
        return await asyncio.to_thread(self.handle.read, n)

    def close(self) -> None:
        self.handle.close()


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


async def convert(source: Path, destination: Path) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "s16le",
        str(destination),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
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


def _clean_temp(state: Path) -> None:
    directory = state / TEMP
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)


def _temp_file(state: Path) -> Path:
    directory = state / TEMP
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=directory, suffix=".pcm")
    os.close(fd)
    return Path(name)


def _gone(source: Path, mount: Path) -> bool:
    return not source.exists() or not mount.exists()


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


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
