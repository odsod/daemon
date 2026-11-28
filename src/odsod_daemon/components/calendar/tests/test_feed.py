"""Table tests on synthetic iCal: expansion, drops, links and the window."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from odsod_daemon.components.calendar.config import CalendarSource
from odsod_daemon.components.calendar.feed import FeedError, events
from odsod_daemon.lib import clock

TESTDATA = Path(__file__).parent / "testdata"
SOURCE = CalendarSource(name="work", owner_emails=["owner@example.com"])
WEEK = (datetime(2026, 11, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))


def read(name: str) -> bytes:
    return (TESTDATA / name).read_bytes()


def at(*parts: int) -> str:
    return clock.iso(datetime(*parts, tzinfo=UTC))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    (
        "uid",
        "occurrence",
        "start",
        "end",
        "title",
        "attendees",
        "location",
        "conference",
    ),
    [
        (
            "weekly@example.com",
            at(2026, 11, 24, 13),
            at(2026, 11, 24, 13),
            at(2026, 11, 24, 13, 30),
            "Weekly sync",
            ["Alice Example", "bob@example.com"],
            "Room 1",
            "abc-defg-hij",
        ),
        (
            "teams@example.com",
            at(2026, 12, 1, 9),
            at(2026, 12, 1, 9),
            at(2026, 12, 1, 9, 30),
            "Teams call",
            ["Alice Example"],
            None,
            "19:meeting_MDEyMzQ1@thread.v2",
        ),
        (
            "weekly@example.com",
            at(2026, 12, 1, 13),
            at(2026, 12, 1, 15),
            at(2026, 12, 1, 15, 30),
            "Weekly sync (moved)",
            ["Alice Example", "bob@example.com"],
            "Room 2",
            "abc-defg-hij",
        ),
        (
            "weekly@example.com",
            at(2026, 12, 15, 13),
            at(2026, 12, 15, 13),
            at(2026, 12, 15, 13, 30),
            "Weekly sync",
            ["Alice Example", "bob@example.com"],
            "Room 1",
            "abc-defg-hij",
        ),
    ],
)
def test_weekly_series_skips_the_exdate_and_moves_one_occurrence(
    uid: str,
    occurrence: str,
    start: str,
    end: str,
    title: str,
    attendees: list[str],
    location: str | None,
    conference: str | None,
) -> None:
    """AC-19, AC-20: RRULE, EXDATE and RECURRENCE-ID in Europe/Stockholm."""
    found = [
        event for event in events(read("weekly.ics"), SOURCE, *WEEK) if event.uid == uid
    ]
    match = [event for event in found if event.occurrence == occurrence]
    assert len(match) == 1
    event = match[0]
    assert event.start == start
    assert event.end == end
    assert event.title == title
    assert event.attendees == attendees
    assert event.location == location
    assert event.conference == conference
    assert event.status == "confirmed"
    assert event.source == "work"
    assert "2026-12-08" not in [e.occurrence for e in found]


@pytest.mark.parametrize(
    ("title", "kept"),
    [
        ("Day off", False),
        ("Focus block", False),
        ("Cancelled talk", False),
        ("Declined talk", False),
        ("Padded declined", False),
        ("Declined guest", True),
        ("Meet in location", True),
        ("Teams in url", True),
    ],
)
def test_drops_all_day_free_cancelled_and_declined(title: str, kept: bool) -> None:
    titles = {event.title for event in events(read("filters.ics"), SOURCE, *WEEK)}
    assert (title in titles) is kept


def test_owner_emails_are_optional() -> None:
    """Without owner addresses no event is dropped as declined."""
    source = CalendarSource(name="work")
    titles = {event.title for event in events(read("filters.ics"), source, *WEEK)}
    assert "Declined talk" in titles


def test_owner_emails_are_stripped_before_the_match() -> None:
    source = CalendarSource(name="work", owner_emails=[" owner@example.com "])
    titles = {event.title for event in events(read("filters.ics"), source, *WEEK)}
    assert "Declined talk" not in titles


@pytest.mark.parametrize(
    ("title", "conference"),
    [
        ("Meet in location", "xyz-abcd-efg"),
        ("Teams in url", "19:meeting_MDEyMzQ1@thread.v2"),
    ],
)
def test_conference_comes_from_any_field_after_url_decoding(
    title: str, conference: str
) -> None:
    found = events(read("filters.ics"), SOURCE, *WEEK)
    assert [e.conference for e in found if e.title == title] == [conference]


@pytest.mark.parametrize(
    ("start", "end", "kept"),
    [
        ((2026, 11, 24, 12), (2026, 11, 24, 13), False),
        ((2026, 11, 24, 13), (2026, 11, 24, 13, 30), True),
        ((2026, 11, 24, 13, 15), (2026, 11, 24, 13, 20), True),
        ((2026, 11, 24, 13, 30), (2026, 11, 24, 14), False),
    ],
)
def test_only_occurrences_that_overlap_the_window(
    start: tuple[int, ...], end: tuple[int, ...], kept: bool
) -> None:
    found = events(
        read("weekly.ics"),
        SOURCE,
        datetime(*start, tzinfo=UTC),  # type: ignore[arg-type]
        datetime(*end, tzinfo=UTC),  # type: ignore[arg-type]
    )
    assert ("Weekly sync" in {event.title for event in found}) is kept


def test_a_feed_that_does_not_parse_raises() -> None:
    with pytest.raises(FeedError):
        events(b"not a calendar", SOURCE, *WEEK)


YEAR = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize(
    ("title", "starts"),
    [
        (
            "Spring series",
            [at(2026, 3, 22, 9), at(2026, 3, 29, 8), at(2026, 4, 5, 8)],
        ),
        (
            "Autumn series",
            [at(2026, 10, 18, 8), at(2026, 10, 25, 9), at(2026, 11, 1, 9)],
        ),
    ],
)
def test_a_dst_transition_keeps_the_local_time(title: str, starts: list[str]) -> None:
    """Europe/Stockholm: the UTC offset changes, the local time does not."""
    found = events(read("zones.ics"), SOURCE, *YEAR)
    assert [e.start for e in found if e.title == title] == starts


def test_rdate_adds_occurrences() -> None:
    found = events(read("zones.ics"), SOURCE, *YEAR)
    assert [e.start for e in found if e.title == "Rdated"] == [
        at(2026, 11, 24, 14),
        at(2026, 11, 26, 14),
        at(2026, 11, 30, 14),
    ]


def test_duration_gives_the_end() -> None:
    found = events(read("zones.ics"), SOURCE, *YEAR)
    duration = [e for e in found if e.title == "Duration"]
    assert [(e.start, e.end) for e in duration] == [
        (at(2026, 11, 24, 13), at(2026, 11, 24, 13, 45))
    ]


def test_a_floating_time_uses_the_host_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A DATE-TIME without a zone is local time, not UTC (RFC 5545)."""
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "Europe/Stockholm")
        time.tzset()
        found = events(read("zones.ics"), SOURCE, *YEAR)
    time.tzset()  # back to the restored environment
    floating = [e for e in found if e.title == "Floating"]
    assert [(e.start, e.end) for e in floating] == [
        (at(2026, 12, 1, 8), at(2026, 12, 1, 8, 30))
    ]
