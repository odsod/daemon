"""Scoring: normalization, WER, glossary hits and latency percentiles."""

from __future__ import annotations

import math
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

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
    # The produced cluster, scoped to its case (`<case>:<cluster>`).
    cluster: str
    seconds: float


def speaker_accuracy(lines: Sequence[SpeakerLine]) -> float | None:
    """Share of speech time with the right name (AC-4, AC-22)."""
    total = sum(line.seconds for line in lines)
    if total <= 0:
        return None
    right = sum(line.seconds for line in lines if line.produced == line.truth)
    return right / total


def _unknown(lines: Sequence[SpeakerLine], known: set[str]) -> list[SpeakerLine]:
    return [line for line in lines if line.truth not in known]


def cluster_accuracy(lines: Sequence[SpeakerLine], known: set[str]) -> float | None:
    """Share of unknown-voice time in the right `Speaker N` cluster (AC-22).

    Each produced cluster takes the true name that holds most of its time;
    the score is the time that mapping gets right.
    """
    unknown = _unknown(lines, known)
    total = sum(line.seconds for line in unknown)
    if total <= 0:
        return None
    votes: dict[str, dict[str, float]] = defaultdict(dict)
    for line in unknown:
        weights = votes[line.cluster]
        weights[line.truth] = weights.get(line.truth, 0.0) + line.seconds
    mapping = {
        cluster: max(weights, key=lambda name: weights[name])
        for cluster, weights in votes.items()
    }
    right = sum(line.seconds for line in unknown if mapping[line.cluster] == line.truth)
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
