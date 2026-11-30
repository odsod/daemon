"""Place one recording into a recorder's host root (ADR-0026).

The audio goes to the hour files at its time offset and never moves a file
size back. The offset and the split at the hour follow
``components/capture/writer.py``; the recorder does not import capture's
internals.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from odsod_daemon.components.capture.contract import CaptureStart, CaptureStop
from odsod_daemon.components.recorder.contract import (
    Imported,
    PlaceResult,
    Recording,
    Skipped,
)
from odsod_daemon.lib import audio, clock, config, paths, streams

CHUNK = 1 << 20
FUTURE_S = 60
OVERLAP_S = 2
TOLERANCE_S = 1.0
LOCK = "place.lock"


class ByteStream(Protocol):
    async def read(self, n: int = -1) -> bytes: ...


async def place(name: str, meta: Recording, stream: ByteStream) -> PlaceResult:
    """Place one recording in the host root of ``name``, or say why not."""
    paths.check_host(name)
    with paths.host(name):
        roots = paths.roots()
        async with _lock(roots.run / LOCK):
            return await _place(roots.state, meta, stream)


async def _place(state: Path, meta: Recording, stream: ByteStream) -> PlaceResult:
    now = clock.utc_now()
    directory = state / "events/recorder"
    await asyncio.to_thread(_mkdir, directory)
    records = await asyncio.to_thread(_records, directory)
    imported = [Imported.model_validate(r) for r in records if _kind(r, "imported")]
    if _placed_before(imported, meta):
        return PlaceResult(result="done")
    if meta.start > now + timedelta(seconds=FUTURE_S):
        return await _skip(records, directory, meta, "future", now)
    last_end = max((record.end for record in imported), default=None)
    if last_end is not None and meta.start < last_end - timedelta(seconds=OVERLAP_S):
        return await _skip(records, directory, meta, "overlap", now)
    length = timedelta(seconds=meta.length_s)
    if meta.start + length < now - timedelta(days=config.load_common().retention_days):
        return await _skip(records, directory, meta, "expired", now)

    first = meta.start
    cut = 0
    if last_end is not None and meta.start < last_end:
        first = last_end
        cut = round((last_end - meta.start).total_seconds() * audio.SAMPLE_RATE) * 2
    received = 0
    written = 0
    drop = cut
    pending = b""
    touched: set[Path] = set()
    while True:
        chunk = await stream.read(CHUNK)
        if not chunk:
            break
        data = pending + chunk
        whole = len(data) - len(data) % 2
        pending = data[whole:]
        data = data[:whole]
        if not data:
            continue
        received += len(data)
        if drop:
            taken = min(drop, len(data))
            drop -= taken
            data = data[taken:]
            if not data:
                continue
        touched.update(await asyncio.to_thread(_write, state, first, written, data))
        written += len(data)

    seconds = received / audio.BYTES_PER_SECOND
    if meta.length_s > 0 and received == 0:
        raise ValueError("stream holds no audio")
    if received != meta.pcm_bytes:
        raise ValueError(
            f"stream is {received} bytes, converted audio is {meta.pcm_bytes}"
        )
    if abs(seconds - meta.length_s) > TOLERANCE_S:
        raise ValueError(
            f"stream is {seconds:.2f} s, recording is {meta.length_s:.2f} s"
        )
    end = meta.start + timedelta(seconds=seconds)
    if last_end is not None and end <= last_end:
        return await _skip(records, directory, meta, "overlap", now)

    for path in touched:
        await asyncio.to_thread(_fsync, path)

    starts = streams.day_path(state / "events/capture", first.date())
    stops = streams.day_path(state / "events/capture", end.date())
    imported_path = streams.day_path(directory, now.date())
    await asyncio.to_thread(
        _append,
        starts,
        CaptureStart(
            ts=clock.iso(first),
            channel="mic",
            audio_start=clock.iso(first),
            prev_end=None if last_end is None else clock.iso(last_end),
        ).model_dump(mode="json"),
        stops,
        CaptureStop(ts=clock.iso(end), channel="mic", reason="recorder").model_dump(
            mode="json"
        ),
        imported_path,
        Imported(ts=clock.iso(now), end=end, **meta.model_dump()).model_dump(
            mode="json"
        ),
    )
    return PlaceResult(result="placed")


def _kind(record: dict[str, Any], kind: str) -> bool:
    return record.get("kind") == kind


def _records(directory: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.jsonl")):
        records.extend(streams.read_day(path))
    return records


def _placed_before(imported: list[Imported], meta: Recording) -> bool:
    return any(
        (record.file, record.created, record.size)
        == (meta.file, meta.created, meta.size)
        for record in imported
    )


async def _skip(
    records: list[dict[str, Any]],
    directory: Path,
    meta: Recording,
    reason: str,
    now: datetime,
) -> PlaceResult:
    if not _skip_recorded(records, meta, reason):
        path = streams.day_path(directory, now.date())
        await asyncio.to_thread(
            _append_one,
            path,
            Skipped(ts=clock.iso(now), reason=reason, **meta.model_dump()).model_dump(
                mode="json"
            ),
        )
    return PlaceResult(result="skipped", reason=reason)


def _skip_recorded(records: list[dict[str, Any]], meta: Recording, reason: str) -> bool:
    for record in records:
        if not _kind(record, "skipped"):
            continue
        try:
            saved = Skipped.model_validate(record)
        except ValueError:
            continue
        if (saved.file, saved.created, saved.size, saved.reason) == (
            meta.file,
            meta.created,
            meta.size,
            reason,
        ):
            return True
    return False


def _mkdir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


HOUR_BYTES = 3600 * audio.BYTES_PER_SECOND


def _write(state: Path, start: datetime, offset: int, data: bytes) -> list[Path]:
    """Write ``data`` at ``offset`` bytes after ``start``, split at the hour.

    The byte offset is an integer so a sample never moves: only the hour
    file is derived from a time.
    """
    if len(data) % 2:
        raise ValueError("audio must be whole samples")
    moment = audio.hour_start(start)
    position = _offset(start) + offset
    cursor = 0
    touched: list[Path] = []
    while cursor < len(data):
        while position >= HOUR_BYTES:
            moment = audio.hour_end(moment)
            position -= HOUR_BYTES
        take = min(len(data) - cursor, HOUR_BYTES - position)
        take -= take % 2
        if take <= 0:
            raise ValueError("audio write is not sample aligned")
        path = audio.hour_file(state, "mic", moment)
        _piece(path, position, data[cursor : cursor + take])
        touched.append(path)
        cursor += take
        position += take
    return touched


def _piece(path: Path, offset: int, data: bytes) -> None:
    for directory in (path.parents[1], path.parent):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        size = os.fstat(fd).st_size
        if offset + len(data) <= size:
            return
        if offset < size:
            data = data[size - offset :]
            offset = size
        _pwrite_all(fd, data, offset)
    finally:
        os.close(fd)


def _offset(moment: datetime) -> int:
    """Byte offset of a sample-aligned time inside its hour."""
    seconds = (moment - audio.hour_start(moment)).total_seconds()
    offset = round(seconds * audio.BYTES_PER_SECOND)
    return offset - offset % 2


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    while data:
        written = os.pwrite(fd, data, offset)
        if written <= 0:
            raise OSError("short write to the audio buffer")
        data = data[written:]
        offset += written


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@asynccontextmanager
async def _lock(path: Path) -> AsyncIterator[None]:
    """One place per host root at a time. Hold it off the event loop."""
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True, mode=0o700)
    fd = await asyncio.to_thread(os.open, path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        yield
    finally:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_UN)
        await asyncio.to_thread(os.close, fd)


def _append(
    starts: Path,
    start: dict[str, Any],
    stops: Path,
    stop: dict[str, Any],
    imported: Path,
    record: dict[str, Any],
) -> None:
    streams.append(starts, start)
    streams.append(stops, stop)
    streams.append(imported, record)
    for path in dict.fromkeys((starts, stops, imported)):
        _fsync(path)


def _append_one(path: Path, record: dict[str, Any]) -> None:
    streams.append(path, record)
    _fsync(path)
