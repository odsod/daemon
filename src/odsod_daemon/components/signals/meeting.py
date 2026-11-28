"""Meeting state machine. Pure: tab candidates and tile counts in, events out.

A candidate tab becomes a meeting only when its page shows a participant
tile. A short loss of tiles, a lost tab or a failed read waits for
``end_grace_s``. A tab that changes its code ends the meeting at once.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from odsod_daemon.components.signals.platforms.base import MeetingRef, same_meeting

Cause = Literal["left", "tab-closed"]


@dataclass(frozen=True)
class Start:
    ref: MeetingRef
    at: float


@dataclass(frozen=True)
class End:
    ref: MeetingRef
    at: float
    cause: Cause


Event = Start | End


class Meeting:
    def __init__(self, *, end_grace_s: float = 20.0) -> None:
        self._grace = end_grace_s
        self._ref: MeetingRef | None = None
        self._missing_at: float | None = None

    @property
    def active(self) -> MeetingRef | None:
        return self._ref

    def resume(self, ref: MeetingRef) -> None:
        """Adopt a meeting that an earlier process left open."""
        self._ref = ref
        self._missing_at = None

    def observe(
        self, now: float, ref: MeetingRef | None, tiles: int | None
    ) -> list[Event]:
        events: list[Event] = []
        if self._ref is not None:
            if ref is not None and not same_meeting(ref, self._ref):
                events.append(End(self._ref, now, "tab-closed"))
                self._end()
            elif ref is None or tiles is None or tiles == 0:
                why = self._missing(now, ref, tiles)
                if why is None:
                    return events
                at = now if self._missing_at is None else self._missing_at
                events.append(End(self._ref, at, why))
                self._end()
            else:
                self._missing_at = None

        if self._ref is None and ref is not None and tiles is not None and tiles > 0:
            self._ref = ref
            self._missing_at = None
            events.append(Start(ref, now))
        return events

    def _missing(
        self, now: float, ref: MeetingRef | None, tiles: int | None
    ) -> Cause | None:
        """Remember when the tab went missing. None while the grace holds."""
        if self._missing_at is None:
            self._missing_at = now
        if now - self._missing_at < self._grace:
            return None
        return "left" if ref is not None and tiles == 0 else "tab-closed"

    def _end(self) -> None:
        self._ref = None
        self._missing_at = None
