"""Candidate selection and case writing (ADR-0019, ``bench cases``)."""

from __future__ import annotations

import hashlib
import io
import json
import random
import re
import shutil
import wave
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict

from odsod_daemon.components.bench import setups
from odsod_daemon.components.bench.contract import (
    BenchCase,
    BenchResult,
    CaseKind,
    Live,
    LiveAsr,
    Review,
)
from odsod_daemon.components.interactions.contract import browser_seconds
from odsod_daemon.lib import audio, clock, config, documents, paths, streams

POSTROLL_S = 0.150
"""Dictation adds this after the release (ADR-0013)."""
DRAFT_BY = "bench"
LINE = re.compile(
    r"^\[(?P<at>\d{2}:\d{2}:\d{2})\] (?:📝 )?\*\*(?P<name>.+?):\*\* (?P<text>.*)$"
)
COMMENT = re.compile(
    r" <!-- id:(?P<id>\S+)(?: spk:(?P<cluster>\S+))?(?: heard: .*?)? -->$"
)


@dataclass(frozen=True)
class DocumentLine:
    """One transcript line of an interaction document (ADR-0016)."""

    id: str
    at: str
    name: str
    text: str
    cluster: str | None = None


def parse_document(text: str) -> list[DocumentLine]:
    """The speech lines of a document, with their ID and cluster."""
    found: list[DocumentLine] = []
    for raw in text.splitlines():
        match = LINE.match(raw)
        if match is None:
            continue
        body = match["text"]
        comment = COMMENT.search(body)
        line_id = None
        cluster = None
        if comment is not None:
            line_id = comment["id"]
            cluster = comment["cluster"]
            body = body[: comment.start()]
        if line_id is None:
            continue  # a note carries no utterance ID
        found.append(
            DocumentLine(
                id=line_id,
                at=match["at"],
                name=match["name"],
                text=body,
                cluster=cluster,
            )
        )
    return found


INTERACTION_REFERENCE = (
    "# Reference: decisions and next steps\n\n## Decided\n\n## Next\n"
)


