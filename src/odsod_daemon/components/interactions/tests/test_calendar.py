"""The calendar match, the real-title rule and the document block."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from odsod_daemon.components.calendar.contract import CalendarEvent
from odsod_daemon.components.interactions.batch import process, records
from odsod_daemon.components.interactions.boundaries import Boundary
from odsod_daemon.components.interactions.calendar import (
    latest,
    match,
    real_title,
    title,
)
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.components.interactions.contract import parse_front_matter
from odsod_daemon.components.interactions.render import metadata
from odsod_daemon.lib import clock, paths

NOW = datetime(2026, 11, 23, 10, tzinfo=UTC)
STOCKHOLM = ZoneInfo("Europe/Stockholm")
C = InteractionsConfig()


def stamp(seconds: float = 0) -> str:
    return clock.iso(NOW + timedelta(seconds=seconds))


def interaction(
    start: float = 0,
    end: float = 600,
    code: str | None = None,
    inputs: list[str] | None = None,
):
    meeting = (
        dict(
            ts=stamp(-60),
            at=stamp(-60),
            kind="meeting-start",
            platform="meet",
            code=code,
            title="",
        )
        if code
        else None
    )
    return Boundary(
        id=clock.iso(NOW),
        start=NOW + timedelta(seconds=start),
        end=NOW + timedelta(seconds=end),
        meeting=meeting,
        end_cause="silence",
        inputs=inputs or [],
    )


def event(
    start: float = 0,
    end: float = 600,
    *,
    title: str = "Weekly sync",
    uid: str = "one",
    source: str = "work",
    occurrence: float = 0,
    status: str = "confirmed",
    conference: str | None = None,
    attendees: tuple[str, ...] = ("Alice Example",),
) -> dict[str, object]:
    return CalendarEvent(
        ts=stamp(-1200),
        source=source,
        uid=uid,
        occurrence=stamp(occurrence),
        start=stamp(start),
        end=stamp(end),
        title=title,
        attendees=list(attendees),
        conference=conference,
        status=status,  # type: ignore[arg-type]
    ).model_dump(mode="json")


def config(**fields: float) -> InteractionsConfig:
    return InteractionsConfig(**fields)  # type: ignore[arg-type]


def test_interactions_ac19_half_the_interaction_matches() -> None:
    """PRD interactions AC-19: 50% of the interaction, not 49%."""
    settings = config(calendar_min_s=0)
    assert match(interaction(0, 600), [event(-1000, 294)], settings) is None
    assert match(interaction(0, 600), [event(0, 300)], settings) is not None


def test_interactions_ac19_five_minutes_match() -> None:
    """PRD interactions AC-19: at least 5 min inside a long interaction."""
    settings = config(calendar_min_overlap=0)
    assert match(interaction(0, 3600), [event(0, 299)], settings) is None
    assert match(interaction(0, 3600), [event(0, 300)], settings) is not None


def test_interactions_ac19_events_of_four_hours_never_match() -> None:
    """PRD interactions AC-19 and ADR-0025: 4 h or longer is skipped."""
    settings = config(calendar_min_s=0)
    assert match(interaction(0, 600), [event(-10_800, 3600)], settings) is None
    assert match(interaction(0, 600), [event(-10_800, 3600 - 1)], settings) is not None


def test_interactions_ac20_the_same_link_wins_over_a_bigger_overlap() -> None:
    """PRD interactions AC-20: the meeting link beats a longer overlap."""
    settings = config()
    larger = event(-60, 660, uid="spans")
    linked = event(-60, 660, uid="linked", conference="abc-defg-hij")
    linked = dict(linked, start=stamp(0), end=stamp(60))
    assert match(
        interaction(0, 600, code="abc-defg-hij"), [larger, linked], settings
    ) == CalendarEvent.model_validate(linked)


def test_interactions_ac20_a_link_outside_the_interaction_does_not_match() -> None:
    settings = config()
    sunday = event(-604_800, -604_200, conference="abc-defg-hij")
    assert match(interaction(0, 600, code="abc-defg-hij"), [sunday], settings) is None


def test_interactions_ac20_a_meeting_never_takes_an_unlinked_event() -> None:
    """PRD interactions AC-20: in a meeting, only the same link matches.

    Replay 2026-11-28: a call inside an all-day event matched a private
    event that happened at the same time.
    """
    settings = config()
    other = event(0, 600, uid="other")
    elsewhere = event(0, 600, uid="elsewhere", conference="xyz-wxyz-xyz")
    meeting = interaction(0, 600, code="abc-defg-hij")
    assert match(meeting, [other, elsewhere], settings) is None


def test_the_largest_overlap_wins_and_a_tie_goes_to_the_shorter() -> None:
    settings = config(calendar_min_s=0)
    shorter = event(0, 600, uid="shorter")
    longer = event(-60, 660, uid="longer")
    assert match(interaction(0, 600), [longer, shorter], settings) == (
        CalendarEvent.model_validate(shorter)
    )
    wider = event(-120, 720, uid="wider")
    assert match(interaction(0, 600), [shorter, wider], settings) == (
        CalendarEvent.model_validate(shorter)
    )


def test_the_last_record_of_an_occurrence_wins() -> None:
    """ADR-0025: a later record replaces an earlier one, cancelled included."""
    settings = config()
    confirmed = event(0, 600)
    cancelled = event(0, 600, status="cancelled")
    assert match(interaction(0, 600), [confirmed, cancelled], settings) is None
    assert match(interaction(0, 600), [cancelled, confirmed], settings) is not None
    assert latest([confirmed, cancelled]) == []


def test_the_match_uses_the_document_start_of_a_meeting() -> None:
    """The range starts at the meeting start, as the front matter does."""
    settings = config(calendar_min_overlap=0.5, calendar_min_s=0)
    # Without a meeting the range is the speech: the event is over before it.
    assert match(interaction(0, 600), [event(-600, 0)], settings) is None
    first = interaction(0, 600)
    # The document starts 10 min before the first word: the range is 1200 s.
    first.meeting_start = NOW - timedelta(seconds=600)
    assert match(first, [event(-600, 0)], settings) is not None
    assert match(first, [event(-600, -300)], settings) is None


@pytest.mark.parametrize(
    "broken",
    [
        {"start": "not a time"},
        {"end": "someday"},
        {"end": None},
        {"start": stamp(600), "end": stamp(0)},
    ],
)
def test_a_bad_calendar_record_is_skipped(broken: dict[str, object]) -> None:
    """PRD interactions AC-21: a bad record never fails an interaction."""
    record = dict(event(0, 600), **broken)
    assert latest([record]) == []
    assert match(interaction(), [record], C) is None


def test_a_bad_record_does_not_hide_a_good_one() -> None:
    good = event(0, 600)
    bad = dict(event(0, 600, uid="bad"), start="x")
    assert [e.uid for e in latest([bad, good])] == ["one"]
    assert match(interaction(), [bad, good], C) is not None


def test_a_zero_duration_interaction_matches_nothing() -> None:
    """A span of zero would otherwise match any event when the floor is 0."""
    settings = config(calendar_min_s=0, calendar_min_overlap=0)
    assert match(interaction(0, 0), [event(0, 600)], settings) is None


def test_interactions_ac20_a_four_hour_event_with_the_link_is_dropped() -> None:
    """ADR-0025 step 1 runs before step 2: a long event never matches."""
    long = event(-3600, 10_800, conference="abc-defg-hij")
    assert match(interaction(0, 600, code="abc-defg-hij"), [long], C) is None


def test_interactions_ac21_no_records_and_other_kinds_match_nothing() -> None:
    """PRD interactions AC-21: a missing or bad calendar gives no match."""
    assert match(interaction(), [], C) is None
    assert match(interaction(), [dict(kind="other", ts=stamp())], C) is None


def test_the_latest_record_skips_bad_records() -> None:
    assert latest([{"kind": "event"}, event()]) == [
        CalendarEvent.model_validate(event())
    ]


@pytest.mark.parametrize(
    "meeting_title",
    [
        "Microsoft Teams",
        "teams",
        "Meet",
        "Google Meet",
        "  ",
        "",
        None,
        "abc-defg-hij",
        "19:meeting_MDEyMzQ1@thread.v2",
    ],
)
def test_not_a_real_meeting_title(meeting_title: str | None) -> None:
    """ADR-0016: a platform name, a code or nothing is not a real title."""
    assert not real_title(meeting_title, "abc-defg-hij")


@pytest.mark.parametrize("meeting_title", ["Weekly sync", "🎉", "Teams standup"])
def test_a_real_meeting_title(meeting_title: str) -> None:
    assert real_title(meeting_title, "abc-defg-hij")


@pytest.mark.parametrize(
    "meeting_title,calendar_title,expected",
    [
        ("Weekly sync", "Planning", "Weekly sync"),
        ("Microsoft Teams", "Planning", "Planning"),
        ("abc-defg-hij", "Planning", "Planning"),
        ("🎉", "Planning", "🎉"),
        ("Meet", "", None),
        ("Meet", "   ", None),
        (None, None, None),
    ],
)
def test_interactions_ac16_the_title_rule(
    meeting_title: str | None, calendar_title: str | None, expected: str | None
) -> None:
    """ADR-0016: the real meeting title, else the calendar title, else null."""
    meeting = dict(title=meeting_title, code="abc-defg-hij")
    matched = (
        None
        if calendar_title is None
        else CalendarEvent.model_validate(event(title=calendar_title))
    )
    assert title(meeting, matched) == expected


def test_the_document_block_holds_local_times_and_attendees() -> None:
    matched = CalendarEvent.model_validate(
        event(-600, 900, attendees=("Alice Example", "Bob Example"))
    )
    meta = metadata(interaction(), [], [], "test", STOCKHOLM, matched)
    assert meta.calendar is not None
    assert meta.calendar.model_dump() == {
        "source": "work",
        "title": "Weekly sync",
        "start": (NOW - timedelta(seconds=600))
        .astimezone(STOCKHOLM)
        .isoformat(timespec="milliseconds"),
        "end": (NOW + timedelta(seconds=900))
        .astimezone(STOCKHOLM)
        .isoformat(timespec="milliseconds"),
        "attendees": ["Alice Example", "Bob Example"],
    }
    assert meta.calendar.start.endswith("+01:00")
    assert meta.title == "Weekly sync"


def test_no_block_without_a_match() -> None:
    meta = metadata(interaction(), [], [], "test", STOCKHOLM)
    assert meta.calendar is None
    assert meta.title is None


def test_the_document_is_named_and_titled_from_the_calendar(temp_root) -> None:
    """PRD interactions AC-16 and AC-19: the calendar titles the document."""
    us = [
        dict(
            ts=stamp(i * 20),
            kind="utterance",
            id=f"mic-{i}",
            start=stamp(i * 20),
            end=stamp(i * 20 + 10),
            channel="mic",
        )
        for i in range(4)
    ]
    texts = [dict(u, input=u["id"], outcome="ok", text="Hej") for u in us]
    roots = paths.roots()
    process(
        interaction(0, 600, inputs=[u["id"] for u in us]),
        texts,
        [],
        C,
        roots,
        "test",
        STOCKHOLM,
        calendar=[event(-60, 660, title="Planning")],
    )
    directory = roots.state / "documents/interactions"
    docs = list(directory.glob("*.md"))
    assert [d.name for d in docs] == ["2026-11-23-1100-test-planning.md"]
    content = docs[0].read_text()
    meta = parse_front_matter(content)
    assert meta.title == "Planning"
    assert meta.calendar is not None and meta.calendar.title == "Planning"
    assert "\ncalendar:\n  source: work\n  title: Planning\n" in content
    assert "\n# Planning\n\n## Transcript\n" in content
    assert records(roots.state / "interactions")[0]["outcome"] == "ok"


def test_a_later_calendar_change_never_rewrites_the_document(temp_root) -> None:
    """ADR-0003 and ADR-0016: a written document never changes or renames.

    A crash between the document and the `interactions/` record makes the
    batch pass find the interaction again. A calendar change by then must not
    write a second document.
    """
    us = [
        dict(
            ts=stamp(i * 20),
            kind="utterance",
            id=f"mic-{i}",
            start=stamp(i * 20),
            end=stamp(i * 20 + 10),
            channel="mic",
        )
        for i in range(4)
    ]
    texts = [dict(u, input=u["id"], outcome="ok", text="Hej") for u in us]
    roots = paths.roots()
    boundary = interaction(0, 600, inputs=[u["id"] for u in us])
    process(
        boundary,
        texts,
        [],
        C,
        roots,
        "test",
        STOCKHOLM,
        calendar=[event(-60, 660, title="Planning")],
    )
    directory = roots.state / "documents/interactions"
    (document,) = list(directory.glob("*.md"))
    content = document.read_text()

    # The crash: the document and `finished` exist, the interaction record not.
    for path in (roots.state / "interactions").glob("*.jsonl"):
        path.unlink()

    process(
        boundary,
        texts,
        [],
        C,
        roots,
        "test",
        STOCKHOLM,
        calendar=[event(-60, 660, title="Renamed")],
    )
    assert [path.name for path in directory.glob("*.md")] == [document.name]
    assert document.read_text() == content
    assert "Renamed" not in content
    assert len(records(roots.state / "finished/interactions")) == 1
    assert records(roots.state / "interactions")[0]["document"] == document.name
