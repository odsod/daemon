"""Pure: pick the calendar event of an interaction (ADR-0025 "Matching").

It also decides when a meeting title is a real title: a platform name, a
meeting code or nothing says nothing about the talk.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from odsod_daemon.components.calendar.contract import CalendarEvent
from odsod_daemon.components.interactions.boundaries import Boundary
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.lib import clock

# What a tab shows instead of a title when the platform has none.
PLATFORM_TITLES = frozenset({"microsoft teams", "teams", "meet", "google meet"})
# A title that is only a meeting code says nothing either.
_CODE = re.compile(r"(?:[a-z]{3}-[a-z]{4}-[a-z]{3}|19:[^@\s]+@thread\.[a-z0-9]+)")


def latest(records: Iterable[Mapping[str, object]]) -> list[CalendarEvent]:
    """The last record of each ``(source, uid, occurrence)``.

    A cancelled occurrence is gone. A later record for the same occurrence
    replaces an earlier one, so a cancel then a confirm keeps the event. A
    record with a start or end that does not parse, or with no length, is
    dropped: a bad record never fails an interaction (ADR-0025).
    """
    last: dict[tuple[str, str, str], CalendarEvent] = {}
    for record in records:
        if record.get("kind") != "event":
            continue
        try:
            event = CalendarEvent.model_validate(record)
            start = clock.parse_iso(event.start)
            end = clock.parse_iso(event.end)
        except ValueError:
            continue
        if end <= start:
            continue
        last[(event.source, event.uid, event.occurrence)] = event
    return [event for event in last.values() if event.status == "confirmed"]


def match(
    boundary: Boundary,
    records: Iterable[Mapping[str, object]],
    config: InteractionsConfig,
) -> CalendarEvent | None:
    """The event that titles this interaction, or None (ADR-0025)."""
    start = boundary.meeting_start or boundary.start
    end = boundary.end
    if end <= start:
        return None
    limit = timedelta(hours=config.calendar_max_event_h)
    candidates = [
        event
        for event in latest(records)
        if clock.parse_iso(event.end) - clock.parse_iso(event.start) < limit
    ]
    code = (boundary.meeting or {}).get("code")
    if code:
        # In a meeting, only the event with its link matches, and it must
        # overlap. Another event at the same time is another talk.
        same = [event for event in candidates if event.conference == code]
        return _best(
            [event for event in same if overlap(event, start, end) > 0], start, end
        )
    span = (end - start).total_seconds()
    return _best(
        [
            event
            for event in candidates
            if overlap(event, start, end) >= span * config.calendar_min_overlap
            and overlap(event, start, end) >= config.calendar_min_s
        ],
        start,
        end,
    )


def overlap(event: CalendarEvent, start: datetime, end: datetime) -> float:
    """Seconds of the event inside ``[start, end)``."""
    first = max(start, clock.parse_iso(event.start))
    last = min(end, clock.parse_iso(event.end))
    return max(0.0, (last - first).total_seconds())


def _best(
    events: list[CalendarEvent], start: datetime, end: datetime
) -> CalendarEvent | None:
    """The largest overlap; a tie goes to the shorter event."""
    if not events:
        return None
    return max(
        events,
        key=lambda event: (
            overlap(event, start, end),
            -_seconds(event),
        ),
    )


def _seconds(event: CalendarEvent) -> float:
    return (clock.parse_iso(event.end) - clock.parse_iso(event.start)).total_seconds()


def real_title(title: str | None, code: str | None = None) -> bool:
    """True when a meeting title says more than the platform or the code."""
    text = (title or "").strip()
    if not text or text.lower() in PLATFORM_TITLES:
        return False
    return text != code and _CODE.fullmatch(text) is None


def title(meeting: Mapping[str, Any] | None, event: CalendarEvent | None) -> str | None:
    """The meeting title when it is real, else the calendar title, else None."""
    raw = (meeting or {}).get("title")
    meeting_title = raw.strip() if isinstance(raw, str) else ""
    code = (meeting or {}).get("code")
    if real_title(meeting_title, code if isinstance(code, str) else None):
        return meeting_title
    if event is None or not event.title:
        return None
    calendar_title = event.title.strip()
    return calendar_title or None
