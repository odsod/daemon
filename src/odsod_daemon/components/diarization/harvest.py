"""Pure harvest selection: which audio ranges become voice samples.

The pipeline cuts the ranges this module picks and embeds them into
``voices/`` (ADR-0028, algorithm step 1). Two sources give a clean voiceprint:

- dictation: the owner's own close-talk clips, short enough to hold no echo;
- signals: ``sys`` lines where the browser named exactly one other person for
  the whole line. A line is skipped when the speaker set changes inside it,
  when nobody or several people speak, or when the name is the owner.
"""

from __future__ import annotations

import bisect
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from odsod_daemon.lib import clock

Record = dict[str, Any]


@dataclass(frozen=True)
class Sample:
    """One range to cut and embed."""

    name: str
    source: Literal["owner", "signal"]
    start: str
    end: str
    duration_s: float
    # The record this range came from: the dictation id or the line's input.
    input: str


def _ident(record: Record) -> str | None:
    value = record.get("input") or record.get("id")
    return str(value) if value else None


def _length(record: Record) -> float:
    start = clock.parse_iso(record["start"])
    end = clock.parse_iso(record["end"])
    return max(0.0, (end - start).total_seconds())


def _failed(record: Record) -> bool:
    """A record with an outcome other than ``ok`` holds no voice to embed.

    A dictation utterance record carries no ``outcome``; the ``text`` records
    the pipeline harvests do.
    """
    outcome = record.get("outcome")
    return outcome is not None and outcome != "ok"


def _sample(
    record: Record, name: str, source: Literal["owner", "signal"]
) -> Sample | None:
    ident = _ident(record)
    if ident is None:
        return None
    return Sample(
        name=name,
        source=source,
        start=record["start"],
        end=record["end"],
        duration_s=_length(record),
        input=ident,
    )


class Speaking:
    """The speaking state of one meeting over time.

    A ``speaking`` record holds the set of names until the next one
    (ADR-0010), so the state at a moment is the last record at or before it.
    """

    def __init__(self, events: Sequence[Record]) -> None:
        # A meeting end clears the set even without a trailing speaking record.
        ordered = sorted(
            (
                event
                for event in events
                if event.get("kind") in {"speaking", "meeting-end"}
            ),
            key=_at,
        )
        self.times = [_at(event) for event in ordered]
        self.states = [
            list(event.get("names") or []) if event.get("kind") == "speaking" else []
            for event in ordered
        ]

    def at(self, moment: datetime) -> list[str]:
        index = bisect.bisect_right(self.times, moment) - 1
        return self.states[index] if index >= 0 else []

    def holds(self, start: datetime, end: datetime) -> bool:
        """One state from ``start`` to ``end``: no change strictly inside.

        ``end`` is exclusive, so a change at exactly ``end`` still holds.
        """
        return bisect.bisect_left(self.times, end) == bisect.bisect_right(
            self.times, start
        )


def _at(record: Record) -> datetime:
    return clock.parse_iso(record.get("at", record["ts"]))


def owner(
    utterances: Sequence[Record],
    *,
    name: str,
    min_sample_s: float,
    done: Collection[str] = (),
) -> list[Sample]:
    """Dictation clips long enough to embed, oldest first."""
    samples = []
    for record in sorted(utterances, key=lambda record: record["start"]):
        if record.get("channel") != "dic" or _failed(record):
            continue
        if _ident(record) in done or _length(record) < min_sample_s:
            continue
        sample = _sample(record, name, "owner")
        if sample is not None:
            samples.append(sample)
    return samples


def signal(
    lines: Sequence[Record],
    speaking: Sequence[Record],
    *,
    excluded: Collection[str],
    min_sample_s: float,
    done: Collection[str] = (),
) -> list[Sample]:
    """``sys`` lines with one other person speaking throughout, oldest first.

    ``speaking`` holds the records of one meeting; the caller scopes them by
    platform and code. ``excluded`` holds the owner's name and aliases.
    """
    state = Speaking(speaking)
    skip = {name.casefold() for name in excluded}
    samples = []
    for record in sorted(lines, key=lambda record: record["start"]):
        # A sys line always comes from text/, which has an outcome.
        if record.get("channel") != "sys" or record.get("outcome") != "ok":
            continue
        if _ident(record) in done or _length(record) < min_sample_s:
            continue
        start = clock.parse_iso(record["start"])
        end = clock.parse_iso(record["end"])
        names = state.at(start)
        if len(names) != 1 or names[0].casefold() in skip:
            continue
        if not state.holds(start, end):
            continue
        sample = _sample(record, names[0], "signal")
        if sample is not None:
            samples.append(sample)
    return samples


def capped(
    samples: Sequence[Sample],
    max_per_speaker: int | None,
    counts: Mapping[str, int],
) -> list[Sample]:
    """The samples that keep each speaker under ``max_per_speaker`` (ADR-0028).

    ``counts`` is how many samples each name already has in ``voices/``, so a
    cap of 5 means five in total, not five per run. ``None`` takes all.
    """
    if max_per_speaker is None:
        return list(samples)
    used = dict(counts)
    kept: list[Sample] = []
    for sample in samples:
        if used.get(sample.name, 0) >= max_per_speaker:
            continue
        used[sample.name] = used.get(sample.name, 0) + 1
        kept.append(sample)
    return kept


def bounded(samples: Sequence[Sample], max_s: float | None) -> list[Sample]:
    """The first samples up to ``max_s`` of audio (ADR-0028 step 1).

    The first sample always goes in, even when it alone is longer than the
    budget; otherwise a budget below the clip length would harvest nothing,
    ever. ``None`` takes all.
    """
    if max_s is None:
        return list(samples)
    chosen: list[Sample] = []
    total = 0.0
    for sample in samples:
        if chosen and total + sample.duration_s > max_s:
            break
        chosen.append(sample)
        total += sample.duration_s
    return chosen
