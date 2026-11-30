from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

import pytest

from odsod_daemon.lib import streams


def test_append_one_line(tmp_path: Path) -> None:
    path = tmp_path / "events" / "day.jsonl"
    streams.append(path, {"kind": "note", "text": "hej"})
    assert path.read_text(encoding="utf-8") == '{"kind":"note","text":"hej"}\n'
    assert path.stat().st_mode & 0o777 == 0o600


def test_read_day_uses_complete_lines_only(tmp_path: Path) -> None:
    path = tmp_path / "day.jsonl"
    path.write_bytes(b'{"a":1}\n{"b":2}\n{"c":3}')
    assert streams.read_day(path) == [{"a": 1}, {"b": 2}]


def test_read_missing_day_is_empty(tmp_path: Path) -> None:
    assert streams.read_day(tmp_path / "missing.jsonl") == []


def test_read_days_inclusive(tmp_path: Path) -> None:
    directory = tmp_path / "events"
    directory.mkdir()
    streams.append(streams.day_path(directory, date(2026, 11, 21)), {"day": 21})
    streams.append(streams.day_path(directory, date(2026, 11, 22)), {"day": 22})
    streams.append(streams.day_path(directory, date(2026, 11, 23)), {"day": 23})
    records = streams.read_days(directory, date(2026, 11, 22), date(2026, 11, 23))
    assert [record["day"] for record in records] == [22, 23]


@pytest.mark.looptime(False)
async def test_follow_new_lines(tmp_path: Path) -> None:
    path = tmp_path / "events" / "day.jsonl"
    records: list[dict[str, object]] = []

    async def consume() -> None:
        async for record in streams.follow(path, start_at_end=False, scan_s=0.05):
            records.append(record)
            if len(records) == 2:
                return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.1)
    streams.append(path, {"n": 1})
    streams.append(path, {"n": 2})
    await asyncio.wait_for(task, timeout=3)
    assert records == [{"n": 1}, {"n": 2}]


@pytest.mark.looptime(False)
async def test_follow_start_at_end_skips_old_lines(tmp_path: Path) -> None:
    path = tmp_path / "day.jsonl"
    streams.append(path, {"n": 1})
    records: list[dict[str, object]] = []

    async def consume() -> None:
        async for record in streams.follow(path, scan_s=0.05):
            records.append(record)
            return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.1)
    streams.append(path, {"n": 2})
    await asyncio.wait_for(task, timeout=3)
    assert records == [{"n": 2}]


@pytest.mark.looptime(False)
async def test_follow_backstop_scan_finds_a_line(tmp_path: Path) -> None:
    path = tmp_path / "day.jsonl"
    records: list[dict[str, object]] = []

    async def consume() -> None:
        async for record in streams.follow(path, start_at_end=False, scan_s=0.05):
            records.append(record)
            return

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.1)
    path.write_text('{"n": 1}\n', encoding="utf-8")
    await asyncio.wait_for(task, timeout=3)
    assert records == [{"n": 1}]


@pytest.mark.looptime(False)
async def test_idle_followers_start_no_threads(tmp_path: Path) -> None:
    """A follower waits on inotify in the event loop. Polling threads woke
    every 10 ms each and cost the laptop 12% of a core (2026-11-25)."""
    import threading

    async def consume(path: Path) -> None:
        async for _ in streams.follow(path):
            pass

    before = threading.active_count()
    tasks = [
        asyncio.create_task(consume(tmp_path / f"d{n}" / "day.jsonl"))
        for n in range(10)
    ]
    await asyncio.sleep(0.3)
    try:
        assert threading.active_count() - before < 2
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_read_day_parses_only_new_lines(tmp_path: Path, monkeypatch) -> None:
    """Services re-read whole day files about 30 times a second. Parsing them
    again cost the laptop 18% of a core on battery (2026-11-25)."""
    import json

    path = tmp_path / "day.jsonl"
    for n in range(3):
        streams.append(path, {"n": n})
    assert streams.read_day(path) == [{"n": 0}, {"n": 1}, {"n": 2}]
    parsed = []
    loads = json.loads
    monkeypatch.setattr(
        streams.json, "loads", lambda raw: parsed.append(1) or loads(raw)
    )
    with path.open("ab") as handle:
        handle.write(b'{"n":3}\n{"n":')
    assert streams.read_day(path) == [{"n": 0}, {"n": 1}, {"n": 2}, {"n": 3}]
    assert len(parsed) == 1
    with path.open("ab") as handle:
        handle.write(b"4}\n")
    assert streams.read_day(path)[-1] == {"n": 4}
    streams.read_day(path)[0]["n"] = 99
    assert streams.read_day(path)[0] == {"n": 0}


def test_read_day_rereads_a_replaced_file(tmp_path: Path) -> None:
    path = tmp_path / "day.jsonl"
    streams.append(path, {"n": 0})
    streams.append(path, {"n": 1})
    assert len(streams.read_day(path)) == 2
    path.unlink()
    assert streams.read_day(path) == []
    streams.append(path, {"n": 2})
    assert streams.read_day(path) == [{"n": 2}]


def test_read_new_gives_records_after_cursor(tmp_path: Path) -> None:
    path = tmp_path / "day.jsonl"
    assert streams.read_new(path, None) == ([], None, False)
    for n in range(3):
        streams.append(path, {"n": n})
    with path.open("ab") as handle:
        handle.write(b'{"n": 3')
    records, cursor, reset = streams.read_new(path, None)
    assert records == [{"n": 0}, {"n": 1}, {"n": 2}]
    assert not reset
    with path.open("ab") as handle:
        handle.write(b"}\n")
    records, cursor, reset = streams.read_new(path, cursor)
    assert (records, reset) == ([{"n": 3}], False)
    assert streams.read_new(path, cursor) == ([], cursor, False)


