"""Place a recording: hour offsets, holes, records and the skip reasons."""

from __future__ import annotations

import asyncio
import signal
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from odsod_daemon.components.capture.contract import CaptureStart, CaptureStop
from odsod_daemon.components.recorder.contract import Imported, PlaceResult
from odsod_daemon.components.recorder.place import place
from odsod_daemon.components.recorder.tests.helpers import (
    NAME,
    NOW,
    day,
    hour_offset,
    read_at,
    recording,
    stream,
    tone,
    utc,
)
from odsod_daemon.lib import audio, clock, streams


async def test_placement_writes_audio_and_records(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 30, 21, 30)
    data = tone(10)

    result = await place(NAME, recording(start, data), stream(data))

    assert result == PlaceResult(result="placed")
    hour = audio.hour_file(state, "mic", start)
    assert hour.stat().st_size == hour_offset(start) + len(data)
    assert read_at(hour, hour_offset(start), len(data)) == data

    began = CaptureStart.model_validate(_only(day(state, "capture", start), "start"))
    assert began.channel == "mic"
    assert began.ts == clock.iso(start)
    assert began.audio_start == clock.iso(start)
    assert began.prev_end is None

    end = start + timedelta(seconds=10)
    stopped = CaptureStop.model_validate(_only(day(state, "capture", end), "stop"))
    assert stopped.channel == "mic"
    assert stopped.ts == clock.iso(end)
    assert stopped.reason == "recorder"

    imported = [Imported.model_validate(r) for r in day(state, "recorder", start)]
    assert len(imported) == 1
    assert imported[0].file == "REC001.WAV"
    assert imported[0].start == start
    assert imported[0].end == end
    assert imported[0].ts == clock.iso(NOW)
    assert imported[0].from_host == NAME


async def test_a_hole_between_two_recordings(root: Path) -> None:
    state = root / "state/hosts" / NAME
    first = utc(2026, 11, 30, 21, 0, 10)
    second = utc(2026, 11, 30, 21, 0, 30)
    first_data = tone(10)
    second_data = tone(10, seed=1)

    await place(
        NAME, recording(first, first_data, file="REC001.WAV"), stream(first_data)
    )
    await place(
        NAME, recording(second, second_data, file="REC002.WAV"), stream(second_data)
    )

    hour = audio.hour_file(state, "mic", first)
    assert read_at(hour, hour_offset(first), len(first_data)) == first_data
    assert read_at(hour, hour_offset(second), len(second_data)) == second_data
    gap = second - (first + timedelta(seconds=10))
    assert audio.cut(state, "mic", first + timedelta(seconds=10), second) == bytes(
        int(gap.total_seconds()) * audio.BYTES_PER_SECOND
    )

    starts = [
        CaptureStart.model_validate(r)
        for r in day(state, "capture", second)
        if r["kind"] == "start"
    ]
    assert starts[-1].audio_start == clock.iso(second)
    assert starts[-1].prev_end == clock.iso(first + timedelta(seconds=10))


async def test_a_recording_crosses_the_hour_and_utc_midnight(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 29, 23, 59, 30)
    data = tone(60)
    end = start + timedelta(seconds=60)

    result = await place(NAME, recording(start, data), stream(data))

    assert result == PlaceResult(result="placed")
    first_hour = audio.hour_file(state, "mic", start)
    second_hour = audio.hour_file(state, "mic", end)
    split = 30 * audio.BYTES_PER_SECOND
    assert first_hour.stat().st_size == hour_offset(start) + split
    assert second_hour.stat().st_size == split
    assert read_at(first_hour, hour_offset(start), split) == data[:split]
    assert read_at(second_hour, 0, split) == data[split:]

    assert _only(day(state, "capture", start), "start")["ts"] == clock.iso(start)
    assert _only(day(state, "capture", end), "stop")["ts"] == clock.iso(end)
    imported = day(state, "recorder", NOW)
    assert [record["kind"] for record in imported] == ["imported"]
    assert Imported.model_validate(imported[0]).end == end


