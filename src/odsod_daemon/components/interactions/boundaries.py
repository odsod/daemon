"""Detect closed interactions from times only."""

import bisect
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.components.interactions.contract import EndCause
from odsod_daemon.lib import audio, clock

Record = dict[str, Any]
# Only these events hold an interaction open or close it.
BOUNDARY_EVENTS = frozenset({"pin", "meeting-start", "meeting-end"})


def at(record: Record) -> datetime:
    return clock.parse_iso(record.get("at", record["ts"]))


class Timeline:
    """Boundary events with their times parsed once, sorted for bisect."""

    def __init__(self, events: Iterable[Record]) -> None:
        pairs = sorted(
            (
                (at(event), event)
                for event in events
                if event["kind"] in BOUNDARY_EVENTS
            ),
            key=lambda pair: pair[0],
        )
        self.times = [time for time, _ in pairs]
        self.pins = [time for time, event in pairs if event["kind"] == "pin"]
        self.meetings = [time for time, event in pairs if event["kind"] != "pin"]
        # The meeting after each event, so meeting_at() bisects, not scans.
        self.states: list[Record | None] = []
        self.ends: dict[tuple[str, str], list[datetime]] = {}
        meeting = None
        for time, event in pairs:
            if event["kind"] == "meeting-start":
                meeting = event
            elif event["kind"] == "meeting-end":
                if meeting and key(event) == key(meeting):
                    meeting = None
                ended = key(event)
                if ended is not None:
                    self.ends.setdefault(ended, []).append(time)
            self.states.append(meeting)

    def meeting_at(self, moment: datetime) -> Record | None:
        index = bisect.bisect_right(self.times, moment) - 1
        return self.states[index] if index >= 0 else None

    def same_meeting_open(self, start: datetime, until: datetime) -> bool:
        """The same meeting is open at ``start`` and at ``until`` (ADR-0016)."""
        opened = key(self.meeting_at(start))
        if opened is None or opened != key(self.meeting_at(until)):
            return False
        if start > until:
            return True
        ends = self.ends.get(opened, [])
        return bisect.bisect_right(ends, start) == bisect.bisect_right(ends, until)

    def change(
        self, start: datetime, until: datetime
    ) -> Literal["pin", "meeting"] | None:
        """The kind of boundary event in ``(start, until]``, if any."""
        if start > until:
            return None
        if bisect.bisect_right(self.pins, start) != bisect.bisect_right(
            self.pins, until
        ):
            return "pin"
        if bisect.bisect_right(self.meetings, start) != bisect.bisect_right(
            self.meetings, until
        ):
            return "meeting"
        return None


def meeting_at(events: Iterable[Record] | Timeline, moment: datetime) -> Record | None:
    timeline = events if isinstance(events, Timeline) else Timeline(events)
    return timeline.meeting_at(moment)


def key(meeting: Record | None) -> tuple[str, str] | None:
    return (
        (meeting["platform"], meeting["code"])
        if meeting and "platform" in meeting
        else None
    )


def same_meeting_open(
    events: Iterable[Record] | Timeline, start: datetime, until: datetime
) -> bool:
    """The same meeting is open at ``start`` and at ``until`` (ADR-0016)."""
    timeline = events if isinstance(events, Timeline) else Timeline(events)
    return timeline.same_meeting_open(start, until)


@dataclass
class Boundary:
    id: str
    start: datetime
    end: datetime
    meeting: Record | None
    end_cause: EndCause
    inputs: list[str]
    # The meeting start, when this is the meeting's first interaction.
    meeting_start: datetime | None = None


def detect(
    utterances: list[Record],
    events: list[Record],
    coverage: list[Record],
    capture: list[Record],
    now: datetime,
    config: InteractionsConfig,
    *,
    channels: tuple[str, ...] = audio.CHANNELS,
) -> list[Boundary]:
    timeline = Timeline(events)
    capture = sorted(capture, key=at)
    off = []
    for i, event in enumerate(capture):
        kind = event["kind"]
        if kind == "start" and event.get("prev_end"):
            off.append(
                (
                    clock.parse_iso(event["prev_end"]),
                    clock.parse_iso(event["audio_start"]),
                    event.get("channel"),
                )
            )
        elif kind == "gap":
            off.append(
                (
                    clock.parse_iso(event["start"]),
                    clock.parse_iso(event["end"]),
                    event.get("channel"),
                )
            )
        elif kind == "stop":
            next_start = next(
                (
                    e
                    for e in capture[i + 1 :]
                    if e["kind"] == "start" and e.get("channel") == event.get("channel")
                ),
                None,
            )
            off.append(
                (
                    at(event),
                    clock.parse_iso(next_start["audio_start"]) if next_start else now,
                    event.get("channel"),
                )
            )
    covered = []
    for channel in channels:
        end = max(
            (clock.parse_iso(c["end"]) for c in coverage if c["channel"] == channel),
            default=datetime.min.replace(tzinfo=now.tzinfo),
        )
        for start, stop, source_channel in sorted(off):
            if source_channel in (None, channel) and start <= end <= stop:
                end = stop
        covered.append(end)
    horizon = min(covered)
    result = []
    opened: Boundary | None = None

    def cause(
        boundary: Boundary, until: datetime, *, trailing: bool = False
    ) -> EndCause:
        change = timeline.change(boundary.end if trailing else boundary.start, until)
        if change is not None:
            return change
        code = (boundary.meeting or {}).get("code", "")
        cutoff = config.meeting_cutoffs.get(code, config.silence_cutoff_s)
        if (until - boundary.end).total_seconds() < cutoff:
            return None
        # A silence never closes while the same meeting holds the gap open.
        protected = code and code not in config.meeting_cutoffs
        if protected and timeline.same_meeting_open(boundary.end, until):
            return None
        return "silence"

    for utterance in sorted(utterances, key=lambda u: (u["start"], u["id"])):
        start, end = map(clock.parse_iso, (utterance["start"], utterance["end"]))
        why = cause(opened, start) if opened else None
        if opened and why:
            opened.end_cause = why
            result.append(opened)
            opened = None
        if opened is None:
            ident = (
                start.strftime("%Y%m%dT%H%M%S.") + f"{start.microsecond // 1000:03d}Z"
            )
            meeting = timeline.meeting_at(start)
            opened = Boundary(ident, start, end, meeting, None, [])
            began = at(meeting) if meeting else None
            if began and began < start and (not result or result[-1].end < began):
                opened.meeting_start = began
        opened.inputs.append(utterance["id"])
        opened.end = max(opened.end, end)
    if opened and horizon >= opened.end:
        # Only events after the last speech can close the trailing range.
        why = cause(opened, horizon, trailing=True)
        if why:
            opened.end_cause = why
            result.append(opened)
    return result
