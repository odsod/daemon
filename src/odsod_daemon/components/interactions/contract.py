"""Models of what the interactions component writes."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal, Protocol

import yaml
from pydantic import BaseModel, ConfigDict

from odsod_daemon.lib import clock

Outcome = Literal["ok", "skipped", "failed"]
EndCause = Literal["silence", "meeting", "pin"] | None
Record = dict[str, Any]
SPEAKER_PAD_S = 0.5
"""Seconds a line is padded by when it meets the browser's speaking signal."""


class SpeakerConfig(Protocol):
    """The `interactions` settings that the browser speaking rule reads."""

    owner_name: str
    owner_aliases: list[str]
    speaker_pad_s: float


def at(record: Record) -> datetime:
    return clock.parse_iso(record.get("at") or record["ts"])


def key(meeting: Record | None) -> tuple[str, str] | None:
    return (
        (meeting["platform"], meeting["code"])
        if meeting and "platform" in meeting
        else None
    )


class MeetingRef(BaseModel):
    model_config = ConfigDict(extra="allow")

    platform: str
    code: str


class MeetingInfo(MeetingRef):
    """The document's meeting block: no raw event fields."""

    model_config = ConfigDict(extra="ignore")

    title: str


class Interaction(BaseModel):
    model_config = ConfigDict(extra="allow")

    ts: str
    kind: Literal["interaction"] = "interaction"
    id: str
    start: str
    end: str
    outcome: Outcome
    document: str | None = None
    meeting: MeetingRef | None = None
    error: str | None = None
    end_cause: EndCause = None
    lines: int | None = None


class FinishedInteraction(BaseModel):
    model_config = ConfigDict(extra="allow")

    ts: str
    kind: Literal["finished"] = "finished"
    document: str
    type: Literal["interactions"] = "interactions"
    id: str


class ClusterMatch(BaseModel):
    """One diarization cluster in the document: what the agent may reference."""

    model_config = ConfigDict(extra="ignore")

    label: str
    name: str | None = None
    score: float | None = None
    source: str | None = None


class CalendarMatch(BaseModel):
    """The matched calendar event in the document front matter."""

    model_config = ConfigDict(extra="ignore")

    source: str
    title: str
    start: str
    end: str
    attendees: list[str] = []


class InteractionDocument(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: Literal["interaction"] = "interaction"
    id: str
    host: str
    start: str
    end: str
    timezone: str
    meeting: MeetingInfo | None = None
    participants: list[str] = []
    # The matched calendar event (ADR-0025), or null.
    calendar: CalendarMatch | None = None
    # The meeting title when it says something, else the calendar title; null
    # when neither. The brain vault agent writes its own title and summary.
    title: str | None = None
    # One entry per diarization cluster (ADR-0028), or absent.
    diarization: dict[str, ClusterMatch] | None = None


# Public names used by readers in other subsystems.
InteractionRecord = Interaction
DocumentMeta = InteractionDocument


def browser_seconds(
    line: Record,
    meeting: Record | None,
    events: list[Record],
    config: SpeakerConfig,
) -> dict[str, float]:
    """Seconds of each person's speaking signal inside the padded line."""
    if not meeting:
        return {}
    start = clock.parse_iso(line["start"]) - timedelta(seconds=config.speaker_pad_s)
    end = clock.parse_iso(line["end"]) + timedelta(seconds=config.speaker_pad_s)
    changes = sorted(
        (
            event
            for event in events
            if event["kind"] in {"speaking", "meeting-end"}
            and key(event) == key(meeting)
            and at(event) >= at(meeting)
        ),
        key=at,
    )
    totals: dict[str, float] = {}
    excluded = {n.casefold() for n in [config.owner_name, *config.owner_aliases]}
    for index, event in enumerate(changes):
        stop = at(changes[index + 1]) if index + 1 < len(changes) else end
        overlap = max(0.0, (min(end, stop) - max(start, at(event))).total_seconds())
        if overlap <= 0:
            # An event that only touches the padded edge names nobody.
            continue
        for name in event.get("names", []):
            if name.casefold() not in excluded:
                totals[name] = totals.get(name, 0) + overlap
    return totals


def parse_front_matter(text: str) -> InteractionDocument:
    """Read the YAML front matter written by interactions."""
    if not text.startswith("---\n"):
        raise ValueError("missing front matter")
    try:
        value = yaml.safe_load(text[4:].split("\n---\n", 1)[0])
    except yaml.YAMLError as error:
        raise ValueError(f"bad front matter: {error}") from error
    return InteractionDocument.model_validate(value)
