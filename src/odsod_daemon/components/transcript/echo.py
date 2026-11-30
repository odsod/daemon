"""Pure echo decision using sys coverage, pending utterances, and text."""

import bisect
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from odsod_daemon.components.transcript.config import TranscriptConfig
from odsod_daemon.lib import audio, clock, textmatch


def overlaps(record: dict, start: datetime, end: datetime) -> bool:
    return (
        clock.parse_iso(record["start"]) < end
        and clock.parse_iso(record["end"]) > start
    )


class _Series:
    """Records sorted by start, with their times parsed once."""

    def __init__(self, records: Iterable[dict]) -> None:
        items = sorted(
            (
                (
                    clock.parse_iso(record["start"]),
                    clock.parse_iso(record["end"]),
                    record,
                )
                for record in records
            ),
            key=lambda item: item[0],
        )
        self.items = items
        self.starts = [start for start, _, _ in items]
        # No record can reach back further than its own span.
        self.span = max((end - start for start, end, _ in items), default=timedelta())

    def overlapping(self, start: datetime, end: datetime) -> Iterator[dict]:
        first = bisect.bisect_left(self.starts, start - self.span)
        last = bisect.bisect_left(self.starts, end)
        return (record for _, stop, record in self.items[first:last] if stop > start)


@dataclass
class Index:
    """What every held mic line of one flush needs to look up."""

    completed: set[str]
    utterances: _Series
    texts: _Series


def index(utterances: list[dict], texts: list[dict]) -> Index:
    return Index(
        completed={r["input"] for r in texts},
        utterances=_Series(r for r in utterances if r["channel"] == "sys"),
        texts=_Series(
            r
            for r in texts
            if r["channel"] == "sys" and r["outcome"] == "ok" and r.get("text")
        ),
    )


def decide(
    mic: dict,
    index: Index,
    coverage: dict[str, datetime],
    now: datetime,
    config: TranscriptConfig,
    *,
    channels: tuple[str, ...] = audio.CHANNELS,
) -> Literal["hold", "drop", "keep"]:
    if "sys" not in channels:
        return "keep"
    start = clock.parse_iso(mic["start"]) - timedelta(seconds=config.echo_tolerance_s)
    end = clock.parse_iso(mic["end"]) + timedelta(seconds=config.echo_tolerance_s)
    waiting = (
        coverage.get("sys") is None
        or coverage["sys"] < end
        or any(
            r["id"] not in index.completed
            for r in index.utterances.overlapping(start, end)
        )
    )
    if waiting:
        age = (now - clock.parse_iso(mic["ts"])).total_seconds()
        return "hold" if age < config.echo_hold_max_s else "keep"
    candidates = [r["text"] for r in index.texts.overlapping(start, end)]
    if candidates:
        candidates.append(" ".join(candidates))
    return (
        "drop"
        if any(
            textmatch.overlap(mic["text"], text) >= config.echo_threshold
            for text in candidates
        )
        else "keep"
    )
