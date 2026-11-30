"""Place a recording: hour offsets, holes, records and the skip reasons."""

from __future__ import annotations

from datetime import timedelta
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
from odsod_daemon.lib import audio, clock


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
    imported = day(state, "recorder", start)
    assert [record["kind"] for record in imported] == ["imported"]


async def test_a_future_recording_is_skipped_once(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = NOW + timedelta(seconds=120)
    data = tone(5)
    meta = recording(start, data)

    result = await place(NAME, meta, stream(data))

    assert result == PlaceResult(result="skipped", reason="future")
    records = day(state, "recorder", start)
    assert [record["kind"] for record in records] == ["skipped"]
    assert records[0]["reason"] == "future"
    assert records[0]["file"] == "REC001.WAV"
    assert records[0]["ts"] == clock.iso(NOW)
    assert not (state / "audio").exists()

    again = await place(NAME, meta, stream(data))
    assert again == result
    assert len(day(state, "recorder", start)) == 1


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
    records = day(state, "recorder", start)
    assert [record["kind"] for record in records] == ["skipped"]
    assert records[0]["reason"] == "expired"
    assert not (state / "audio").exists()


async def test_a_short_stream_writes_no_record(root: Path) -> None:
    state = root / "state/hosts" / NAME
    start = utc(2026, 11, 30, 21, 0)
    data = tone(5)

    with pytest.raises(ValueError):
        await place(NAME, recording(start, data, length_s=10), stream(data))

    assert not (state / "events").exists()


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

    assert not (state / "events").exists()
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
