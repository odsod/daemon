"""Pure voice matching: vectors, cross-chunk linking, labels and line overlap.

Nothing here imports sherpa-onnx or reads a file. The engine hands in the
cluster embeddings, the pipeline hands in the lines, and these functions
decide (ADR-0028, "Algorithm").
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from odsod_daemon.components.diarization.contract import Segment

# A line is padded before it meets a turn, because a turn starts late more
# often than early; a turn up to 1 s away still names the line (ADR-0016).
PAD_S = 0.2
NEAREST_S = 1.0


def l2norm(vector: np.ndarray) -> np.ndarray:
    """Unit length, or zeros for a zero vector. Keeps float32."""
    unit = np.asarray(vector, dtype=np.float32)
    length = float(np.linalg.norm(unit))
    return unit / length if length > 0 else np.zeros_like(unit)


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity of two vectors; 0.0 when either one is all zeros."""
    return float(np.dot(l2norm(a), l2norm(b)))


def centroid(vectors: Sequence[np.ndarray], weights: Sequence[float]) -> np.ndarray:
    """Duration-weighted mean of unit vectors, made unit length again."""
    if len(vectors) != len(weights):
        raise ValueError("one weight per vector")
    if not vectors:
        raise ValueError("no vectors")
    stacked = np.stack([l2norm(vector) for vector in vectors])
    scale = np.asarray(weights, dtype=np.float32)
    if np.any(scale < 0) or float(scale.sum()) <= 0:
        raise ValueError("weights must be zero or more, and add up to more than zero")
    return l2norm((stacked * scale[:, None]).sum(axis=0))


def choose(scores: Mapping[str, float], threshold: float, margin: float) -> str | None:
    """The person whose score clears both the threshold and the margin.

    The margin is the lead over the next person; with no second person it is
    the lead over 0.0. Two close people name nobody, which is safer than a
    wrong name (ADR-0028).
    """
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    name, best = ranked[0]
    if best < threshold:
        return None
    second = ranked[1][1] if len(ranked) > 1 else 0.0
    return name if best - second >= margin else None


@dataclass(frozen=True)
class Piece:
    """One cluster of one chunk, before cross-chunk linking."""

    # The engine's own cluster name within the chunk.
    cluster: str
    embedding: np.ndarray
    duration_s: float
    # Start of the cluster's first segment, seconds from the interaction start.
    first_s: float


@dataclass(frozen=True)
class Cluster:
    """One cluster over all chunks."""

    id: str
    embedding: np.ndarray
    duration_s: float
    first_s: float


@dataclass(frozen=True)
class Link:
    """Clusters over all chunks, and how each chunk's ids map to them."""

    clusters: list[Cluster]
    # One map per chunk: its own cluster id -> the linked cluster id.
    maps: list[dict[str, str]]


def link(chunks: Sequence[Sequence[Piece]], threshold: float) -> Link:
    """Link the clusters of consecutive chunks into one set.

    A piece joins the closest cluster whose centroid is at least ``threshold``
    similar; otherwise it starts a new cluster. A cluster's centroid is the
    duration-weighted mean of its pieces, so a long stretch outweighs a short
    one. Ids are ``c0``, ``c1``, ... in order of first speech.

    A piece only meets clusters that existed before its chunk started, and at
    most one piece per chunk joins each of them. The engine already split the
    voices inside one chunk; linking must not undo that, so two close clusters
    of one chunk stay apart, and one prior voice cannot swallow two of them.
    """
    members: list[list[tuple[np.ndarray, float]]] = []
    centres: list[np.ndarray] = []
    firsts: list[float] = []
    maps: list[dict[str, str]] = []
    for chunk in chunks:
        existing = len(centres)
        taken: set[int] = set()
        mapping: dict[str, str] = {}
        for piece in chunk:
            if piece.duration_s <= 0:
                raise ValueError(f"cluster {piece.cluster!r} holds no duration")
            embedding = l2norm(piece.embedding)
            index = -1
            best = -math.inf
            for candidate in range(existing):
                if candidate in taken:
                    continue
                score = cosine(centres[candidate], embedding)
                if score > best:
                    index, best = candidate, score
            if index < 0 or best < threshold:
                index = len(centres)
                members.append([])
                centres.append(embedding)
                firsts.append(piece.first_s)
            else:
                taken.add(index)
            members[index].append((embedding, piece.duration_s))
            centres[index] = centroid(
                [member for member, _ in members[index]],
                [duration for _, duration in members[index]],
            )
            firsts[index] = min(firsts[index], piece.first_s)
            mapping[piece.cluster] = str(index)
        maps.append(mapping)

    order = sorted(range(len(centres)), key=lambda index: firsts[index])
    ids = {index: f"c{position}" for position, index in enumerate(order)}
    clusters = [
        Cluster(
            id=ids[index],
            embedding=centres[index],
            duration_s=sum(duration for _, duration in members[index]),
            first_s=firsts[index],
        )
        for index in order
    ]
    return Link(
        clusters=clusters,
        maps=[{own: ids[int(linked)] for own, linked in m.items()} for m in maps],
    )


def display_labels(names: Sequence[str | None]) -> list[str]:
    """A name, or ``Speaker N`` for the Nth unnamed voice in this order.

    N counts unnamed voices only, so one named person and two unknown ones
    give "Speaker 1" and "Speaker 2" (ADR-0028, interactions AC-3).
    """
    labels = []
    number = 0
    for name in names:
        if name:
            labels.append(name)
        else:
            number += 1
            labels.append(f"Speaker {number}")
    return labels


def assign(
    lines: Sequence[tuple[float, float]],
    segments: Sequence[Segment],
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
