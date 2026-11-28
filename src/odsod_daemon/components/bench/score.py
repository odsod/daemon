"""Scoring: normalization, WER, glossary hits and latency percentiles."""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Iterable, Sequence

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
