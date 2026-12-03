"""Group saved results into report rows and render them (ADR-0019)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from odsod_daemon.components.bench import cases, score
from odsod_daemon.components.bench.contract import (
    BenchCase,
    BenchResult,
    Live,
    Measure,
    ReportRow,
    ResultLine,
    Unit,
)
from odsod_daemon.components.diarization.contract import Person
from odsod_daemon.lib import config, glossary, paths


@dataclass(frozen=True)
class Group:
    measure: Measure
    name: str
    kind: str
    channel: str | None
    language: str | None
    unit: Unit
    target: float | None
    criterion: str

    def accepts(self, case: BenchCase) -> bool:
        return (
            case.kind == self.kind
            and (self.channel is None or case.channel == self.channel)
            and (self.language is None or case.language == self.language)
        )


GROUPS = (
    Group(
        "wer",
        "ambient mic sv",
        "ambient",
        "mic",
        "sv",
        "%",
        15,
        "live-transcript AC-3, AC-4",
    ),
    Group(
        "wer",
        "ambient mic en",
        "ambient",
        "mic",
        "en",
        "%",
        15,
        "live-transcript AC-3, AC-4",
    ),
    Group(
        "wer",
        "ambient sys sv",
        "ambient",
        "sys",
        "sv",
        "%",
        10,
        "live-transcript AC-3, AC-4",
    ),
    Group(
        "wer",
        "ambient sys en",
        "ambient",
        "sys",
        "en",
        "%",
        10,
        "live-transcript AC-3, AC-4",
    ),
    Group("wer", "dictation en", "dictation", None, "en", "%", 5, "dictation AC-6"),
    Group(
        "glossary",
        "ambient",
        "ambient",
        None,
        None,
        "%",
        None,
        "live-transcript AC-5",
    ),
    Group(
        "glossary",
        "dictation",
        "dictation",
        None,
        None,
        "%",
        None,
        "live-transcript AC-5",
    ),
    Group(
        "latency",
        "dictation",
        "dictation",
        None,
        None,
        "ms",
        2000,
        "dictation AC-3",
    ),
    Group(
        "phantom",
        "ambient mic",
        "ambient",
        "mic",
        None,
        "%",
        3,
        "live-transcript AC-19",
    ),
    Group(
        "phantom",
        "ambient sys",
        "ambient",
        "sys",
        None,
        "%",
        3,
        "live-transcript AC-19",
    ),
    Group(
        "lost",
        "ambient mic",
        "ambient",
        "mic",
        None,
        "%",
        1,
        "live-transcript AC-19",
    ),
    Group(
        "lost",
        "ambient sys",
        "ambient",
        "sys",
        None,
        "%",
        1,
        "live-transcript AC-19",
    ),
    Group(
        "speaker_accuracy",
        "interaction",
        "interaction",
        None,
        None,
        "%",
        90,
        "interactions AC-4, AC-22",
    ),
    Group(
        "cluster_accuracy",
        "interaction",
        "interaction",
        None,
        None,
        "%",
        85,
        "interactions AC-22",
    ),
    Group(
        "voiceprint_far",
        "interaction",
        "interaction",
        None,
        None,
        "%",
        2,
        "interactions AC-23",
    ),
    Group(
        "diarize_rtf",
        "interaction",
        "interaction",
        None,
        None,
        "rtf",
        None,
        "interactions AC-24",
    ),
)


class Report(BaseModel):
    rows: list[ReportRow] = Field(default_factory=list)


LineState = Literal["masked", "unmasked"]

LINE_MEASURES = frozenset({"speaker_accuracy", "cluster_accuracy", "voiceprint_far"})


def line_state(line: ResultLine) -> LineState:
    """Which row a result line belongs in: the masked one or the plain one."""
    return "masked" if line.masked else "unmasked"


def line_states(group: Group, result: BenchResult) -> tuple[LineState | None, ...]:
    """The rows one result gives: masked and unmasked for the line measures.

    The setup's mask decides, so a failed run still counts on both rows of a
    fold. An older result without a mask falls back to its written lines.
    """
    if group.measure not in LINE_MEASURES:
        return (None,)
    mask = result.setup.settings.get("mask")
    if mask == "all":
        return ("masked",)
    if mask in {"fold-1", "fold-2"}:
        return ("unmasked", "masked")
    if mask == "none":
        return ("unmasked",)
    found = {line_state(line) for line in result.lines}
    return tuple(state for state in ("unmasked", "masked") if state in found) or (
        "unmasked",
    )


@dataclass
class Bucket:
    group: Group
    result: BenchResult
    state: Literal["accepted", "draft"] = "accepted"
    lines: LineState | None = None
    # The names the setup enrolled; None for a result that does not say.
    known: list[str] | None = None
    accepted: int = 0
    draft: int = 0
    failed: int = 0
    references: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    latencies: list[float] = field(default_factory=list)
    speaker: list[score.SpeakerLine] = field(default_factory=list)
    rtf: list[tuple[float, float]] = field(default_factory=list)

    @property
    def counted(self) -> int:
        return self.accepted if self.state == "accepted" else self.draft


def glossary_terms(roots: paths.Roots) -> list[str]:
    return glossary.terms(glossary.current(roots))


class InteractionsPeek(BaseModel):
    """The part of the `interactions` section that scoring needs."""

    model_config = {"extra": "ignore"}

    owner_name: str = "Owner"
    owner_aliases: list[str] = []


def _people(roots: paths.Roots) -> list[Person]:
    path = roots.config / "people.yaml"
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        return []
    return [Person.model_validate(item) for item in raw]


def owner_names(roots: paths.Roots) -> set[str]:
    """The names the owner's own lines may carry (ADR-0028)."""
    try:
        section = config.section("interactions", InteractionsPeek, roots=roots)
    except config.ConfigError:
        section = InteractionsPeek()
    return {section.owner_name, *section.owner_aliases}