class Source(BaseModel):
    """One line of the ``bench cases --from`` file (ADR-0019)."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    host: str | None = None
    reference: str | None = None
    # An interaction source takes its whole length: `max_interaction_min`
    # caps only the random draw.
    kind: Literal["text", "interaction"] = "text"


SkipReason = Literal["already-a-case", "audio-gone", "live-failed"]


@dataclass(frozen=True)
class Skip:
    source_id: str
    reason: SkipReason


@dataclass(frozen=True)
class Candidate:
    kind: CaseKind
    source_id: str
    start: datetime
    end: datetime
    channel: str | None
    language: str | None
    text: str | None
    raw: bool
    live: Live
    ts: str
    # An interaction case: the channels, the host root and the host name of
    # the root it came from (ADR-0028, ADR-0024).
    channels: tuple[str, ...] = ("mic", "sys")
    host: str | None = None
    source: paths.Roots | None = None
    meeting: dict | None = None


def case_root(roots: paths.Roots) -> Path:
    return roots.state / "bench"


def case_dir(roots: paths.Roots, case_id: str) -> Path:
    return case_root(roots) / case_id


def available(roots: paths.Roots, channel: str, start: datetime, end: datetime) -> bool:
    """Every hour file of the range is on disk."""
    cursor = start
    while cursor < end:
        if not audio.hour_file(roots.state, channel, cursor).exists():
            return False
        cursor = min(end, audio.hour_end(cursor))
    return True


def _live(roots: paths.Roots, text: dict, asr: list[dict]) -> Live:
    channel = text.get("channel")
    ready_ms = None
    if channel == "dic" and text.get("ts"):
        release = clock.parse_iso(text["end"]) - timedelta(seconds=POSTROLL_S)
        ready_ms = round((clock.parse_iso(text["ts"]) - release).total_seconds() * 1000)
    return Live(
        asr=[
            LiveAsr(
                backend=record.get("backend", ""),
                setup=record.get("setup"),
                text=record.get("text"),
                ms=record.get("ms"),
            )
            for record in asr
        ],
        text=text.get("text"),
        raw=bool(text.get("raw")),
        setup=text.get("setup"),
        ms=text.get("ms"),
        ready_ms=ready_ms,
    )


def _asr_records(roots: paths.Roots, source_id: str, start: datetime) -> list[dict]:
    found: list[dict] = []
    root = roots.state / "asr"
    if not root.is_dir():
        return found
    for directory in sorted(root.iterdir()):
        if not directory.is_dir():
            continue
        for record in streams.read_days(
            directory, start.date(), clock.utc_now().date()
        ):
            if record.get("input") == source_id:
                found.append({**record, "backend": directory.name})
    return found


def _text_candidate(roots: paths.Roots, record: dict) -> Candidate:
    begin, end = clock.parse_iso(record["start"]), clock.parse_iso(record["end"])
    return Candidate(
        kind="dictation" if record["channel"] == "dic" else "ambient",
        source_id=record["input"],
        start=begin,
        end=end,
        channel=record["channel"],
        language=record.get("language"),
        text=record.get("text"),
        raw=bool(record.get("raw")),
        live=_live(roots, record, _asr_records(roots, record["input"], begin)),
        ts=record["ts"],
    )


def _audio_channel(candidate: Candidate) -> str:
    return "mic" if candidate.channel == "dic" else str(candidate.channel)


def _text_candidates(
    roots: paths.Roots, targets: setups.CaseTargets
) -> list[Candidate]:
    now = clock.utc_now()
    start = now - timedelta(days=14)
    records = streams.read_days(roots.state / "text", start.date(), now.date())
    picked: list[Candidate] = []
    for record in records:
        if record.get("outcome") != "ok" or record.get("channel") not in {
            "mic",
            "sys",
            "dic",
        }:
            continue
        candidate = _text_candidate(roots, record)
        if candidate.kind == "ambient":
            seconds = (candidate.end - candidate.start).total_seconds()
            if not targets.min_s <= seconds <= targets.max_s:
                continue
            if candidate.language not in {"sv", "en"}:
                continue
        if not available(
            roots,
            _audio_channel(candidate),
            candidate.start,
            candidate.end,
        ):
            continue
        picked.append(candidate)
    return picked


def _text_record(roots: paths.Roots, source_id: str) -> dict | None:
    """The last text record of this input id, across the retained days."""
    found: dict | None = None
    directory = roots.state / "text"
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.jsonl")):
        for record in streams.read_day(path):
            if record.get("input") == source_id:
                found = record
    return found


def host_roots(roots: paths.Roots) -> list[tuple[str, paths.Roots]]:
    """This root with its host name, then every satellite host root."""
    found = [(config.host_name(roots), roots)]
    for name in paths.satellites(state=roots.state):
        state = roots.state / paths.HOSTS / name
        found.append(
            (name, paths.Roots(state=state, run=state / "run", config=roots.config))
        )
    return found


def _interaction_candidates(
    roots: paths.Roots, targets: setups.CaseTargets
) -> list[Candidate]:
    now = clock.utc_now()
    start = now - timedelta(days=14)
    picked: list[Candidate] = []
    for host, source in host_roots(roots):
        records = streams.read_days(
            source.state / "interactions", start.date(), now.date()
        )
        for record in records:
            if record.get("outcome") != "ok":
                continue
            candidate = _interaction_candidate(host, source, record)
            seconds = (candidate.end - candidate.start).total_seconds()
            if seconds > targets.max_interaction_min * 60:
                continue
            if not _interaction_available(candidate):
                continue
            picked.append(candidate)
    return picked


def _interaction_candidate(host: str, source: paths.Roots, record: dict) -> Candidate:
    meeting = record.get("meeting")
    return Candidate(
        kind="interaction",
        source_id=record["id"],
        start=clock.parse_iso(record["start"]),
        end=clock.parse_iso(record["end"]),
        channel=None,
        language=None,
        text=record.get("document"),
        raw=False,
        live=Live(),
        ts=record["ts"],
        channels=audio.channels(source.state),
        host=host,
        source=source,
        meeting=meeting if isinstance(meeting, dict) else None,
    )


def _interaction_available(candidate: Candidate) -> bool:
    assert candidate.source is not None
    return all(
        available(candidate.source, name, candidate.start, candidate.end)
        for name in candidate.channels
    )


def _interaction_record(roots: paths.Roots, source_id: str) -> dict | None:
    """The last `interactions/` record of this interaction ID."""
    found: dict | None = None
    directory = roots.state / "interactions"
    if not directory.is_dir():
        return None
    for path in sorted(directory.glob("*.jsonl")):
        for record in streams.read_day(path):
            if record.get("id") == source_id:
                found = record
    return found


def candidates(roots: paths.Roots, targets: setups.CaseTargets) -> list[Candidate]:
    return _text_candidates(roots, targets) + _interaction_candidates(roots, targets)


def _stratum(case: BenchCase) -> tuple[str, ...]:
    if case.kind == "ambient":
        return ("ambient", str(case.channel), str(case.language))
    return (case.kind,)


def _target(stratum: tuple[str, ...], targets: setups.CaseTargets) -> int:
    if stratum[0] == "ambient":
        return targets.ambient_per_language
    if stratum[0] == "dictation":
        return targets.dictation
    return targets.interactions


def pick(
    roots: paths.Roots,
    candidates: list[Candidate],
    targets: setups.CaseTargets,
    *,
    seed: int,
) -> list[Candidate]:
    """Draw up to each stratum target, at most ``max_per_hour`` per UTC hour."""
    existing = load_cases(roots)
    # Two hosts can hold an interaction with the same start time.
    known = {(case.host, case.source_id) for case in existing}
    counts: Counter[tuple[str, ...]] = Counter(_stratum(case) for case in existing)
    hours: dict[tuple[str, ...], Counter[str]] = defaultdict(Counter)
    for case in existing:
        hours[_stratum(case)][clock.parse_iso(case.start).strftime("%Y%m%dT%H")] += 1

    grouped: dict[tuple[str, ...], list[Candidate]] = defaultdict(list)
    for candidate in candidates:
        if (candidate.host or "", candidate.source_id) in known:
            continue
        grouped[
            ("ambient", str(candidate.channel), str(candidate.language))
            if candidate.kind == "ambient"
            else (candidate.kind,)
        ].append(candidate)

    rng = random.Random(seed)
    picks: list[Candidate] = []
    for stratum in sorted(grouped):
        need = _target(stratum, targets) - counts[stratum]
        if need <= 0:
            continue
        pool = sorted(grouped[stratum], key=lambda item: (item.start, item.source_id))
        rng.shuffle(pool)
        for candidate in pool:
            if need <= 0:
                break
            hour = candidate.start.strftime("%Y%m%dT%H")
            if hours[stratum][hour] >= targets.max_per_hour:
                continue
            hours[stratum][hour] += 1
            counts[stratum] += 1
            need -= 1
            picks.append(candidate)
    return picks


def _wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(audio.SAMPLE_RATE)
        handle.writeframes(pcm)
    return buffer.getvalue()


def _write_live_result(
    roots: paths.Roots, directory: Path, candidate: Candidate, created: str
) -> None:
    if candidate.kind == "interaction" or candidate.live.setup is None:
        return
    asr_setup = next((entry.setup for entry in candidate.live.asr if entry.setup), None)
    fingerprint = setups.live_fingerprint(asr_setup, candidate.live.setup)
    manifest = setups.live_manifest(
        roots, asr_setup, candidate.live.setup, cleaned=True
    )
    result = BenchResult(
        setup=manifest,
        outcome="ok" if candidate.live.text else "empty",
        output=candidate.live.text,
        latency_ms=(
            None
            if candidate.live.ms is None
            else candidate.live.ms + sum(entry.ms or 0 for entry in candidate.live.asr)
        ),
        ts=created,
    )
    documents.write_json(
        directory / "results" / f"{fingerprint}.json",
        result.model_dump(mode="json", exclude_none=True),
    )


def _reference_name(kind: CaseKind) -> str:
    return "reference.md" if kind == "interaction" else "reference.txt"


def write_case(
    roots: paths.Roots,
    candidate: Candidate,
    *,
    reference: str | None = None,
    source: paths.Roots | None = None,
    host: str | None = None,
) -> Path:
    """Write one self-contained case directory under ``roots``.

    A given ``reference`` replaces the draft. Empty means no speech.
    ``source`` holds the audio and the live data, when another host root,
    and ``host`` names that host.
    """
    if source is None:
        source = roots
    if host is None:
        host = config.host_name(roots)
    case_id = (
        f"int-{candidate.source_id}"
        if candidate.kind == "interaction"
        else candidate.source_id
    )
    created = clock.iso()
    directory = case_dir(roots, case_id)
    directory.mkdir(parents=True, exist_ok=True)

    if candidate.kind == "interaction":
        channels = audio.channels(source.state)
        for channel in channels:
            pcm = audio.cut(source.state, channel, candidate.start, candidate.end)
            (directory / f"{channel}.wav").write_bytes(_wav(pcm))
    else:
        channel = "mic" if candidate.channel == "dic" else str(candidate.channel)
        pcm = audio.cut(source.state, channel, candidate.start, candidate.end)
        (directory / "audio.wav").write_bytes(_wav(pcm))

    documents.write_json(
        directory / "live.json", candidate.live.model_dump(mode="json")
    )
    case = BenchCase(
        id=case_id,
        kind=candidate.kind,
        host=str(host),
        channel=candidate.channel,
        start=clock.iso(candidate.start),
        end=clock.iso(candidate.end),
        language=candidate.language,
        source_id=candidate.source_id,
        created=created,
        commit=setups.commit(roots),
    )
    documents.write_json(directory / "case.json", case.model_dump(mode="json"))
    if candidate.kind == "interaction":
        write_interaction_case(roots, directory, source, candidate)
    if reference is None:
        if candidate.kind == "interaction":
            reference = INTERACTION_REFERENCE
            document = source.state / "documents/interactions" / str(candidate.text)
            if document.exists():
                documents.write(
                    directory / "document.md", document.read_text(encoding="utf-8")
                )
        else:
            reference = candidate.text or ""
    documents.write(directory / _reference_name(candidate.kind), reference)
    review = Review(state="draft", drafted_by=DRAFT_BY)
    documents.write_json(directory / "review.json", review.model_dump(mode="json"))
    _write_live_result(source, directory, candidate, created)
    return directory


def interaction_lines(
    source: paths.Roots, candidate: Candidate
) -> list[dict[str, Any]]:
    """The document's speech lines, with the start and end of their text."""
    document = source.state / "documents/interactions" / str(candidate.text)
    if not document.exists():
        return []
    times: dict[str, tuple[str, str]] = {}
    for record in streams.read_days(
        source.state / "text", candidate.start.date(), candidate.end.date()
    ):
        if record.get("start") and record.get("end"):
            times[str(record.get("input"))] = (record["start"], record["end"])
    channels: dict[str, str] = {}
    for record in streams.read_days(
        source.state / "text", candidate.start.date(), candidate.end.date()
    ):
        if record.get("channel"):
            channels[str(record.get("input"))] = record["channel"]
    lines: list[dict[str, Any]] = []
    for line in parse_document(document.read_text(encoding="utf-8")):
        start, end = times.get(line.id, (None, None))
        if start is None or end is None:
            continue
        lines.append(
            {
                "id": line.id,
                "start": start,
                "end": end,
                "channel": channels.get(line.id, candidate.channel),
                "name": line.name,
                "text": line.text,
                "cluster": line.cluster,
            }
        )
    return lines


