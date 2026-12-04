"""A recorder host root through transcript, interactions and segmentation.

The root holds only ``audio/mic`` and the capture records that
``odsodctl recorder place`` writes (ADR-0026 "Channels of a host root").
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import wave
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from odsod_daemon.components.interactions import boundaries
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.components.interactions.service import run as interactions_run
from odsod_daemon.components.recorder import profiles, service
from odsod_daemon.components.recorder.config import Device, RecorderConfig
from odsod_daemon.components.recorder.contract import Recording
from odsod_daemon.components.recorder.place import place
from odsod_daemon.components.recorder.udisks import Candidate
from odsod_daemon.components.segmentation.config import Speech
from odsod_daemon.components.segmentation.runner import ChannelRunner
from odsod_daemon.components.transcript.config import TranscriptConfig, local_zone
from odsod_daemon.components.transcript.contract import GapLine, parse_file
from odsod_daemon.components.transcript.writer import run as transcript_run
from odsod_daemon.lib import audio, clock, inference, paths, streams

NAME = "odsod-voicetracer"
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

    transcript = host / "documents/transcripts" / f"{DAY}-{NAME}.jsonl"
    lines = parse_file(transcript.read_text())
    microphone = [line for line in lines if line.tag == "mic"]
    gaps = [line for line in lines if line.tag == "gap"]
    assert len(microphone) == 5
    between = [
        line
        for line in gaps
        if clock.parse_iso(line.start) == first + timedelta(seconds=5)
    ]
    assert len(between) == 1
    gap = between[0]
    assert isinstance(gap, GapLine)
    assert (gap.gap, gap.cause, gap.channels) == (
        "not-recording",
        "recorder",
        ["mic"],
    )
    assert "(recorder)" in gap.text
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
    documents = list((host / "documents/interactions").glob("*.md"))
    assert len(documents) == 1
    assert len(list((host / "finished/interactions").glob("*.jsonl"))) == 1
    # A recorder hears the room, not only the owner (ADR-0026).
    document = documents[0].read_text()
    assert "**Room:**" in document and "**Owner:**" not in document
    assert "participants: []" in document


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


SERIAL = "CA4512482ADF0FEEEE"
AUDIO = Path(__file__).parent / "testdata/audio"
PAIRS = Path(inference.__file__).parent / "testdata"


class FakeUdisks:
    def __init__(self, mount: Path) -> None:
        self.mount_point = mount

    async def candidates(self) -> list[Candidate]:
        return [Candidate(SERIAL, "/block", "/drive", self.mount_point)]

    async def changed(self) -> None:
        await asyncio.sleep(3600)

    async def mount(self, candidate: Candidate) -> Path:
        return self.mount_point

    async def unmount(self, candidate: Candidate) -> None:
        return None

    async def power_off(self, candidate: Candidate) -> None:
        return None

    async def close(self) -> None:
        return None


def pair(name: str) -> dict:
    return json.loads((PAIRS / f"{name}.json").read_text())


def configure_end_to_end(root: Path, whisper, llama, serial: str) -> None:
    (root / "config/config.json").write_text(
        json.dumps(
            {
                "common": {
                    "host": "desktop",
                    "role": "base",
                    "retention_days": 14,
                    "inference": {
                        "whisper_url": whisper.url + inference.WHISPER_PATH,
                        "llama_url": llama.url + inference.LLAMA_PATH,
                    },
                },
                "speech": {"segmentation": {"min_silence_ms": 800}},
                "recorder": {
                    "devices": [
                        {
                            "name": NAME,
                            "serial": serial,
                            "profile": "philips-dvt",
                        }
                    ]
                },
            }
        )
    )


def speech_wav(path: Path, start: datetime) -> float:
    """A 48 kHz stereo WAV from the Swedish fixture, made with the wave module."""
    with wave.open(str(AUDIO / "sv-udhr-article1.wav")) as wav:
        pcm = wav.readframes(wav.getnframes())
    samples = np.frombuffer(pcm, dtype="<i2")
    upsampled = np.repeat(samples, 3)
    stereo = np.column_stack((upsampled, upsampled)).astype("<i2").tobytes()
    path.parent.mkdir(parents=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48_000)
        wav.writeframes(stereo)
    length = len(samples) / 16_000
    modified = start + timedelta(seconds=length)
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    return length


def drain(target: str) -> None:
    result = subprocess.run(
        ["timeout", "40", "uv", "run", "odsodctl", "run", target, "--once"],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def host_records(host: Path, stream: str) -> list[dict]:
    return [
        record
        for path in sorted((host / stream).glob("*.jsonl"))
        for record in streams.read_day(path)
    ]


@pytest.mark.looptime(False)
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_end_to_end_from_plug_in_to_transcript(
    temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plug-in gives a transcript line at the recording's time (AC-5, AC-10)."""
    monkeypatch.setenv("TZ", "UTC")
    # The fixture's real birth time is now; the modified time is the start.
    monkeypatch.setattr(profiles, "birth_time", lambda path: None)
    whisper = inference.ReplayServer([pair("whisper-sv-verbose") for _ in range(30)])
    llama = inference.ReplayServer([pair("llama-cleanup-ambient") for _ in range(30)])
    try:
        configure_end_to_end(temp_root, whisper, llama, SERIAL)
        mount = temp_root.parent / "mount"
        start = clock.utc_now().replace(microsecond=0) - timedelta(hours=1)
        wav = mount / "RECORD/Personal/REC001.WAV"
        speech_wav(wav, start)
        messages: list[str] = []

        async def notify(message: str) -> None:
            messages.append(message)

        await service.run(
            RecorderConfig(
                devices=[Device(name=NAME, serial=SERIAL, profile="philips-dvt")]
            ),
            once=True,
            udisks=FakeUdisks(mount),
            notify=notify,
        )

        assert not wav.exists()
        assert messages == [
            "Recorder: sending 1 recording (0 h 0 min) to the base",
            "Recorder: sent 1 recording. Safe to unplug.",
        ]

        # The pipeline subprocess must not touch the real system D-Bus for a
        # recorder that only this test's fake udisks knows.
        config_file = temp_root / "config/config.json"
        data = json.loads(config_file.read_text())
        data["recorder"]["devices"] = []
        config_file.write_text(json.dumps(data))

        await asyncio.to_thread(drain, "speech")
        await asyncio.to_thread(drain, "pipeline")

        host = temp_root / "state/hosts" / NAME
        utterances = host_records(host, "utterances/ambient")
        texts = host_records(host, "text")
        assert utterances and texts
        assert abs(clock.parse_iso(utterances[0]["start"]) - start) <= timedelta(
            seconds=5
        )
        assert abs(clock.parse_iso(texts[0]["start"]) - start) <= timedelta(seconds=5)

        zone = local_zone()
        day = start.astimezone(zone).date()
        transcript = host / "documents/transcripts" / f"{day}-{NAME}.jsonl"
        lines = parse_file(transcript.read_text())
        microphone = [line for line in lines if line.tag == "mic"]
        assert microphone
        start_time = clock.parse_iso(microphone[0].start)
        assert abs(start_time - start.astimezone(zone)) <= timedelta(seconds=5)
    finally:
        whisper.close()
        llama.close()
