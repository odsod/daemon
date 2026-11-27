"""Models of what the transcription component writes."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

Outcome = Literal["ok", "empty", "expired", "failed"]


class AsrRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    ts: str
    kind: Literal["asr"] = "asr"
    input: str
    outcome: Outcome
    text: str | None = None
    language: str | None = None
    setup: str | None = None
    ms: int | None = None
    channel: str | None = None
    start: str | None = None
    end: str | None = None
    attempts: int | None = None
    gate: float | str | None = None
    no_speech_prob: float | None = None
    avg_logprob: float | None = None
    dropped: str | None = None
    error: str | None = None