STATE_KINDS = {"meeting-start", "speaking", "participants"}


class InteractionsPeek(BaseModel):
    """The part of the `interactions` section that the coverage rule reads."""

    model_config = ConfigDict(extra="ignore")

    owner_name: str = "Owner"
    owner_aliases: list[str] = []
    speaker_pad_s: float = 0.5


def interaction_signals(source: paths.Roots, candidate: Candidate) -> list[dict]:
    """The browser's signals in the interaction's range (ADR-0014).

    Each kind holds its state, so the last record of each kind before the
    start comes along, unless its meeting ended before the start. The first
    record after the end is what closes the range, and the first meeting-end
    after it closes the meeting, so the sandbox can end the interaction.
    """
    found: list[tuple[datetime, dict]] = []
    held: dict[tuple[str, str, str], tuple[datetime, dict]] = {}
    after: dict[tuple[str, str], tuple[datetime, dict]] = {}
    ended: dict[tuple[str, str], tuple[datetime, dict]] = {}
    before: dict[tuple[str, str], list[tuple[datetime, dict]]] = defaultdict(list)
    for record in streams.read_days(
        source.state / "events/signals", candidate.start.date(), candidate.end.date()
    ):
        try:
            moment = clock.parse_iso(record.get("at", record["ts"]))
        except KeyError, ValueError:
            continue
        key = (str(record.get("platform")), str(record.get("code")))
        if candidate.start <= moment <= candidate.end:
            found.append((moment, record))
        elif moment < candidate.start:
            before[key].append((moment, record))
        else:
            if key not in after or moment < after[key][0]:
                after[key] = (moment, record)
            if record.get("kind") == "meeting-end" and (
                key not in ended or moment < ended[key][0]
            ):
                ended[key] = (moment, record)
    for key, records in before.items():
        records.sort(key=lambda item: item[0])
        closed = max(
            (
                moment
                for moment, record in records
                if record.get("kind") == "meeting-end"
            ),
            default=None,
        )
        for moment, record in records:
            kind = str(record.get("kind"))
            if kind not in STATE_KINDS:
                continue
            if closed is not None and moment < closed:
                continue
            slot = (*key, kind)
            if slot not in held or moment >= held[slot][0]:
                held[slot] = (moment, record)
    found += list(held.values())
    found += list(after.values())
    found += [item for item in ended.values() if item not in after.values()]
    return [record for _moment, record in sorted(found, key=lambda item: item[0])]


