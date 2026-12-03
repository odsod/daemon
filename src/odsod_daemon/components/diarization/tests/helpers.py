"""Temp roots, audio, records and a scripted diarizer for the component tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np

from odsod_daemon.components.diarization.engine import Turn
from odsod_daemon.lib import audio, clock, streams

START = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
SECOND = audio.SAMPLE_RATE
HOST = "test-host"


def configure(root: Path) -> Path:
    """Write the config of a base that names this host ``test-host``."""
    (root / "config/config.json").write_text(
        json.dumps(
            {
                "common": {
                    "host": HOST,
                    "inference": {
                        "whisper_url": "http://localhost:8178/v1/audio/transcriptions",
                        "llama_url": "http://localhost:8179/v1/chat/completions",
                    },
                }
            }
        )
    )
    return root


def stamp(seconds: float = 0, start: datetime = START) -> str:
    return clock.iso(start + timedelta(seconds=seconds))


def tone(seconds: float, level: int = 8000) -> np.ndarray:
    """Non-zero PCM, so the pipeline does not read the range as silence."""
    count = round(seconds * SECOND)
    return (np.sin(np.arange(count) / 8.0) * level).astype("<i2")


def write_audio(
    root: Path,
    channel: str,
    start: datetime,
    pcm: np.ndarray,
    state: Path | None = None,
) -> None:
    """Place PCM at ``start`` in its hour file, zero padded before it."""
    offset = round((start - audio.hour_start(start)).total_seconds() * SECOND) * 2
    path = audio.hour_file(state or root / "state", channel, start)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray(path.read_bytes()) if path.is_file() else bytearray()
    if len(data) < offset:
        data += bytes(offset - len(data))
    data[offset : offset + 2 * pcm.size] = pcm.astype("<i2").tobytes()
    path.write_bytes(bytes(data))


def write_record(root: Path, source: str, record: dict, start: datetime) -> None:
    streams.append(streams.day_path(root / "state" / source, start.date()), record)


def dictation(index: int, seconds: float = 10.0, start: datetime = START) -> dict:
    """A dictation text record: the owner's own close-talk clip."""
    at = start + timedelta(seconds=index * seconds)
    return {
        "ts": clock.iso(at),
        "kind": "text",
        "input": f"dic-{index}",
        "outcome": "ok",
        "channel": "dic",
        "start": clock.iso(at),
        "end": clock.iso(at + timedelta(seconds=seconds)),
        "text": "hej",
    }


def line(index: int, seconds: float = 6.0, start: datetime = START) -> dict:
    """A ``sys`` text record: one transcribed browser line."""
    at = start + timedelta(seconds=index * seconds)
    return {
        "ts": clock.iso(at),
        "kind": "text",
        "input": f"line-{index}",
        "outcome": "ok",
        "channel": "sys",
        "start": clock.iso(at),
        "end": clock.iso(at + timedelta(seconds=seconds)),
        "text": "hello there",
    }


def speaking(seconds: float, *names: str, start: datetime = START) -> dict:
    at = start + timedelta(seconds=seconds)
    return {
        "ts": clock.iso(at),
        "kind": "speaking",
        "platform": "meet",
        "code": "abc",
        "names": list(names),
        "at": clock.iso(at),
    }


def write_people(
    root: Path,
    name: str,
    interaction: str = "earlier-interaction",
    cluster: str = "c0",
    host: str = HOST,
) -> None:
    """One ``people.yaml`` entry that points at a cluster of a record."""
    (root / "config/people.yaml").write_text(
        f"- name: {name}\n  voices:\n"
        f"    - host: {host}\n      interaction: {interaction}\n"
        f"      cluster: {cluster}\n"
    )


def meeting_end(seconds: float, start: datetime = START) -> dict:
    at = start + timedelta(seconds=seconds)
    return {
        "ts": clock.iso(at),
        "kind": "meeting-end",
        "platform": "meet",
        "code": "abc",
        "at": clock.iso(at),
    }


class FakeDiarizer:
    """Scripted turns and embeddings, one plan per call to ``turns``."""

    def __init__(
        self,
        plans: list[list[tuple[float, float, int]]] | None = None,
        vectors: list[list[float]] | None = None,
    ) -> None:
        self.plans = [[Turn(*turn) for turn in plan] for plan in (plans or [])]
        self.vectors = [np.asarray(v, dtype=np.float32) for v in (vectors or [])]
        self.chunks: list[int] = []
        self.embedded: list[int] = []

    def turns(self, samples: np.ndarray) -> list[Turn]:
        self.chunks.append(len(samples))
        return list(self.plans.pop(0)) if self.plans else []

    def embed(self, samples: np.ndarray) -> np.ndarray:
        self.embedded.append(len(samples))
        if self.vectors:
            return self.vectors.pop(0)
        return np.ones(2, dtype=np.float32)
