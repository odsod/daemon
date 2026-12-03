"""Name each line from the browser's speaking signal and from diarization.

Pure: intervals in, one name out. The rules are ADR-0016 "Batch pass" step 6
and ADR-0028: a recorder's `mic` takes the overlapping cluster, a desktop
`mic` is the owner, and a `sys` line combines the browser's speaking
indicator with the cluster through `speaker_precedence`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np

from odsod_daemon.components.diarization.contract import (
    ClusterInfo,
    DiarizationRecord,
    Segment,
)
from odsod_daemon.components.interactions.boundaries import Record, at, key
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.lib import clock

# A recorder root's mic hears everyone at the table (ADR-0026).
ROOM = "Room"
OTHERS = "Others"
# A line meets a turn padded; a turn up to 1 s away still names the line
# (ADR-0016). The pad never adds to that reach.
PAD_S = 0.2
NEAREST_S = 1.0
# cluster_vote: the browser name must hold this share of a cluster's time.
VOTE_SHARE = 0.6


@dataclass(frozen=True)
class Voices:
    """What one diarization record says about this interaction."""

    clusters: dict[str, ClusterInfo] = field(default_factory=dict)
    segments: list[Segment] = field(default_factory=list)

    @classmethod
    def of(cls, record: DiarizationRecord | None) -> Voices:
        """The clusters of an `ok` record; nothing for any other outcome."""
        if record is None or record.outcome != "ok":
            return cls()
        return cls(clusters=dict(record.clusters), segments=list(record.segments))

    def label(self, cluster: str | None) -> str | None:
        """The cluster's label: a person's name or `Speaker N`."""
        info = self.clusters.get(cluster or "")
        return info.label if info is not None else None

    def name(self, cluster: str | None) -> str | None:
        """The person a print named, or None while the voice is unknown."""
        info = self.clusters.get(cluster or "")
        return info.name if info is not None else None


def assign(
    lines: list[tuple[float, float]],
    segments: list[Segment],
    *,
    pad_s: float = PAD_S,
    nearest_s: float = NEAREST_S,
) -> list[str | None]:
    """Give each line the cluster it overlaps most, else the nearest one.

    Lines and segments are in seconds from the interaction start. A line is
    padded by ``pad_s``. A line with no overlap takes the cluster of a segment
    up to ``nearest_s`` away; further than that it stays unnamed, because a
    line of pure silence belongs to nobody.
    """
    ordered = sorted(segments, key=lambda seg: (seg.start_s, seg.end_s))
    if not ordered:
        return [None] * len(lines)
    starts = np.array([seg.start_s for seg in ordered], dtype=np.float64)
    # The engine may nest a segment inside another, so the raw ends are not
    # sorted. Overlap uses them as they are; the searches use their running
    # maximum, which is sorted, and remember which segment holds it.
    ends = np.array([seg.end_s for seg in ordered], dtype=np.float64)
    ends_max = np.maximum.accumulate(ends)
    holders = np.maximum.accumulate(np.where(ends == ends_max, np.arange(ends.size), 0))
    clusters = [seg.cluster for seg in ordered]
    result: list[str | None] = []
    for start, end in lines:
        low, high = start - pad_s, end + pad_s
        # Both sides are strict, so a padded edge that only touches a segment
        # leaves it to the nearest fallback instead of a zero-length overlap.
        first = int(np.searchsorted(ends_max, low, side="right"))
        last = int(np.searchsorted(starts, high, side="left"))
        totals: dict[str, float] = {}
        for index in range(first, last):
            overlap = min(float(ends[index]), high) - max(float(starts[index]), low)
            if overlap > 0:
                cluster = clusters[index]
                totals[cluster] = totals.get(cluster, 0.0) + overlap
        if totals:
            result.append(max(totals, key=lambda cluster: totals[cluster]))
            continue
        # The pad is a matching aid, not reach: the gap comes from the line.
        gap_left = start - float(ends_max[first - 1]) if first > 0 else math.inf
        gap_right = float(starts[last]) - end if last < len(clusters) else math.inf
        if gap_left <= nearest_s and gap_left <= gap_right:
            result.append(clusters[int(holders[first - 1])])
        elif gap_right <= nearest_s:
            result.append(clusters[last])
        else:
            result.append(None)
    return result


def browser_seconds(
    line: Record,
    meeting: Record | None,
    events: list[Record],
    config: InteractionsConfig,
) -> dict[str, float]:
    """Seconds of each person's speaking signal inside the padded line."""
    if not meeting:
        return {}
    start = clock.parse_iso(line["start"]) - timedelta(seconds=config.speaker_pad_s)
    end = clock.parse_iso(line["end"]) + timedelta(seconds=config.speaker_pad_s)
    changes = sorted(
        (
            e
            for e in events
            if e["kind"] in {"speaking", "meeting-end"}
            and key(e) == key(meeting)
            and at(e) >= at(meeting)
        ),
        key=at,
    )
    totals: dict[str, float] = {}
    excluded = {n.casefold() for n in [config.owner_name, *config.owner_aliases]}
    for i, event in enumerate(changes):
        stop = at(changes[i + 1]) if i + 1 < len(changes) else end
        overlap = max(0.0, (min(end, stop) - max(start, at(event))).total_seconds())
        for name in event.get("names", []):
            if name.casefold() not in excluded:
                totals[name] = totals.get(name, 0) + overlap
    return totals


