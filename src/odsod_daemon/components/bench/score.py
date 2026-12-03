"""Scoring: normalization, WER, glossary hits and latency percentiles."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import permutations

KEEP = {"'", "-"}


def normalize(text: str) -> str:
    """NFC, lower case, punctuation to space, collapsed spaces."""
    lowered = unicodedata.normalize("NFC", text).lower()
    kept = [char if char.isalnum() or char in KEEP else " " for char in lowered]
    return " ".join("".join(kept).split())


def _jiwer():
    import jiwer

    return jiwer


def word_error_rate(
    references: Sequence[str], hypotheses: Sequence[str]
) -> float | None:
    """Corpus WER over normalized pairs. None with no reference words."""
    pairs = [
        (normalize(reference), normalize(hypothesis))
        for reference, hypothesis in zip(references, hypotheses, strict=True)
        if normalize(reference)
    ]
    if not pairs:
        return None
    refs, hyps = zip(*pairs, strict=True)
    return float(_jiwer().wer(list(refs), list(hyps)))


def glossary_hits(
    references: Sequence[str],
    outputs: Sequence[str],
    terms: Iterable[str],
) -> tuple[int, int]:
    """Terms of the reference that the output spells the same. (hits, total)."""
    normalized_terms = [normalize(term) for term in terms]
    normalized_terms = [term for term in normalized_terms if term]
    hits = 0
    total = 0
    for reference, output in zip(references, outputs, strict=True):
        reference_text = normalize(reference)
        output_text = normalize(output)
        for term in normalized_terms:
            if f" {term} " in f" {reference_text} ":
                total += 1
                if f" {term} " in f" {output_text} ":
                    hits += 1
    return hits, total


def phantom_rate(references: Sequence[str], outputs: Sequence[str]) -> float | None:
    """Share of no-speech cases that still give output. None with no such case."""
    pairs = [
        (normalize(reference), normalize(output))
        for reference, output in zip(references, outputs, strict=True)
        if not normalize(reference)
    ]
    if not pairs:
        return None
    return sum(1 for _, output in pairs if output) / len(pairs)


def lost_rate(
    references: Sequence[str], outputs: Sequence[str], *, min_words: int = 3
) -> float | None:
    """Share of speech cases of ``min_words`` or more that give no output.

    None with no such case. Shorter lines carry little meaning (AC-19).
    """
    pairs = [
        (normalize(reference), normalize(output))
        for reference, output in zip(references, outputs, strict=True)
        if len(normalize(reference).split()) >= max(min_words, 1)
    ]
    if not pairs:
        return None
    return sum(1 for _, output in pairs if not output) / len(pairs)


def percentile(values: Sequence[float], quantile: float) -> float | None:
    """Nearest-rank percentile. None for an empty sequence."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(quantile * len(ordered)))
    return ordered[rank - 1]


@dataclass(frozen=True)
class SpeakerLine:
    """One transcript line for the speaker measures: truth against output."""

    truth: str
    produced: str
    # The produced cluster of its case, or None when the line has none.
    cluster: str | None
    seconds: float
    # The case it belongs to: cluster ids are only unique inside one case.
    case: str = ""
    # Inside a meeting the browser names every speaker (AC-4).
    meeting: bool = False


def speaker_accuracy(lines: Sequence[SpeakerLine], known: set[str]) -> float | None:
    """Share of speech time with the right name (AC-4, AC-22).

    Known voices count everywhere. An unknown voice counts only inside a
    meeting, where the browser names it too; outside one, diarization can
    only cluster it, and `cluster_accuracy` scores that (AC-22).
    """
    scored = [line for line in lines if line.truth in known or line.meeting]
    total = sum(line.seconds for line in scored)
    if total <= 0:
        return None
    right = sum(line.seconds for line in scored if line.produced == line.truth)
    return right / total


def _unknown(lines: Sequence[SpeakerLine], known: set[str]) -> list[SpeakerLine]:
    return [line for line in lines if line.truth not in known]


MAX_ASSIGNMENT = 7
"""Above this many clusters or speakers the mapping is greedy, not exact."""


def _assignment(lines: Sequence[SpeakerLine]) -> dict[str, str]:
    """The one-to-one cluster to speaker map that keeps the most time.

    Each cluster and each true speaker is used once, so splitting one voice
    into ten clusters cannot score 10/10.
    """
    weights: dict[tuple[str, str], float] = {}
    for line in lines:
        if line.cluster is None:
            continue
        key = (line.cluster, line.truth)
        weights[key] = weights.get(key, 0.0) + line.seconds
    clusters = sorted({cluster for cluster, _ in weights})
    speakers = sorted({name for _, name in weights})
    if not clusters or not speakers:
        return {}
    if max(len(clusters), len(speakers)) > MAX_ASSIGNMENT:
        mapping: dict[str, str] = {}
        used: set[str] = set()
        for (cluster, name), _weight in sorted(
            weights.items(), key=lambda item: item[1], reverse=True
        ):
            if cluster in mapping or name in used:
                continue
            mapping[cluster] = name
            used.add(name)
        return mapping
    size = max(len(clusters), len(speakers))
    padded_clusters = [
        *clusters,
        *[f"~c{index}" for index in range(size - len(clusters))],
    ]
    padded_speakers = [
        *speakers,
        *[f"~s{index}" for index in range(size - len(speakers))],
    ]
    best: dict[str, str] = {}
    best_score = -1.0
    for order in permutations(padded_speakers):
        score = sum(
            weights.get((cluster, name), 0.0)
            for cluster, name in zip(padded_clusters, order, strict=True)
        )
        if score > best_score:
            best_score = score
            # Under-splitting leaves spare speakers at the end of ``order``;
            # the real clusters are its first ``len(clusters)`` entries.
            best = {
                cluster: name
                for cluster, name in zip(clusters, order, strict=False)
                if not name.startswith("~s")
            }
    return best


def cluster_accuracy(lines: Sequence[SpeakerLine], known: set[str]) -> float | None:
    """Share of unknown-voice time in the right `Speaker N` cluster (AC-22).

    The clusters of one case are assigned one-to-one to its unknown speakers;
    a line without a cluster counts as wrong.
    """
    unknown = _unknown(lines, known)
    total = sum(line.seconds for line in unknown)
    if total <= 0:
        return None
    right = 0.0
    for case in sorted({line.case for line in unknown}):
        group = [line for line in unknown if line.case == case]
        mapping = _assignment(group)
        right += sum(
            line.seconds
            for line in group
            if line.cluster is not None and mapping.get(line.cluster) == line.truth
        )
    return right / total


def voiceprint_far(lines: Sequence[SpeakerLine], known: set[str]) -> float | None:
    """Share of unknown-voice time given a known person's name (AC-23)."""
    unknown = _unknown(lines, known)
    total = sum(line.seconds for line in unknown)
    if total <= 0:
        return None
    wrong = sum(line.seconds for line in unknown if line.produced in known)
    return wrong / total


def diarize_rtf(pairs: Sequence[tuple[float, float]]) -> float | None:
    """Diarization seconds per audio second, over (ms, seconds) pairs."""
    audio = sum(seconds for _, seconds in pairs)
    if audio <= 0:
        return None
    return sum(ms / 1000 for ms, _ in pairs) / audio