def test_read_new_starts_again_when_file_is_replaced(tmp_path: Path) -> None:
    path = tmp_path / "day.jsonl"
    for n in range(3):
        streams.append(path, {"n": n})
    _, cursor, _ = streams.read_new(path, None)
    replacement = tmp_path / "new.jsonl"
    streams.append(replacement, {"n": 10})
    replacement.replace(path)
    assert streams.read_new(path, cursor)[0::2] == ([{"n": 10}], True)


def test_read_new_starts_again_when_file_is_truncated(tmp_path: Path) -> None:
    path = tmp_path / "day.jsonl"
    for n in range(3):
        streams.append(path, {"n": n})
    _, cursor, _ = streams.read_new(path, None)
    path.write_text('{"n": 10}\n')
    assert streams.read_new(path, cursor)[0::2] == ([{"n": 10}], True)


def test_read_new_resets_when_file_is_removed(tmp_path: Path) -> None:
    path = tmp_path / "day.jsonl"
    streams.append(path, {"n": 0})
    _, cursor, _ = streams.read_new(path, None)
    path.unlink()
    assert streams.read_new(path, cursor) == ([], None, True)


def test_window_returns_new_lines_only(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    directory = tmp_path / "text"
    now = datetime(2026, 11, 23, 12, tzinfo=UTC)
    streams.append(streams.day_path(directory, now.date()), {"n": 0})
    window = streams.Window([directory], days=1)
    new, reset = window.read(now)
    assert (new[directory], reset) == ([{"n": 0}], True)
    assert window.records[directory] == [{"n": 0}]
    streams.append(streams.day_path(directory, now.date()), {"n": 1})
    new, reset = window.read(now)
    assert (new[directory], reset) == ([{"n": 1}], False)
    assert [r["n"] for r in window.records[directory]] == [0, 1]


def test_window_waits_for_a_complete_line(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    directory = tmp_path / "text"
    now = datetime(2026, 11, 23, 12, tzinfo=UTC)
    path = streams.day_path(directory, now.date())
    streams.append(path, {"n": 0})
    window = streams.Window([directory], days=1)
    assert window.read(now)[0][directory] == [{"n": 0}]
    with path.open("ab") as handle:
        handle.write(b'{"n":1')
    new, reset = window.read(now)
    assert (new[directory], reset) == ([], False)
    assert window.records[directory] == [{"n": 0}]
    with path.open("ab") as handle:
        handle.write(b"}\n")
    new, reset = window.read(now)
    assert (new[directory], reset) == ([{"n": 1}], False)


def test_window_resets_on_a_new_day(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    directory = tmp_path / "text"
    now = datetime(2026, 11, 23, 23, tzinfo=UTC)
    streams.append(
        streams.day_path(directory, now.date() - timedelta(days=1)), {"n": 0}
    )
    streams.append(streams.day_path(directory, now.date()), {"n": 1})
    window = streams.Window([directory], days=1)
    new, reset = window.read(now)
    assert reset and [r["n"] for r in new[directory]] == [0, 1]
    later = now + timedelta(days=1)
    new, reset = window.read(later)
    assert reset and [r["n"] for r in new[directory]] == [1]
    assert [r["n"] for r in window.records[directory]] == [1]


def test_window_resets_when_a_file_is_replaced(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    directory = tmp_path / "text"
    now = datetime(2026, 11, 23, 12, tzinfo=UTC)
    path = streams.day_path(directory, now.date())
    for n in range(2):
        streams.append(path, {"n": n})
    window = streams.Window([directory], days=1)
    assert len(window.read(now)[0][directory]) == 2
    replacement = tmp_path / "new.jsonl"
    streams.append(replacement, {"n": 10})
    replacement.replace(path)
    new, reset = window.read(now)
    assert reset and new[directory] == [{"n": 10}]
    assert window.records[directory] == [{"n": 10}]


def test_read_day_does_not_wait_for_another_files_parse(
    tmp_path: Path, monkeypatch
) -> None:
    """A cold parse in another thread must not block a warm cached file."""
    import threading

    big = tmp_path / "big.jsonl"
    small = tmp_path / "small.jsonl"
    big.write_text('{"block":true}\n', encoding="utf-8")
    small.write_text('{"n":1}\n', encoding="utf-8")
    assert streams.read_day(small) == [{"n": 1}]
    started = threading.Event()
    release = threading.Event()
    loads = streams.json.loads

    def blocking(raw):
        if b"block" in raw:
            started.set()
            assert release.wait(5)
        return loads(raw)

    monkeypatch.setattr(streams.json, "loads", blocking)
    background = threading.Thread(target=streams.read_day, args=(big,))
    background.start()
    assert started.wait(5)
    result: list[list[dict]] = []
    reader = threading.Thread(target=lambda: result.append(streams.read_day(small)))
    reader.start()
    reader.join(1.0)
    blocked = reader.is_alive()
    release.set()
    background.join(5)
    reader.join(5)
    assert not blocked, "read_day waited for another file's parse"
    assert result == [[{"n": 1}]]


def test_read_new_resets_when_the_file_vanishes_before_open(
    tmp_path: Path, monkeypatch
) -> None:
    path = tmp_path / "day.jsonl"
    streams.append(path, {"n": 0})
    _, cursor, _ = streams.read_new(path, None)
    streams.append(path, {"n": 1})
    real_open = Path.open

    def missing(self, *args, **kwargs):
        if self == path:
            raise FileNotFoundError(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", missing)
    assert streams.read_new(path, cursor) == ([], None, True)
