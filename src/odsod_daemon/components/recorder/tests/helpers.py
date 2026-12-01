"""Tone streams and record readers for the recorder place tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from odsod_daemon.components.recorder.contract import Recording
from odsod_daemon.lib import audio, streams

NAME = "odsod-voicetracer"
NOW = datetime(2026, 11, 30, 22, 0, tzinfo=UTC)
PATTERN = bytes((index * 7) & 0xFF for index in range(256))


def tone(seconds: float, seed: int = 0) -> bytes:
    size = round(seconds * audio.SAMPLE_RATE) * 2
    data = (PATTERN * (size // len(PATTERN) + 1))[:size]
    return bytes((value + seed) & 0xFF for value in data)


def recording(
    start: datetime,
    data: bytes,
    *,
    file: str = "REC001.WAV",
    length_s: float | None = None,
    pcm_bytes: int | None = None,
) -> Recording:
    length = len(data) / audio.BYTES_PER_SECOND if length_s is None else length_s
    return Recording(
        file=file,
        size=len(data),
        created=start,
        modified=start + timedelta(seconds=length),
        start=start,
        length_s=length,
        pcm_bytes=len(data) if pcm_bytes is None else pcm_bytes,
        format="wav",
        paused=False,
        from_host=NAME,
    )


def stream(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


def day(state: Path, kind: str, moment: datetime) -> list[dict[str, Any]]:
    return streams.read_day(streams.day_path(state / "events" / kind, moment.date()))


def hour_offset(moment: datetime) -> int:
    return int((moment - audio.hour_start(moment)).total_seconds()) * (
        audio.BYTES_PER_SECOND
    )


def read_at(path: Path, offset: int, size: int) -> bytes:
    with path.open("rb") as handle:
        handle.seek(offset)
        return handle.read(size)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)
