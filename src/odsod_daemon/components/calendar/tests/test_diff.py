"""Table tests for the change from the last state to the new occurrences."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from odsod_daemon.components.calendar import diff
from odsod_daemon.components.calendar.contract import CalendarEvent
from odsod_daemon.lib import clock

WINDOW = (datetime(2026, 11, 29, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC))


def event(
    occurrence: str,
    *,
    uid: str = "weekly@example.com",
    title: str = "Weekly sync",
    start: str | None = None,
    end: str | None = None,
    conference: str | None = "abc-defg-hij",
    status: str = "confirmed",
    ts: str = "",
) -> CalendarEvent:
    return CalendarEvent(
        ts=ts,
        source="work",
        uid=uid,
        occurrence=clock.iso(datetime.fromisoformat(occurrence)),
        start=start or clock.iso(datetime.fromisoformat(occurrence)),
        end=end or clock.iso(datetime.fromisoformat(occurrence)),
        title=title,
        attendees=["Alice Example"],
        location="Room 1",
        conference=conference,
        status=status,  # type: ignore[arg-type]
    )


def last_of(records: list[CalendarEvent]) -> dict[diff.Key, CalendarEvent]:
    return diff.state([record.model_dump(mode="json") for record in records])


@pytest.mark.parametrize(
    ("last", "current", "written"),
    [
        pytest.param([], [event("2026-12-01T09:00:00+00:00")], ["confirmed"], id="new"),
        pytest.param(
            [event("2026-12-01T09:00:00+00:00")],
            [event("2026-12-01T09:00:00+00:00")],
            [],
            id="unchanged",
        ),
        pytest.param(
            [event("2026-12-01T09:00:00+00:00")],
            [event("2026-12-01T09:00:00+00:00", title="Weekly sync (renamed)")],
            ["confirmed"],
            id="title-changed",
        ),
        pytest.param(
            [event("2026-12-01T09:00:00+00:00")],
            [
                event(
                    "2026-12-01T09:00:00+00:00",
                    start="2026-12-01T10:00:00+00:00",
                    end="2026-12-01T10:30:00+00:00",
                )
            ],
            ["confirmed"],
            id="moved",
        ),
        pytest.param(
            [event("2026-12-01T09:00:00+00:00")], [], ["cancelled"], id="gone"
        ),
        pytest.param(
            [
                event(
                    "2026-12-01T09:00:00+00:00",
                    start="2026-11-28T09:00:00+00:00",
                    end="2026-11-28T09:30:00+00:00",
                )
            ],
            [],
            [],
            id="gone-outside-the-window",
        ),
        pytest.param(
            [event("2026-12-01T09:00:00+00:00", status="cancelled")],
            [],
            [],
            id="already-cancelled",
        ),
        pytest.param(
            [event("2026-12-01T09:00:00+00:00", status="cancelled")],
            [event("2026-12-01T09:00:00+00:00")],
            ["confirmed"],
            id="back-in-the-feed",
        ),
    ],
)
def test_changes(
    last: list[CalendarEvent],
    current: list[CalendarEvent],
    written: list[str],
) -> None:
    records = diff.changes(last_of(last), current, start=WINDOW[0], end=WINDOW[1])
    assert [record.status for record in records] == written


def test_a_gone_record_keeps_its_fields_and_gets_cancelled() -> None:
    previous = event("2026-12-01T09:00:00+00:00", ts="2026-12-01T08:00:00.000Z")
    records = diff.changes(last_of([previous]), [], start=WINDOW[0], end=WINDOW[1])
    assert records[0].occurrence == previous.occurrence
    assert records[0].start == previous.start
    assert records[0].title == previous.title
    assert records[0].status == "cancelled"


def test_state_keeps_the_last_record_of_each_occurrence() -> None:
    first = event("2026-12-01T09:00:00+00:00")
    second = event("2026-12-01T09:00:00+00:00", status="cancelled")
    other = event("2026-12-01T09:00:00+00:00", uid="teams@example.com")
    state = diff.state(
        [record.model_dump(mode="json") for record in (first, second, other)]
    )
    assert state[diff.key(first)].status == "cancelled"
    assert len(state) == 2


def test_state_skips_unknown_kinds_and_bad_records() -> None:
    state = diff.state(
        [
            {"kind": "other", "source": "work"},
            {"kind": "event", "source": "work"},
            event("2026-12-01T09:00:00+00:00").model_dump(mode="json"),
        ]
    )
    assert len(state) == 1
