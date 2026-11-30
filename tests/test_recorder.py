"""A recorder host root through transcript, interactions and segmentation.

The root holds only ``audio/mic`` and the capture records that
``odsodctl recorder place`` writes (ADR-0026 "Channels of a host root").
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from odsod_daemon.components.interactions import boundaries
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.components.interactions.service import run as interactions_run
from odsod_daemon.components.recorder.contract import Recording
from odsod_daemon.components.recorder.place import place
from odsod_daemon.components.segmentation.config import Speech
from odsod_daemon.components.segmentation.runner import ChannelRunner
from odsod_daemon.components.transcript.config import TranscriptConfig
from odsod_daemon.components.transcript.contract import parse_file
from odsod_daemon.components.transcript.writer import run as transcript_run
from odsod_daemon.lib import audio, clock, paths, streams

NAME = "voicetracer"
NOW = datetime(2026, 11, 30, 22, 0, tzinfo=UTC)
DAY = NOW.date() - timedelta(days=1)


def configure(root: Path) -> None:
    common = {
        "host": "desktop",
        "retention_days": 14,
        "inference": {
            "whisper_url": "http://127.0.0.1:8178/v1/audio/transcriptions",
            "llama_url": "http://127.0.0.1:8179/v1/chat/completions",
        },
    }
    (root / "config/config.json").write_text(json.dumps({"common": common}))


def tone(seconds: float) -> bytes:
    return bytes([1, 0]) * round(seconds * audio.SAMPLE_RATE)


def reader(data: bytes) -> asyncio.StreamReader:
    stream = asyncio.StreamReader()
    stream.feed_data(data)
    stream.feed_eof()
    return stream


def recording(start: datetime, data: bytes, file: str) -> Recording:
    seconds = len(data) / audio.BYTES_PER_SECOND
    return Recording(
        file=file,
        size=len(data),
        created=start,
        modified=start + timedelta(seconds=seconds),
        start=start,
        length_s=seconds,
        pcm_bytes=len(data),
        format="wav",
        paused=False,
        from_host=NAME,
    )


async def put(start: datetime, data: bytes, file: str) -> None:
    await place(NAME, recording(start, data, file), reader(data))


def append(host: Path, source: str, day: date, record: dict) -> None:
    streams.append(streams.day_path(host / source, day), record)


def talk(host: Path, ident: str, start: datetime, seconds: float) -> None:
    end = start + timedelta(seconds=seconds)
    append(
        host,
        "utterances/ambient",
        start.date(),
        {
            "ts": clock.iso(start),
            "kind": "utterance",
            "id": ident,
            "channel": "mic",
            "start": clock.iso(start),
            "end": clock.iso(end),
        },
    )
    append(
        host,
        "text",
        start.date(),
        {
            "ts": clock.iso(end),
            "kind": "text",
            "input": ident,
            "outcome": "ok",
            "channel": "mic",
            "start": clock.iso(start),
            "end": clock.iso(end),
            "text": "Hej från inspelaren.",
        },
    )


async def test_a_recorder_day_finishes_and_closes_its_interactions(
    temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-10: no mic line waits for sys audio, and the last talk closes."""
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setattr(clock, "utc_now", lambda: NOW)
    monkeypatch.setattr(
        "odsod_daemon.components.transcript.writer.local_zone",
        lambda: ZoneInfo("UTC"),
    )
    configure(temp_root)
    host = temp_root / "state/hosts" / NAME
    first = datetime.combine(DAY, time(10, 0), UTC)
    second = first + timedelta(hours=1)
    await put(first, tone(5), "REC001.WAV")
    await put(second, tone(5), "REC002.WAV")
    talk(host, "mic-first", first, 2)
    for index in range(4):
        talk(host, f"mic-second-{index}", second + timedelta(seconds=index), 1)
    covered = second + timedelta(seconds=5)
    last = second + timedelta(seconds=4)
    append(
        host,
        "coverage",
        DAY,
        {
            "ts": clock.iso(covered),
            "kind": "covered",
            "channel": "mic",
            "end": clock.iso(covered),
        },
    )

    with paths.host(NAME):
        await transcript_run(TranscriptConfig(), once=True)

    transcript = host / "documents/transcripts" / f"{DAY}-{NAME}.md"
    lines = parse_file(transcript.read_text())
    microphone = [line for line in lines if line.tag == "mic"]
    gaps = [line for line in lines if line.tag == "gap"]
    assert len(microphone) == 5
    between = [line for line in gaps if line.time == first + timedelta(seconds=5)]
    assert len(between) == 1 and "(recorder)" in between[0].text
    finished = streams.read_day(
        streams.day_path(host / "finished/transcript", NOW.date())
    )
    assert len(finished) == 1

    with paths.host(NAME):
        await interactions_run(InteractionsConfig(), once=True)

    found = streams.read_day(streams.day_path(host / "interactions", NOW.date()))
    assert len(found) == 2
    assert found[-1]["outcome"] == "ok"
    assert found[-1]["end_cause"] == "silence"
    assert found[-1]["end"] == clock.iso(last)
    assert len(list((host / "documents/interactions").glob("*.md"))) == 1
    assert len(list((host / "finished/interactions").glob("*.jsonl"))) == 1