CDP_MIN_COVER = 0.3
"""The share of a line the browser must name for a confident draft."""
CDP_MIN_PURITY = 0.9
"""The share of the named time one person must hold."""


def cdp_coverage(
    lines: list[dict[str, Any]],
    signals: list[dict],
    meeting: dict,
    owner: InteractionsPeek,
) -> list[dict[str, Any]]:
    """How much of each `sys` line the browser names, without padding."""
    exact = owner.model_copy(update={"speaker_pad_s": 0})
    found: list[dict[str, Any]] = []
    for line in lines:
        if line.get("channel") != "sys":
            continue
        seconds = (
            clock.parse_iso(line["end"]) - clock.parse_iso(line["start"])
        ).total_seconds()
        totals = browser_seconds(line, meeting, signals, exact)
        named = sum(totals.values())
        top = max(totals, key=lambda name: totals[name], default=None)
        top_s = totals.get(top, 0.0) if top is not None else 0.0
        found.append(
            {
                "id": line["id"],
                "seconds": round(seconds, 3),
                "named_s": round(named, 3),
                "name": top,
                "name_s": round(top_s, 3),
                "confident": bool(
                    top is not None
                    and seconds > 0
                    and top_s / seconds >= CDP_MIN_COVER
                    and top_s / named >= CDP_MIN_PURITY
                ),
            }
        )
    return found