async def test_a_future_recording_is_skipped_once(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = NOW + timedelta(seconds=120)
    data = tone(5)
    meta = recording(start, data)

    result = await place(NAME, meta, stream(data))

    assert result == PlaceResult(result="skipped", reason="future")
    records = day(state, "recorder", NOW)
    assert [record["kind"] for record in records] == ["skipped"]
    assert records[0]["reason"] == "future"
    assert records[0]["file"] == "REC001.WAV"
    assert records[0]["ts"] == clock.iso(NOW)
    assert not (state / "audio").exists()

    again = await place(NAME, meta, stream(data))
    assert again == result
    assert len(day(state, "recorder", NOW)) == 1


async def test_an_overlap_beyond_two_seconds_is_skipped(root: Path) -> None:
    state = root / "state/hosts" / NAME
    first = utc(2026, 11, 30, 20, 0)
    first_data = tone(60)
    await place(NAME, recording(first, first_data), stream(first_data))
    size = audio.hour_file(state, "mic", first).stat().st_size

    second = first + timedelta(seconds=50)
    second_data = tone(20, seed=2)
    result = await place(
        NAME,
        recording(second, second_data, file="REC002.WAV"),
        stream(second_data),
    )

    assert result == PlaceResult(result="skipped", reason="overlap")
    skipped = [r for r in day(state, "recorder", second) if r["kind"] == "skipped"]
    assert len(skipped) == 1
    assert skipped[0]["reason"] == "overlap"
    assert audio.hour_file(state, "mic", first).stat().st_size == size


async def test_an_overlap_up_to_two_seconds_is_cut(root: Path) -> None:
    state = root / "state/hosts" / NAME
    first = utc(2026, 11, 30, 21, 50)
    first_data = tone(60)
    await place(NAME, recording(first, first_data), stream(first_data))
    end_first = first + timedelta(seconds=60)

    second = end_first - timedelta(seconds=2)
    second_data = tone(20, seed=3)
    result = await place(
        NAME,
        recording(second, second_data, file="REC002.WAV"),
        stream(second_data),
    )

    assert result == PlaceResult(result="placed")
    hour = audio.hour_file(state, "mic", first)
    assert read_at(hour, hour_offset(first), len(first_data)) == first_data
    cut = 2 * audio.BYTES_PER_SECOND
    assert (
        audio.cut(state, "mic", end_first, second + timedelta(seconds=20))
        == second_data[cut:]
    )
    starts = [
        CaptureStart.model_validate(r)
        for r in day(state, "capture", second)
        if r["kind"] == "start"
    ]
    assert starts[-1].audio_start == clock.iso(end_first)
    assert starts[-1].prev_end == clock.iso(end_first)


async def test_an_expired_recording_is_skipped(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = NOW - timedelta(days=15)
    data = tone(5)

    result = await place(NAME, recording(start, data), stream(data))

    assert result == PlaceResult(result="skipped", reason="expired")
    records = day(state, "recorder", NOW)
    assert [record["kind"] for record in records] == ["skipped"]
    assert records[0]["reason"] == "expired"
    assert not (state / "audio").exists()


async def test_a_short_stream_writes_no_record(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 30, 21, 0)
    data = tone(5)

    with pytest.raises(ValueError):
        await place(NAME, recording(start, data, length_s=10), stream(data))

    assert not (state / "events/capture").exists()


async def test_retry_after_a_crash_before_the_records(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 30, 21, 0)
    data = tone(10)
    meta = recording(start, data)

    from odsod_daemon.components.recorder import place as module

    real = module.streams.append

    def crash(path: Path, record: dict[str, object]) -> None:
        raise OSError("crash")

    monkeypatch.setattr(module.streams, "append", crash)
    with pytest.raises(OSError):
        await place(NAME, meta, stream(data))
    monkeypatch.setattr(module.streams, "append", real)

    assert not (state / "events/capture").exists()
    hour = audio.hour_file(state, "mic", start)
    assert read_at(hour, hour_offset(start), len(data)) == data

    placed = await place(NAME, meta, stream(data))
    assert placed == PlaceResult(result="placed")
    assert read_at(hour, hour_offset(start), len(data)) == data
    imported = [r for r in day(state, "recorder", start) if r["kind"] == "imported"]
    assert len(imported) == 1

    done = await place(NAME, meta, stream(data))
    assert done == PlaceResult(result="done")
    imported = [r for r in day(state, "recorder", start) if r["kind"] == "imported"]
    assert len(imported) == 1


def _only(records: list[dict[str, object]], kind: str) -> dict[str, object]:
    found = [record for record in records if record["kind"] == kind]
    assert len(found) == 1
    return found[0]


class Chunked:
    """A pipe-like reader that returns at most ``size`` bytes per read."""

    def __init__(self, data: bytes, size: int) -> None:
        self.data = data
        self.size = size
        self.position = 0

    async def read(self, n: int = -1) -> bytes:
        if self.position >= len(self.data):
            return b""
        take = self.size if n < 0 else min(n, self.size)
        chunk = self.data[self.position : self.position + take]
        self.position += len(chunk)
        return chunk


async def test_odd_stream_chunks_keep_the_samples(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from odsod_daemon.components.recorder import place as module

    real = module._write

    def guarded(state: Path, start: datetime, offset: int, data: bytes) -> list[Path]:
        assert len(data) % 2 == 0
        return real(state, start, offset, data)

    monkeypatch.setattr(module, "_write", guarded)
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 30, 21, 0)
    data = tone(2)

    result = await place(NAME, recording(start, data), Chunked(data, 1001))

    assert result == PlaceResult(result="placed")
    hour = audio.hour_file(state, "mic", start)
    assert read_at(hour, hour_offset(start), len(data)) == data
    assert audio.hour_files(state, "mic") == [hour]


async def test_an_empty_stream_is_an_error_for_a_recording(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 30, 21, 0)

    with pytest.raises(ValueError, match="no audio"):
        await place(NAME, recording(start, b"", length_s=0.8), stream(b""))

    assert not (state / "audio").exists()
    assert not (state / "events/capture").exists()


async def test_the_end_is_the_bytes_read_not_the_meta_length(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 30, 21, 0)
    data = tone(9.99)

    result = await place(NAME, recording(start, data, length_s=10), stream(data))

    assert result == PlaceResult(result="placed")
    end = start + timedelta(seconds=9.99)
    stopped = CaptureStop.model_validate(_only(day(state, "capture", end), "stop"))
    assert stopped.ts == clock.iso(end)
    imported = Imported.model_validate(day(state, "recorder", NOW)[0])
    assert imported.end == end


async def test_a_longer_stream_extends_the_end_and_cuts_the_next_start(
    root: Path,
) -> None:
    state = root / "state/hosts" / NAME
    first = utc(2026, 11, 30, 21, 0)
    first_data = tone(10.5)
    await place(NAME, recording(first, first_data, length_s=10), stream(first_data))
    end = first + timedelta(seconds=10.5)
    imported = Imported.model_validate(day(state, "recorder", NOW)[0])
    assert imported.end == end

    second = first + timedelta(seconds=10.1)
    second_data = tone(5, seed=1)
    result = await place(
        NAME,
        recording(second, second_data, file="REC002.WAV"),
        stream(second_data),
    )

    assert result == PlaceResult(result="placed")
    starts = [
        CaptureStart.model_validate(record)
        for record in day(state, "capture", end)
        if record["kind"] == "start"
    ]
    assert starts[-1].ts == clock.iso(end)
    assert starts[-1].audio_start == clock.iso(end)
    cut = round(0.4 * audio.SAMPLE_RATE) * 2
    assert (
        audio.cut(state, "mic", end, second + timedelta(seconds=5)) == second_data[cut:]
    )


async def test_a_cut_overlap_never_writes_in_the_previous_hour(root: Path) -> None:
    state = root / "state/hosts" / NAME
    first = utc(2026, 11, 30, 21, 0)
    first_data = tone(1)
    await place(NAME, recording(first, first_data), stream(first_data))
    previous = audio.hour_file(state, "mic", first - timedelta(seconds=1))
    assert not previous.exists()

    second = first - timedelta(milliseconds=500)
    second_data = tone(10, seed=1)
    result = await place(
        NAME,
        recording(second, second_data, file="REC002.WAV"),
        stream(second_data),
    )

    assert result == PlaceResult(result="placed")
    assert not previous.exists()
    ended = first + timedelta(seconds=1)
    cut = round(1.5 * audio.SAMPLE_RATE) * 2
    assert (
        audio.cut(state, "mic", ended, second + timedelta(seconds=10))
        == second_data[cut:]
    )
    records = day(state, "capture", first)
    assert [record["ts"] for record in records] == sorted(
        record["ts"] for record in records
    )
    started = [CaptureStart.model_validate(r) for r in records if r["kind"] == "start"]
    assert started[-1].ts == clock.iso(ended)
    assert started[-1].audio_start == clock.iso(ended)
    assert started[-1].prev_end == clock.iso(ended)


async def test_each_skip_is_deduped_by_recording_not_by_name(root: Path) -> None:
    state = root / "state/hosts" / NAME
    first = NOW + timedelta(hours=1)
    second = NOW + timedelta(days=2)
    first_data = tone(2)
    second_data = tone(3)

    await place(
        NAME, recording(first, first_data, file="REC001.WAV"), stream(first_data)
    )
    await place(
        NAME, recording(second, second_data, file="REC001.WAV"), stream(second_data)
    )

    records = day(state, "recorder", NOW)
    assert [record["kind"] for record in records] == ["skipped", "skipped"]
    assert not (state / "events/recorder" / f"{second.date()}.jsonl").exists()


@pytest.mark.looptime(False)
async def test_two_places_on_one_host_root_wait_in_turn(root: Path) -> None:
    """The lock waits in a thread; the event loop stays free (finding 6)."""
    first = utc(2026, 11, 30, 20, 0)
    second = utc(2026, 11, 30, 20, 5)
    first_data = tone(2)
    second_data = tone(2)
    started = asyncio.Event()
    release = asyncio.Event()

    class Slow:
        def __init__(self, data: bytes) -> None:
            self.data = data
            self.sent = False

        async def read(self, n: int = -1) -> bytes:
            if self.sent:
                return b""
            started.set()
            await release.wait()
            self.sent = True
            return self.data

    def alarm(signum: int, frame: object) -> None:
        raise TimeoutError("event loop blocked in the place lock")

    task = asyncio.create_task(
        place(
            NAME,
            recording(first, first_data, file="REC001.WAV"),
            Slow(first_data),
        )
    )
    await started.wait()
    waiting = asyncio.create_task(
        place(
            NAME,
            recording(second, second_data, file="REC002.WAV"),
            stream(second_data),
        )
    )
    old = signal.signal(signal.SIGALRM, alarm)
    signal.alarm(2)
    try:
        await asyncio.sleep(0.05)
        release.set()
        first_result, second_result = await asyncio.gather(task, waiting)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
        release.set()
    assert first_result == PlaceResult(result="placed")
    assert second_result == PlaceResult(result="placed")
    state = root / "state/hosts" / NAME
    imported = [
        record
        for path in (state / "events/recorder").glob("*.jsonl")
        for record in streams.read_day(path)
        if record["kind"] == "imported"
    ]
    assert len(imported) == 2


async def test_the_converted_size_must_match_the_bytes_read(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 30, 21, 0)
    data = tone(2)

    with pytest.raises(ValueError, match="converted audio"):
        await place(
            NAME,
            recording(start, data, pcm_bytes=len(data) + 2),
            stream(data),
        )

    assert not (state / "events/capture").exists()


async def test_a_truncated_stream_on_a_cut_overlap_is_an_error(root: Path) -> None:
    state = root / "state/hosts" / NAME
    first = utc(2026, 11, 30, 21, 0)
    first_data = tone(60)
    await place(NAME, recording(first, first_data), stream(first_data))

    second = first + timedelta(seconds=59)
    short = tone(1, seed=1)
    with pytest.raises(ValueError, match="stream is"):
        await place(
            NAME,
            recording(second, short, file="REC002.WAV", length_s=60),
            stream(short),
        )

    skipped = [r for r in day(state, "recorder", NOW) if r["kind"] == "skipped"]
    assert skipped == []
