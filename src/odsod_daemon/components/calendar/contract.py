"""Models of what the calendar component writes, and the config control reads."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Control reads the ``calendar`` section to render the ``odsodctl status``
# line, so the seam exposes the section model here (ADR-0010 "The seams").
from odsod_daemon.components.calendar.config import CalendarConfig, CalendarSource

__all__ = [
    "STATE_SEPARATOR",
    "CalendarConfig",
    "CalendarEvent",
    "CalendarSource",
]

# The calendar-unavailable fault message ends with the source state, after this
# separator: "calendar `work`: no fetch for 1 h: locked".
STATE_SEPARATOR = ": "


class CalendarEvent(BaseModel):
    """One occurrence change in ``events/calendar/`` (ADR-0025 "Writes")."""

    model_config = ConfigDict(extra="allow")

    # Every record has ts (ADR-0010); the service fills it at the write.
    ts: str = ""
    kind: Literal["event"] = "event"
    source: str
    uid: str
    occurrence: str
    start: str
    end: str
    title: str = ""
    attendees: list[str] = Field(default_factory=list)
    location: str | None = None
    conference: str | None = None
    status: Literal["confirmed", "cancelled"] = "confirmed"