def browser_name(
    line: Record,
    meeting: Record | None,
    events: list[Record],
    config: InteractionsConfig,
) -> str | None:
    """The name with the greatest speaking overlap, if anyone speaks."""
    totals = browser_seconds(line, meeting, events, config)
    return max(
        (n for n in totals if totals[n] > 0), key=lambda n: totals[n], default=None
    )


def vote(seconds: dict[str, float]) -> str | None:
    """The name the browser holds for `VOTE_SHARE` of the cluster's time."""
    total = sum(seconds.values())
    if total <= 0:
        return None
    name = max(seconds, key=lambda n: seconds[n])
    return name if seconds[name] / total >= VOTE_SHARE else None


def speaker(
    line: Record,
    meeting: Record | None,
    events: list[Record],
    config: InteractionsConfig,
    mic_name: str | None = None,
    *,
    recorder: bool = False,
    voiceprint: str | None = None,
    label: str | None = None,
    vote_name: str | None = None,
) -> str:
    """The name of one line: channel first, then the precedence rule.

    ``voiceprint`` is the person a print named, ``label`` the cluster's label
    (that name or `Speaker N`), and ``vote_name`` the browser name that holds
    the cluster under `cluster_vote`. Without diarization all three are None
    and the result is what it always was.
    """
    if line["channel"] == "mic":
        # Desktop mic is the owner; a recorder's mic hears the whole table.
        return (label or ROOM) if recorder else (mic_name or config.owner_name)
    browser = browser_name(line, meeting, events, config)
    if config.speaker_precedence == "voiceprint_first":
        # The print first, then the browser, then `Speaker N`.
        return voiceprint or browser or label or OTHERS
    if config.speaker_precedence == "cluster_vote":
        return vote_name or label or browser or OTHERS
    return browser or label or OTHERS


def name(
    lines: list[Record],
    start: datetime,
    meeting: Record | None,
    events: list[Record],
    config: InteractionsConfig,
    mic_name: str | None = None,
    *,
    recorder: bool = False,
    voices: Voices | None = None,
) -> list[Record]:
    """Set each speech line's `cluster` and `name`; notes pass through.

    ``start`` is the interaction start, which the cluster segments count from.
    The same line dicts come back, updated in place and in order.
    """
    speech = [line for line in lines if line["channel"] != "note"]
    clusters: list[str | None] = [None] * len(speech)
    # Diarization covers one channel: a recorder's mic, a desktop's sys. A
    # desktop mic line is the owner and never carries a cluster.
    diarized = "mic" if recorder else "sys"
    targets = [
        index for index, line in enumerate(speech) if line["channel"] == diarized
    ]
    if voices is not None and voices.segments and targets:
        spans = [
            (
                (clock.parse_iso(speech[index]["start"]) - start).total_seconds(),
                (clock.parse_iso(speech[index]["end"]) - start).total_seconds(),
            )
            for index in targets
        ]
        for index, cluster in zip(targets, assign(spans, voices.segments), strict=True):
            clusters[index] = cluster
    votes: dict[str, str | None] = {}
    if voices is not None and config.speaker_precedence == "cluster_vote":
        totals: dict[str, dict[str, float]] = {}
        for cluster, line in zip(clusters, speech, strict=True):
            if cluster is None or line["channel"] != "sys":
                continue
            by_name = totals.setdefault(cluster, {})
            for found, seconds in browser_seconds(
                line, meeting, events, config
            ).items():
                by_name[found] = by_name.get(found, 0.0) + seconds
        votes = {cluster: vote(by_name) for cluster, by_name in totals.items()}
    for cluster, line in zip(clusters, speech, strict=True):
        if cluster is not None:
            line["cluster"] = cluster
        line["name"] = speaker(
            line,
            meeting,
            events,
            config,
            mic_name,
            recorder=recorder,
            voiceprint=voices.name(cluster) if voices is not None else None,
            label=voices.label(cluster) if voices is not None else None,
            vote_name=votes.get(cluster or ""),
        )
    return lines