def write_interaction_case(
    roots: paths.Roots, directory: Path, source: paths.Roots, candidate: Candidate
) -> None:
    """`lines.json`, `signals.json` and the draft `reference_speakers.yaml`.

    A meeting's draft holds only the `sys` lines the browser names with
    confidence, and never the owner, so diarization is scored against the
    browser and not against itself (ADR-0028). Other drafts copy the
    document; the reviewer fixes what is wrong.
    """
    lines = interaction_lines(source, candidate)
    signals = interaction_signals(source, candidate)
    documents.write_json(directory / "lines.json", {"lines": lines})
    documents.write_json(directory / "signals.json", {"signals": signals})
    if candidate.meeting is not None:
        owner = InteractionsPeek.model_validate(
            setups.host_section(roots, "interactions")
        )
        coverage = cdp_coverage(lines, signals, candidate.meeting, owner)
        documents.write_json(directory / "coverage.json", {"lines": coverage})
        truth = {item["id"]: item["name"] for item in coverage if item["confident"]}
    else:
        truth = {line["id"]: line["name"] for line in lines}
    documents.write(
        directory / "reference_speakers.yaml",
        yaml.safe_dump(truth, allow_unicode=True, sort_keys=False),
    )


def case_is_meeting(roots: paths.Roots, case: BenchCase) -> bool:
    """Whether the case's signals hold a meeting (ADR-0016 AC-4)."""
    path = case_dir(roots, case.id) / "signals.json"
    if not path.exists():
        return False
    value = json.loads(path.read_text(encoding="utf-8"))
    signals = value.get("signals") if isinstance(value, dict) else value
    return any(
        isinstance(signal, dict) and signal.get("kind") == "meeting-start"
        for signal in signals or []
    )


