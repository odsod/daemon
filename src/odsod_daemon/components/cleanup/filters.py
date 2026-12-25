"""Suppress phantom phrases and glossary echoes; drop fillers and loops;
join whisper's wrapped lines."""

import re


def tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def phantom(text: str, phrases: list[str]) -> bool:
    return any(tokens(text) == tokens(phrase) for phrase in phrases)


def glossary_echo(text: str, glossary: list[str]) -> bool:
    words = tokens(text)
    if not words:
        return False
    cursor = count = covered = 0
    for term in glossary:
        target = tokens(term)
        if not target:
            continue
        for start in range(cursor, len(words) - len(target) + 1):
            if words[start : start + len(target)] == target:
                count += 1
                covered += len(target)
                cursor = start + len(target)
                break
    return count >= 3 and covered / len(words) >= 0.7


def unwrap(text: str) -> str:
    """Join whisper's segments into one line.

    A segment that starts a new word starts with a space, so a line break with
    no space around it is inside a word ("fruk\\nost")."""
    return " ".join(text.replace("\n", "").split())


# English hesitation sounds only. Parakeet writes them; whisper's prompt hid them.
_FILLER = re.compile(r"\s*\b(?:u+h+|u+h*m+|e+r+m+)\b,?", re.IGNORECASE)


def fillers(text: str) -> str:
    """Drop "uh", "um" and "erm" from dictated English, keep the rest as is."""
    out = _FILLER.sub("", text)
    out = re.sub(r"\s+([,.?!;:])", r"\1", out)
    out = re.sub(r"\s{2,}", " ", out).strip().lstrip(",").strip()
    if not re.search(r"\w", out):
        return ""
    if text.lstrip()[:1].isupper():
        out = out[0].upper() + out[1:]
    return out


# Whisper loops over noise: one phrase again and again. Modelled on stable-ts
# `remove_repetition` (MIT); the single-word count and the cut-off last copy
# come from YazSes `is_repetition_loop` (Apache-2.0).
LOOP_MAX_WORDS = 8
LOOP_MIN_COPIES = 3
LOOP_MIN_WORD_COPIES = 4


def loops(text: str) -> str:
    """Keep one copy of a phrase that repeats back to back.

    A phrase of 2-8 words needs 3 copies and one word needs 4, so "no no" and
    "yeah, yeah, yeah" stay. A cut-off copy at the end of the loop goes too.
    The kept copy starts at a sentence start when one is in reach.
    """
    spans = [(m.start(), m.end()) for m in re.finditer(r"\w+", text)]
    words = [text[a:b].casefold() for a, b in spans]

    def copies(at: int, size: int) -> int:
        unit = words[at : at + size]
        count = 1
        while words[at + count * size : at + (count + 1) * size] == unit:
            count += 1
        return count if len(unit) == size else 0

    def sentence_start(at: int) -> bool:
        return at == 0 or bool(
            re.search(r"[.?!\n]", text[spans[at - 1][1] : spans[at][0]])
        )

    out, kept, i = [], 0, 0
    while i < len(words):
        best = None
        for size in range(1, LOOP_MAX_WORDS + 1):
            count = copies(i, size)
            need = LOOP_MIN_WORD_COPIES if size == 1 else LOOP_MIN_COPIES
            if count >= need and (best is None or (count - 1) * size > best[2]):
                best = (size, count, (count - 1) * size)
        if best is None:
            i += 1
            continue
        size, count, _ = best
        need = LOOP_MIN_WORD_COPIES if size == 1 else LOOP_MIN_COPIES
        if not sentence_start(i):
            shift = next(
                (
                    s
                    for s in range(1, size)
                    if sentence_start(i + s) and copies(i + s, size) >= need
                ),
                0,
            )
            if shift:
                i += shift
                count = copies(i, size)
        full = i + count * size
        tail = full
        while tail < len(words) and tail - full < size - 1:
            want = words[i + tail - full]
            last = tail == len(words) - 1
            if words[tail] != want and not (last and want.startswith(words[tail])):
                break
            tail += 1
        first_end = spans[i + size - 1][1]
        gap_end = spans[full][0] if full < len(spans) else len(text)
        out.append(text[kept:first_end])
        out.append(text[spans[full - 1][1] : gap_end])
        kept = spans[tail][0] if tail < len(spans) else len(text)
        i = tail
    if not out:
        return text
    out.append(text[kept:])
    return "".join(out).strip()
