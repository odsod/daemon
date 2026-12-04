"""Pure voice matching: vectors, cross-chunk linking and labels.

Nothing here imports sherpa-onnx or reads a file. The engine hands in the
cluster embeddings and these functions decide which clusters are one voice
and what each one is called (ADR-0028, "Algorithm").

Line assignment lives in ``interactions/speakers.py``: that subsystem reads
the record and needs it, and no other reader does (ADR-0016 step 6).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from odsod_daemon.components.diarization.contract import Segment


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


def merge(
    clusters: Sequence[Cluster], segments: Sequence[Segment], threshold: float
) -> tuple[list[Cluster], list[Segment]]:
    """Merge the most alike centroids while their cosine is at least ``threshold``.

    sherpa over-splits one voice at the cluster threshold, and the copies have
    near-identical centroids (OpenWhispr's post-pass, ADR-0028). The merged
    centroid is the duration-weighted mean, its duration is the sum, and the
    ids are numbered again by first speech, as ``link`` does.
    """
    live = {cluster.id: cluster for cluster in clusters}
    alias = {cluster.id: cluster.id for cluster in clusters}
    while len(live) > 1:
        ids = list(live)
        best, pair = -math.inf, None
        for position, left in enumerate(ids):
            for right in ids[position + 1 :]:
                score = cosine(live[left].embedding, live[right].embedding)
                if score > best:
                    best, pair = score, (left, right)
        if pair is None or best < threshold:
            break
        left, right = pair
        first, second = live[left], live[right]
        live[left] = Cluster(
            id=left,
            embedding=centroid(
                [first.embedding, second.embedding],
                [first.duration_s, second.duration_s],
            ),
            duration_s=first.duration_s + second.duration_s,
            first_s=min(first.first_s, second.first_s),
        )
        del live[right]
        for name, target in alias.items():
            if target == right:
                alias[name] = left
    if len(live) == len(clusters):
        return list(clusters), list(segments)
    order = sorted(live.values(), key=lambda cluster: cluster.first_s)
    ids = {cluster.id: f"c{position}" for position, cluster in enumerate(order)}
    merged = [
        Cluster(
            id=ids[cluster.id],
            embedding=cluster.embedding,
            duration_s=cluster.duration_s,
            first_s=cluster.first_s,
        )
        for cluster in order
    ]
    return merged, [
        segment.model_copy(
            update={"cluster": ids[alias.get(segment.cluster, segment.cluster)]}
        )
        for segment in segments
    ]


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