async def test_an_overlap_cut_keeps_the_capture_order_for_interactions(
    temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut start at the previous end, not before it, so no talk closes early."""
    monkeypatch.setattr(clock, "utc_now", lambda: NOW)
    configure(temp_root)
    first = datetime.combine(DAY, time(20, 0), UTC)
    await put(first, tone(60), "REC001.WAV")
    await put(first + timedelta(seconds=58), tone(20), "REC002.WAV")
    host = temp_root / "state/hosts" / NAME
    capture = [
        record
        for path in sorted((host / "events/capture").glob("*.jsonl"))
        for record in streams.read_day(path)
    ]
    ended = first + timedelta(seconds=60)
    starts = [record for record in capture if record["kind"] == "start"]
    assert starts[-1]["ts"] == clock.iso(ended)
    utterances = [
        {
            "id": "mic-1",
            "channel": "mic",
            "start": clock.iso(first + timedelta(seconds=50)),
            "end": clock.iso(first + timedelta(seconds=59)),
        }
    ]
    coverage = [{"channel": "mic", "end": clock.iso(ended)}]
    found = boundaries.detect(
        utterances,
        [],
        coverage,
        capture,
        NOW,
        InteractionsConfig(),
        channels=("mic",),
    )
    assert found == []


@pytest.mark.looptime(False)
async def test_segmentation_jumps_a_sparse_hole(
    temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing hour file is crossed in one step; the tones keep their cuts."""
    configure(temp_root)
    now = clock.utc_now()
    first_end = audio.hour_start(now) - timedelta(days=3)
    second_start = audio.hour_start(now) - timedelta(hours=1)
    first_start = first_end - timedelta(seconds=2)
    await put(first_start, tone(2), "REC001.WAV")
    await put(second_start, tone(2), "REC002.WAV")
    host = temp_root / "state/hosts" / NAME
    # An earlier pass read the audio up to the first recording's start.
    append(
        host,
        "coverage",
        now.date(),
        {
            "ts": clock.iso(now),
            "kind": "covered",
            "channel": "mic",
            "end": clock.iso(first_start),
        },
    )
    monkeypatch.setattr(
        "odsod_daemon.components.segmentation.vad.Vad.probability",
        lambda self, pcm: 0.9,
    )

    with paths.host(NAME):
        runner = ChannelRunner("mic", Speech())
        began = clock.monotonic()
        runner.advance(once=True)
        elapsed = clock.monotonic() - began

    rows = streams.read_day(
        streams.day_path(host / "utterances/ambient", clock.utc_now().date())
    )
    assert elapsed < 1.0
    assert len(rows) == 2
    assert rows[0]["cut"] == "end-of-audio"
    # The frame that holds the last sample ends one frame into the hole.
    frame = timedelta(seconds=512 / audio.SAMPLE_RATE)
    assert abs(clock.parse_iso(rows[0]["end"]) - first_end) <= frame
    assert rows[1]["cut"] == "end-of-audio"
    assert clock.parse_iso(rows[1]["start"]) == second_start
    assert clock.parse_iso(rows[1]["end"]) == second_start + timedelta(seconds=2)