def reference_speakers(roots: paths.Roots, case: BenchCase) -> dict[str, str]:
    """The line id to true name map of an interaction case."""
    path = case_dir(roots, case.id) / "reference_speakers.yaml"
    if not path.exists():
        return {}
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        return {}
    return {str(key): str(name) for key, name in value.items()}


def from_sources(
    roots: paths.Roots, sources: Iterable[Source]
) -> tuple[list[str], list[Skip]]:
    """Write one case per chosen source (ADR-0019 ``bench cases --from``)."""
    here = config.host_name(roots)
    known = {(case.host, case.source_id) for case in load_cases(roots)}
    written: list[str] = []
    skipped: list[Skip] = []
    for item in sources:
        host = item.host or here
        if (host, item.source_id) in known:
            skipped.append(Skip(item.source_id, "already-a-case"))
            continue
        if item.host is None or item.host == here:
            host_roots = roots
        else:
            state = roots.state / paths.HOSTS / paths.check_host(item.host)
            host_roots = paths.Roots(
                state=state, run=state / "run", config=roots.config
            )
        if item.kind == "interaction":
            found = _interaction_record(host_roots, item.source_id)
            if found is None:
                raise KeyError(f"unknown source id: {item.source_id}")
            if found.get("outcome") != "ok":
                skipped.append(Skip(item.source_id, "live-failed"))
                continue
            interaction = _interaction_candidate(host, host_roots, found)
            if not _interaction_available(interaction):
                skipped.append(Skip(item.source_id, "audio-gone"))
                continue
            known.add((host, item.source_id))
            directory = write_case(
                roots,
                interaction,
                reference=item.reference,
                source=host_roots,
                host=host,
            )
            written.append(directory.name)
            continue
        record = _text_record(host_roots, item.source_id)
        if record is None or record.get("channel") not in {"mic", "sys", "dic"}:
            raise KeyError(f"unknown source id: {item.source_id}")
        if record.get("outcome") in {"failed", "expired"}:
            skipped.append(Skip(item.source_id, "live-failed"))
            continue
        candidate = _text_candidate(host_roots, record)
        if not available(
            host_roots,
            _audio_channel(candidate),
            candidate.start,
            candidate.end,
        ):
            skipped.append(Skip(item.source_id, "audio-gone"))
            continue
        known.add((host, item.source_id))
        # The case lives in this host's bench root; the audio in the source.
        directory = write_case(
            roots,
            candidate,
            reference=item.reference,
            source=host_roots,
            host=host,
        )
        written.append(directory.name)
    return written, skipped


