"""Models of what the recorder component writes.

``place`` writes the audio buffer and ``events/capture`` records as capture
does, and its own ``imported`` and ``skipped`` records in
``events/recorder`` (ADR-0026 "Writes").
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Record(BaseModel):
    model_config = ConfigDict(extra="allow")


class Recording(_Record):
    """The ``--meta`` document of one recording on the device."""

    file: str
    size: int = Field(ge=0)
    created: datetime
    modified: datetime
    start: datetime
    length_s: float = Field(ge=0)
    format: str
    paused: bool = False
    from_host: str

    @field_validator("created", "modified", "start")
    @classmethod
    def _utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class PlaceResult(BaseModel):
    result: Literal["placed", "done", "skipped"]
    reason: str | None = None


class Imported(Recording):
    ts: str
    kind: Literal["imported"] = "imported"
    end: datetime


class Skipped(Recording):
    ts: str
    kind: Literal["skipped"] = "skipped"
    reason: str
