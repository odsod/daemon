"""Pure: the last state and the new occurrences to the records to write.

The component writes a record only when an occurrence is new, has changed, or
has left the feed while still inside the window. A gone occurrence gets
``status: "cancelled"`` (ADR-0025 "Writes").
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime

from odsod_daemon.components.calendar.contract import CalendarEvent
from odsod_daemon.lib import clock

Key = tuple[str, str, str]

# The fields that carry the occurrence. ts, kind and status are not compared.
_FIELDS = ("start", "end", "title", "attendees", "location", "conference")


def key(event: CalendarEvent) -> Key:
    return (event.source, event.uid, event.occurrence)


def state(records: Iterable[Mapping[str, object]]) -> dict[Key, CalendarEvent]:
    """The last record of each occurrence, from the component's own stream."""
    last: dict[Key, CalendarEvent] = {}
    for record in records:
        if record.get("kind") != "event":
            continue
        try:
            event = CalendarEvent.model_validate(record)
        except ValueError:
            continue
        last[key(event)] = event
    return last


def changes(
    last: Mapping[Key, CalendarEvent],
    current: Iterable[CalendarEvent],
    *,
    start: datetime,
    end: datetime,
) -> list[CalendarEvent]:
    """Records for the new, changed and gone-in-window occurrences."""
    written: list[CalendarEvent] = []
    seen: set[Key] = set()
    for event in current:
        seen.add(key(event))
        previous = last.get(key(event))
        if _unchanged(previous, event):
            continue
        written.append(event)
    for occurrence, previous in last.items():
        if occurrence in seen or previous.status != "confirmed":
            continue
        if not _inside(previous, start, end):
            continue
        written.append(previous.model_copy(update={"status": "cancelled"}))
    return sorted(written, key=lambda event: (event.occurrence, event.start, event.uid))


def _unchanged(previous: CalendarEvent | None, event: CalendarEvent) -> bool:
    """The last record already says what the feed says now."""
    if previous is None or previous.status != "confirmed":
        return False
    return _same(previous, event)


def _same(before: CalendarEvent, after: CalendarEvent) -> bool:
    return all(getattr(before, name) == getattr(after, name) for name in _FIELDS)


def _inside(event: CalendarEvent, start: datetime, end: datetime) -> bool:
    return clock.parse_iso(event.start) < end and clock.parse_iso(event.end) > start