def top_up(
    roots: paths.Roots,
    targets: setups.CaseTargets,
    *,
    seed: int,
    ambient: int | None = None,
    dictation: int | None = None,
    interactions: int | None = None,
) -> list[str]:
    """Top the case set up to the targets. Return the new case IDs."""
    adjusted = targets.model_copy(
        update={
            key: value
            for key, value in (
                ("ambient_per_language", ambient),
                ("dictation", dictation),
                ("interactions", interactions),
            )
            if value is not None
        }
    )
    picks = pick(roots, candidates(roots, adjusted), adjusted, seed=seed)
    return [
        write_case(roots, candidate, source=candidate.source, host=candidate.host).name
        for candidate in picks
    ]


def load_cases(roots: paths.Roots) -> list[BenchCase]:
    directory = case_root(roots)
    if not directory.is_dir():
        return []
    found: list[BenchCase] = []
    for path in sorted(directory.iterdir()):
        case_file = path / "case.json"
        if not path.is_dir() or not case_file.exists():
            continue
        try:
            found.append(BenchCase.model_validate_json(case_file.read_text()))
        except ValueError:
            continue
    return found


def review(roots: paths.Roots, case: BenchCase) -> Review:
    path = case_dir(roots, case.id) / "review.json"
    if not path.exists():
        return Review(state="draft")
    return Review.model_validate_json(path.read_text())


def reference_path(roots: paths.Roots, case: BenchCase) -> Path:
    return case_dir(roots, case.id) / _reference_name(case.kind)


SPEAKERS = "reference_speakers.yaml"


def reference_sha256(roots: paths.Roots, case: BenchCase) -> str | None:
    """The hash of the reference an acceptance covers.

    An interaction case has two references: the decisions and the true
    speaker of each line, so both must stay as they were (benchmarking AC-10).
    """
    path = reference_path(roots, case)
    if case.kind != "interaction":
        return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    digest = hashlib.sha256()
    for name in (path.name, SPEAKERS):
        found = case_dir(roots, case.id) / name
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(found.read_bytes() if found.exists() else b"")
        digest.update(b"\0")
    return digest.hexdigest()


def reference(roots: paths.Roots, case: BenchCase) -> str | None:
    path = reference_path(roots, case)
    return path.read_text(encoding="utf-8") if path.exists() else None


def is_accepted(roots: paths.Roots, case: BenchCase) -> bool:
    stored = review(roots, case)
    return (
        stored.state == "accepted"
        and stored.reference_sha256 is not None
        and stored.reference_sha256 == reference_sha256(roots, case)
    )


def delete(roots: paths.Roots, case_ids: list[str]) -> list[str]:
    known = {case.id for case in load_cases(roots)}
    missing = [case_id for case_id in case_ids if case_id not in known]
    if missing:
        raise KeyError(f"unknown case: {', '.join(missing)}")
    for case_id in case_ids:
        shutil.rmtree(case_dir(roots, case_id))
    return case_ids


def accept(
    roots: paths.Roots,
    case_ids: list[str],
    *,
    by: str,
    draft_by: str | None = None,
) -> list[Review]:
    known = {case.id: case for case in load_cases(roots)}
    missing = [case_id for case_id in case_ids if case_id not in known]
    if missing:
        raise KeyError(f"unknown case: {', '.join(missing)}")
    written: list[Review] = []
    for case_id in case_ids:
        case = known[case_id]
        stored = review(roots, case)
        if draft_by is not None:
            stored = stored.model_copy(update={"drafted_by": draft_by})
        else:
            stored = stored.model_copy(
                update={
                    "state": "accepted",
                    "accepted_by": by,
                    "accepted_at": clock.iso(),
                    "reference_sha256": reference_sha256(roots, case),
                }
            )
        documents.write_json(
            case_dir(roots, case_id) / "review.json",
            stored.model_dump(mode="json"),
        )
        written.append(stored)
    return written