def known_names(roots: paths.Roots) -> set[str]:
    """The people a voiceprint may name, and the owner (ADR-0028)."""
    return {person.name for person in _people(roots)} | owner_names(roots)


def _latency(result: BenchResult, case: BenchCase, roots: paths.Roots) -> int | None:
    """Request time, or the text-ready time of the live pass for dictation."""
    if result.setup.name != "live" or case.kind != "dictation":
        return result.latency_ms
    path = cases.case_dir(roots, case.id) / "live.json"
    if not path.exists():
        return result.latency_ms
    live = Live.model_validate_json(path.read_text())
    return live.ready_ms if live.ready_ms is not None else result.latency_ms


def outcome_has_lines(bucket: Bucket) -> bool:
    """Whether this group scores the transcript lines of a document."""
    return bucket.group.kind == "interaction"


def _count(
    bucket: Bucket,
    result: BenchResult,
    reference: str,
    case: BenchCase,
    roots: paths.Roots,
    *,
    counted: bool,
) -> None:
    if result.outcome == "failed":
        bucket.failed += 1
        return
    if not counted:
        if bucket.state == "accepted":
            bucket.draft += 1
        return
    if bucket.state == "accepted":
        bucket.accepted += 1
    else:
        bucket.draft += 1
    bucket.references.append(reference)
    bucket.outputs.append(result.output or "")
    latency = _latency(result, case, roots)
    if latency is not None:
        bucket.latencies.append(float(latency))
    if outcome_has_lines(bucket):
        truth = cases.reference_speakers(roots, case)
        meeting = cases.case_is_meeting(roots, case)
        for line in result.lines:
            if bucket.lines is not None and line_state(line) != bucket.lines:
                continue
            name = truth.get(line.id)
            if name is None:
                continue
            bucket.speaker.append(
                score.SpeakerLine(
                    truth=name,
                    produced=line.name,
                    cluster=line.cluster,
                    seconds=line.seconds,
                    case=case.id,
                    # A masked line has no browser name to fall back on, so
                    # only a known voice counts there (interactions AC-4).
                    meeting=meeting and not line.masked,
                )
            )
        if result.diarize_ms is not None and result.seconds:
            bucket.rtf.append((float(result.diarize_ms), result.seconds))


def rows(
    roots: paths.Roots,
    *,
    setup: str | None = None,
    drafts: bool = False,
    case_ids: set[str] | None = None,
) -> list[ReportRow]:
    """One row per measure, group, fingerprint and review state."""
    buckets: dict[tuple[str, str, str, str, LineState | None], Bucket] = {}
    terms = glossary_terms(roots)
    known = known_names(roots)
    for case in cases.load_cases(roots):
        if case_ids is not None and case.id not in case_ids:
            continue
        accepted = cases.is_accepted(roots, case)
        reference = cases.reference(roots, case)
        if reference is None:
            continue
        directory = cases.case_dir(roots, case.id) / "results"
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            result = BenchResult.model_validate_json(path.read_text())
            if setup is not None and result.setup.name != setup:
                continue
            for group in GROUPS:
                if not group.accepts(case):
                    continue
                for lines in line_states(group, result):
                    key = (
                        group.name,
                        group.measure,
                        result.setup.fingerprint,
                        "accepted",
                        lines,
                    )
                    bucket = buckets.setdefault(
                        key, Bucket(group, result, lines=lines, known=result.known)
                    )
                    _count(bucket, result, reference, case, roots, counted=accepted)
                    if accepted or not drafts:
                        continue
                    key = (
                        group.name,
                        group.measure,
                        result.setup.fingerprint,
                        "draft",
                        lines,
                    )
                    draft = buckets.setdefault(
                        key,
                        Bucket(
                            group,
                            result,
                            state="draft",
                            lines=lines,
                            known=result.known,
                        ),
                    )
                    _count(draft, result, reference, case, roots, counted=True)
    owner = owner_names(roots)
    return [_row(bucket, terms, known, owner) for bucket in buckets.values()]


