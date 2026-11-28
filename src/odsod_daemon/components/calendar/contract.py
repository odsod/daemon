"""Models of what the calendar component writes."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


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
