"""Pure: iCal bytes and a window to the occurrences inside it.

Drops all-day events, free events (``TRANSP:TRANSPARENT``), cancelled events,
and events the owner declined (ADR-0025 "Fetch and parse"). Keeps its own two
conference patterns, so it imports no signals code (ADR-0014 "Meeting
detection").

A ``DATE-TIME`` without a zone is a floating time: RFC 5545 says it is in the
reader's local zone, so it is read in the host's zone, not in UTC.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import icalendar
import recurring_ical_events

from odsod_daemon.components.calendar.config import CalendarSource
from odsod_daemon.components.calendar.contract import CalendarEvent
from odsod_daemon.lib import clock

_MEET = re.compile(r"meet\.google\.com/([a-z]{3}-[a-z]{4}-[a-z]{3})")
_TEAMS = re.compile(r"19:meeting_[^@\s&/]+@thread\.[a-z0-9]+")
# The first field that holds a conference link wins, in this order.
_CONFERENCE_FIELDS = ("X-GOOGLE-CONFERENCE", "URL", "LOCATION", "DESCRIPTION")


class FeedError(ValueError):
    """The feed does not parse."""


def events(
    data: bytes,
    source: CalendarSource,
    start: datetime,
    end: datetime,
) -> list[CalendarEvent]:
    """The occurrences of a feed that overlap ``[start, end)``."""
    try:
        calendar = icalendar.Calendar.from_ical(data)
        occurrences = recurring_ical_events.of(calendar).between(start, end)
    except Exception as error:
        raise FeedError(" ".join(str(error).splitlines())) from error
    start, end = _utc(start), _utc(end)
    found = [
        event
        for component in occurrences
        if (event := _event(component, source, start, end)) is not None
    ]
    return sorted(found, key=lambda event: (event.occurrence, event.start, event.uid))


def _event(
    component: Any,
    source: CalendarSource,
    start: datetime,
    end: datetime,
) -> CalendarEvent | None:
    begin = _time(component.get("DTSTART"))
    if begin is None:
        return None
    finish = _finish(component, begin)
    if finish <= start or begin >= end:
        return None
    if _value(component, "TRANSP") == "TRANSPARENT":
        return None
    if _value(component, "STATUS") == "CANCELLED":
        return None
    if _declined(component, source.owner_emails):
        return None
    original = _time(component.get("RECURRENCE-ID")) or begin
    return CalendarEvent(
        source=source.name,
        uid=_text(component.get("UID")),
        occurrence=clock.iso(original),
        start=clock.iso(begin),
        end=clock.iso(finish),
        title=_text(component.get("SUMMARY")),
        attendees=_attendees(component),
        location=_text(component.get("LOCATION")) or None,
        conference=_conference(component),
    )


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        # A floating time is in the host's zone (RFC 5545).
        moment = moment.astimezone()
    return moment.astimezone(UTC)


def _time(value: Any) -> datetime | None:
    """A timed value in UTC. A date value is all-day and gives None."""
    if value is None:
        return None
    moment = value.dt
    if not isinstance(moment, datetime):
        return None
    return _utc(moment)


def _finish(component: Any, begin: datetime) -> datetime:
    finish = _time(component.get("DTEND"))
    if finish is not None:
        return finish
    duration = component.get("DURATION")
    if duration is not None and isinstance(duration.dt, timedelta):
        return begin + duration.dt
    return begin


def _value(component: Any, name: str) -> str:
    value = component.get(name)
    return "" if value is None else str(value).upper()


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _list(component: Any, name: str) -> list[Any]:
    value = component.get(name)
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _email(attendee: Any) -> str:
    address = str(attendee).strip()
    prefix = "mailto:"
    if address.lower().startswith(prefix):
        address = address[len(prefix) :]
    return address.strip()


def _attendees(component: Any) -> list[str]:
    names: set[str] = set()
    for attendee in _list(component, "ATTENDEE"):
        name = _text(attendee.params.get("CN")) or _email(attendee)
        if name:
            names.add(name)
    return sorted(names)


def _declined(component: Any, owner_emails: list[str]) -> bool:
    owners = {email.strip().lower() for email in owner_emails}
    if not owners:
        return False
    return any(
        _email(attendee).lower() in owners
        and str(attendee.params.get("PARTSTAT", "")).upper() == "DECLINED"
        for attendee in _list(component, "ATTENDEE")
    )


def _conference(component: Any) -> str | None:
    for name in _CONFERENCE_FIELDS:
        for value in _list(component, name):
            text = unquote(str(value))
            meet = _MEET.search(text)
            if meet is not None:
                return meet.group(1)
            teams = _TEAMS.search(text)
            if teams is not None:
                return teams.group(0)
    return None