def _row(
    bucket: Bucket, terms: list[str], known: set[str], owner: set[str]
) -> ReportRow:
    group, manifest = bucket.group, bucket.result.setup
    row = ReportRow(
        measure=group.measure,
        group=group.name,
        setup=manifest.name,
        fingerprint=manifest.fingerprint,
        accepted=bucket.accepted,
        draft=bucket.draft,
        failed=bucket.failed,
        score=None,
        unit=group.unit,
        target=group.target,
        criterion=group.criterion,
        state=bucket.state,
        lines=bucket.lines,
    )
    count = bucket.counted
    # A setup that says which people it enrolled is scored against those, so a
    # people_file's names count as known; an older result uses the host's file.
    names = known if bucket.known is None else set(bucket.known) | owner
    if group.measure == "wer" and count:
        value = score.word_error_rate(bucket.references, bucket.outputs)
        row.score = None if value is None else round(value * 100, 2)
    elif group.measure == "glossary" and count:
        hits, total = score.glossary_hits(bucket.references, bucket.outputs, terms)
        row.score = None if not total else round(100 * hits / total, 2)
    elif group.measure == "phantom" and count:
        value = score.phantom_rate(bucket.references, bucket.outputs)
        row.score = None if value is None else round(value * 100, 2)
    elif group.measure == "lost" and count:
        value = score.lost_rate(bucket.references, bucket.outputs)
        row.score = None if value is None else round(value * 100, 2)
    elif group.measure == "speaker_accuracy" and bucket.speaker:
        value = score.speaker_accuracy(bucket.speaker, names)
        row.score = None if value is None else round(value * 100, 2)
    elif group.measure == "cluster_accuracy" and bucket.speaker:
        value = score.cluster_accuracy(bucket.speaker, names)
        row.score = None if value is None else round(value * 100, 2)
    elif group.measure == "voiceprint_far" and bucket.speaker:
        value = score.voiceprint_far(bucket.speaker, names)
        row.score = None if value is None else round(value * 100, 2)
    elif group.measure == "diarize_rtf" and bucket.rtf:
        row.score = score.diarize_rtf(bucket.rtf)
    elif group.measure == "latency" and bucket.latencies:
        row.label = "text-ready, partial" if manifest.name == "live" else "request time"
        p50 = score.percentile(bucket.latencies, 0.5)
        p95 = score.percentile(bucket.latencies, 0.95)
        row.score = p50
        row.detail = {
            "p50": p50 if p50 is not None else 0.0,
            "p95": p95 if p95 is not None else 0.0,
        }
    return row


def sort_key(row: ReportRow) -> tuple[str, str, str, str, str, str]:
    return (
        row.measure,
        row.group,
        row.setup,
        row.fingerprint,
        row.state,
        row.lines or "",
    )


def render(rows: list[ReportRow]) -> str:
    lines: list[str] = []
    for row in rows:
        measured = "-" if row.score is None else f"{row.score:g}"
        target = "-" if row.target is None else f"{row.target:g}"
        line = (
            f"{row.measure} {row.group} {row.setup} {row.fingerprint} "
            f"{measured} {row.unit} target {target} "
            f"accepted {row.accepted} draft {row.draft} failed {row.failed} "
            f"{row.criterion}"
        )
        if row.detail:
            line += " p50 " + f"{row.detail.get('p50', 0.0):g}"
            line += " p95 " + f"{row.detail.get('p95', 0.0):g}"
        if row.label:
            line += f" {row.label}"
        if row.lines is not None:
            line += f" lines {row.lines}"
        if row.state == "draft":
            line += " draft"
        lines.append(line)
    return "\n".join(lines)


def report(
    roots: paths.Roots,
    *,
    setup: str | None = None,
    drafts: bool = False,
    case_ids: set[str] | None = None,
) -> Report:
    found = rows(roots, setup=setup, drafts=drafts, case_ids=case_ids)
    return Report(rows=sorted(found, key=sort_key))
