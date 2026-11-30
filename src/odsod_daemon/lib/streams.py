"""Append-only JSONL streams.

A writer appends one whole line with one ``write`` call. A reader uses only
lines that end in a newline. ``follow`` wakes on inotify and also scans on a
timer, so a missed event never loses a record.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from odsod_daemon.lib import inotify

DEFAULT_SCAN_S = 2.0


def day_path(directory: Path, day: date) -> Path:
    return directory / f"{day.isoformat()}.jsonl"


def append(path: Path, record: Mapping[str, Any]) -> None:
    """Append one record as one line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


# Day files are append-only, so read_day keeps what it parsed and reads only
# the new bytes. Services re-read whole days about 30 times a second, and a
# segmentation thread reads beside the pipeline loop. One lock per file keeps
# a cold parse from blocking a warm file in another thread.
_CACHE_SIZE = 512
_cache: OrderedDict[Path, tuple[int, int, tuple[dict[str, Any], ...]]] = OrderedDict()
_lock = threading.Lock()
_path_locks: dict[Path, threading.Lock] = {}


def _path_lock(path: Path) -> threading.Lock:
    with _lock:
        lock = _path_locks.get(path)
        if lock is None:
            lock = _path_locks[path] = threading.Lock()
        return lock


def read_day(path: Path) -> list[dict[str, Any]]:
    """Read the complete lines of a day file."""
    with _path_lock(path):
        with _lock:
            cached = _cache.get(path)
            if cached is None:
                inode, offset, records = None, 0, ()
            else:
                _cache.move_to_end(path)
                inode, offset, records = cached
        try:
            stat = path.stat()
        except FileNotFoundError:
            with _lock:
                _cache.pop(path, None)
            return []
        if inode != stat.st_ino or stat.st_size < offset:
            offset, records = 0, ()
        if stat.st_size > offset:
            try:
                with path.open("rb") as handle:
                    handle.seek(offset)
                    data = handle.read(stat.st_size - offset)
            except FileNotFoundError:
                with _lock:
                    _cache.pop(path, None)
                return []
            data = data[: data.rfind(b"\n") + 1]
            offset += len(data)
            records += tuple(
                json.loads(raw) for raw in data.splitlines() if raw.strip()
            )
        with _lock:
            _cache[path] = (stat.st_ino, offset, records)
            _cache.move_to_end(path)
            while len(_cache) > _CACHE_SIZE:
                _cache.popitem(last=False)
    # Callers may change what they get: give each a copy of every record.
    return [dict(record) for record in records]


# Where a reader of one file stopped: the file's inode and the byte offset
# after the last complete line read.
Cursor = tuple[int, int]


def read_new(
    path: Path, cursor: Cursor | None
) -> tuple[list[dict[str, Any]], Cursor | None, bool]:
    """Read the complete lines of a file after ``cursor``.

    Returns the new records, the new cursor, and ``True`` when the file was
    replaced, truncated or removed since ``cursor``. Then the records start
    again at the start of the file, and the caller drops what it read before.
    """
    try:
        stat = path.stat()
    except FileNotFoundError:
        return [], None, cursor is not None
    inode, offset = cursor or (stat.st_ino, 0)
    reset = inode != stat.st_ino or stat.st_size < offset
    if reset:
        offset = 0
    records: list[dict[str, Any]] = []
    if stat.st_size > offset:
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                data = handle.read(stat.st_size - offset)
        except FileNotFoundError:
            # Removed between stat and open.
            return [], None, cursor is not None
        data = data[: data.rfind(b"\n") + 1]
        offset += len(data)
        records = [json.loads(raw) for raw in data.splitlines() if raw.strip()]
    return records, (stat.st_ino, offset), reset


class Window:
    """The records of some stream directories over the last days.

    ``read`` returns only the records added since the last read. A new UTC day
    or a replaced file resets the window: then ``read`` returns every record
    of the new window again, and ``records`` holds just that window.
    """

    def __init__(self, directories: Iterable[Path], days: int) -> None:
        self.directories = list(dict.fromkeys(directories))
        self.days = days
        self.records: dict[Path, list[dict[str, Any]]] = {
            directory: [] for directory in self.directories
        }
        self._window: tuple[date, date] | None = None
        self._cursors: dict[Path, Cursor | None] = {}

    def read(self, now: datetime) -> tuple[dict[Path, list[dict[str, Any]]], bool]:
        """The new records per directory, and whether the window reset."""
        window = (now.date() - timedelta(days=self.days), now.date())
        reset = window != self._window
        while True:
            if reset:
                self._window = window
                self._cursors.clear()
            new: dict[Path, list[dict[str, Any]]] = {
                directory: [] for directory in self.directories
            }
            replaced = False
            for directory in self.directories:
                day = window[0]
                while day <= window[1]:
                    path = day_path(directory, day)
                    records, self._cursors[path], changed = read_new(
                        path, self._cursors.get(path)
                    )
                    replaced |= changed
                    new[directory] += records
                    day += timedelta(days=1)
            if not replaced:
                break
            # A file was replaced or truncated: read the whole window again.
            reset = True
        if reset:
            self.records = new
        else:
            for directory, records in new.items():
                self.records[directory] += records
        return new, reset


def read_days(directory: Path, start: date, end: date) -> list[dict[str, Any]]:
    """Read complete records from every day file in an inclusive range."""
    records: list[dict[str, Any]] = []
    day = start
    while day <= end:
        records.extend(read_day(day_path(directory, day)))
        day += timedelta(days=1)
    return records


def _decode_lines(buffer: bytes) -> tuple[list[dict[str, Any]], bytes]:
    records: list[dict[str, Any]] = []
    while True:
        newline = buffer.find(b"\n")
        if newline < 0:
            return records, buffer
        raw = buffer[:newline]
        buffer = buffer[newline + 1 :]
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)


class _Tail:
    def __init__(self, path: Path, *, start_at_end: bool) -> None:
        self.path = path
        self.offset = _size(path) if start_at_end else 0
        self.buffer = b""

    def drain(self) -> list[dict[str, Any]]:
        size = _size(self.path)
        if size < self.offset:
            self.offset = 0
            self.buffer = b""
        if size == self.offset:
            return []
        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            chunk = handle.read()
        self.offset += len(chunk)
        records, self.buffer = _decode_lines(self.buffer + chunk)
        return records


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


async def follow(
    path: Path,
    *,
    start_at_end: bool = True,
    scan_s: float = DEFAULT_SCAN_S,
) -> AsyncIterator[dict[str, Any]]:
    """Yield complete records as they are appended to a stream file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tail = _Tail(path, start_at_end=start_at_end)
    watch = inotify.DirectoryWatch(path.parent)
    try:
        while True:
            # Clear before the drain: a write during the drain wakes the wait.
            watch.changed.clear()
            for record in tail.drain():
                yield record
            try:
                await asyncio.wait_for(watch.changed.wait(), timeout=scan_s)
            except TimeoutError:
                continue
    finally:
        watch.close()


def append_all(path: Path, records: Iterable[Mapping[str, Any]]) -> None:
    for record in records:
        append(path, record)
