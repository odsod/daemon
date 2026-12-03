"""Models of what the bench component writes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

CaseKind = Literal["ambient", "dictation", "interaction"]
Outcome = Literal["ok", "empty", "failed"]
Measure = Literal[
    "wer",
    "glossary",
    "latency",
    "phantom",
    "lost",
    "speaker_accuracy",
    "cluster_accuracy",
    "voiceprint_far",
    "diarize_rtf",
]
Unit = Literal["%", "ms", "rtf"]


class BenchCase(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    kind: CaseKind
    host: str
    channel: str | None = None
    start: str
    end: str
    language: str | None = None
    source_id: str
    created: str
    commit: str | None = None


class ModelRef(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    revision: str | None = None


class SetupManifest(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    kind: Literal["asr", "pipeline", "diarization"]
    model: ModelRef
    llm: ModelRef | None = None
    prompt_sha256: str | None = None
    glossary_sha256: str | None = None
    settings: dict[str, Any] = {}
    commit: str | None = None
    fingerprint: str


class ResultLine(BaseModel):
    """One transcript line of a written document (interaction results)."""

    model_config = ConfigDict(extra="allow")

    id: str
    seconds: float
    name: str
    cluster: str | None = None
    # The setup's mask hid this line's browser `speaking` coverage.
    masked: bool = False


class BenchResult(BaseModel):
    model_config = ConfigDict(extra="allow")

    setup: SetupManifest
    outcome: Outcome
    output: str | None = None
    latency_ms: int | None = None
    error: str | None = None
    ts: str
    # Interaction results: the produced lines, diarization time and the
    # case's speech seconds, so the report can score speaker measures.
    lines: list[ResultLine] = []
    diarize_ms: int | None = None
    seconds: float | None = None
    # The people the setup enrolled, so the report scores with them later
    # (ADR-0019 AC-4); None for a result that does not say.
    known: list[str] | None = None


class Review(BaseModel):
    model_config = ConfigDict(extra="allow")

    state: Literal["draft", "accepted"]
    drafted_by: str | None = None
    accepted_by: str | None = None
    accepted_at: str | None = None
    reference_sha256: str | None = None


class LiveAsr(BaseModel):
    model_config = ConfigDict(extra="allow")

    backend: str
    setup: str | None = None
    text: str | None = None
    ms: int | None = None


class Live(BaseModel):
    """What the live pass gave for one case."""

    model_config = ConfigDict(extra="allow")

    asr: list[LiveAsr] = []
    text: str | None = None
    raw: bool = False
    setup: str | None = None
    ms: int | None = None
    ready_ms: int | None = None


class ReportRow(BaseModel):
    """One measure for one group and one setup."""

    model_config = ConfigDict(extra="allow")

    measure: Measure
    group: str
    setup: str
    fingerprint: str
    accepted: int
    draft: int
    failed: int
    score: float | None
    unit: Unit
    target: float | None
    criterion: str
    state: Literal["accepted", "draft"] = "accepted"
    label: str = ""
    # A speaker row scores the masked lines or the unmasked ones.
    lines: Literal["masked", "unmasked"] | None = None
    detail: dict[str, float] = {}
