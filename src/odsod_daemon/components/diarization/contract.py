"""Models of what the diarization component writes.

``diarization/`` holds one record per interaction and channel: the segments
with their cluster, and one entry per cluster with its label, its match and
its centroid. ``voices/`` holds one sample record per harvested voice clip.
``config/people.yaml`` is the owner's file; its models live here too, because
this component reads it and ``odsodctl config check`` validates it
(ADR-0028, ADR-0010).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

Outcome = Literal["ok", "empty", "expired", "failed"]
Channel = Literal["mic", "sys"]
# Where a voice sample came from (ADR-0028): a dictation clip of the owner,
# or a `sys` line where the browser named one other person.
SampleSource = Literal["owner", "signal"]
# Where a cluster's name came from (ADR-0028): a ``people.yaml`` centroid
# reference (the vault feedback loop), or a print built from owner or signal
# samples.
MatchSource = Literal["vault", "owner", "signal"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="allow")


class Segment(_Record):
    """One stretch of one cluster, in seconds from the interaction start."""

    start_s: float
    end_s: float
    cluster: str


class ClusterInfo(_Record):
    """One cluster of the interaction, keyed ``c0``, ``c1``, ... in the record."""

    # What the document shows: the person's name, or "Speaker N".
    label: str
    name: str | None = None
    score: float | None = None
    source: MatchSource | None = None
    duration_s: float
    # The L2-normalized centroid as float32 (ADR-0028), about 1.4 KB.
    embedding_b64: str | None = None


class DiarizationRecord(_Record):
    ts: str
    kind: Literal["diarization"] = "diarization"
    input: str
    outcome: Outcome
    channel: Channel
    start: str
    end: str
    segments: list[Segment] = []
    clusters: dict[str, ClusterInfo] = {}
    # Fingerprint of the models and settings that produced this record.
    setup: str | None = None
    # Fingerprint of the embedding model alone. ``voices/`` samples and
    # ``people.yaml`` references compare this, so retuning the clustering
    # knobs keeps a centroid usable (ADR-0028).
    embedding_setup: str | None = None
    ms: int | None = None
    error: str | None = None


class VoiceSample(_Record):
    """One harvested voice clip in ``voices/`` (ADR-0028)."""

    ts: str
    kind: Literal["sample"] = "sample"
    name: str
    source: SampleSource
    host: str
    start: str
    end: str
    duration_s: float
    # Fingerprint of the embedding model; a sample of another setup is skipped.
    setup: str
    embedding_b64: str
    # The clip it came from: the dictation or line input id. Harvest skips an
    # input it already has a sample of.
    input: str | None = None


class VoiceRef(_Record):
    """A cluster in ``diarization/`` that the owner has called a person."""

    host: str
    interaction: str
    cluster: str


class Person(_Record):
    """One entry of ``config/people.yaml``. Names and refs, never embeddings."""

    name: str
    entity: str | None = None
    aliases: list[str] = []
    voices: list[VoiceRef] = []
