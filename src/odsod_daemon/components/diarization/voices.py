"""The ``voices/`` store: harvested samples, prints and forgetting a name.

Harvest cuts pending dictation and single-speaker ``sys`` clips from every host
root into the base's ``voices/`` stream. Matching builds one print per person
from two trusted sources (ADR-0028): the centroids their ``people.yaml``
references point at, and the samples in ``voices/``. This module also reads
``diarization/`` for those references, and it is the only reader of both
streams that writes ``voices/``.
"""

from __future__ import annotations

import base64
import json
import logging
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from pydantic import ValidationError

from odsod_daemon.components.diarization import engine, harvest, match, models
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.contract import (
    MatchSource,
    Person,
    VoiceRef,
    VoiceSample,
)
from odsod_daemon.lib import audio, clock, documents, paths, streams
from odsod_daemon.lib import config as lib_config

log = logging.getLogger(__name__)

RECORDS = "diarization"
VOICES = "voices"


@dataclass(frozen=True)
class Print:
    """One person's voiceprint: the mean of their trusted samples."""

    name: str
    vector: np.ndarray
    # The best evidence behind the print, for the record's ``source``.
    source: MatchSource


def samples(pcm: bytes) -> np.ndarray:
    """Raw s16le PCM as float32 in -1..1, the shape sherpa-onnx takes."""
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def encode(vector: np.ndarray) -> str:
    """A centroid as base64 float32, about 1.4 KB (ADR-0028)."""
    return base64.b64encode(np.asarray(vector, dtype=np.float32).tobytes()).decode()


def decode(text: str) -> np.ndarray:
    return np.frombuffer(base64.b64decode(text), dtype=np.float32)


def all_roots() -> list[tuple[str, paths.Roots]]:
    """This root, then every satellite host root on the base (ADR-0024)."""
    local = paths.local_roots()
    found = [(lib_config.host_name(), local)]
    for name in paths.satellites(state=local.state):
        state = local.state / paths.HOSTS / name
        found.append(
            (name, paths.Roots(state=state, run=state / "run", config=local.config))
        )
    return found


def read_records(directory: Path, since: date | None = None) -> list[dict[str, Any]]:
    """Every record of a stream, or of the day files from ``since`` on."""
    return [
        record
        for path in sorted(directory.glob("*.jsonl"))
        if since is None or path.stem >= since.isoformat()
        for record in streams.read_day(path)
    ]


def voice_samples(directory: Path | None = None) -> list[VoiceSample]:
    """Every stored sample of this base, oldest file first."""
    where = directory or paths.local_roots().state / VOICES
    found = []
    for record in read_records(where):
        try:
            found.append(VoiceSample.model_validate(record))
        except ValidationError as error:
            log.warning("diarization: bad voices record: %s", error)
    return found


def forget(name: str) -> int:
    """Delete every stored sample of ``name``. Return how many went.

    Day files are rewritten whole and atomically. Only `diarize run` writes
    ``voices/``, and it runs one at a time (ADR-0016), so no append is lost.
    """
    directory = paths.local_roots().state / VOICES
    removed = 0
    for path in sorted(directory.glob("*.jsonl")):
        records = streams.read_day(path)
        kept = [record for record in records if record.get("name") != name]
        if len(kept) == len(records):
            continue
        removed += len(records) - len(kept)
        if kept:
            documents.write(
                path,
                "".join(
                    json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
                    for record in kept
                ),
            )
        else:
            path.unlink(missing_ok=True)
    return removed


def harvest_samples(
    diarizer: engine.Diarizer,
    settings: DiarizationConfig,
    *,
    owner: str = "",
    aliases: Collection[str] = (),
) -> list[VoiceSample]:
    """Embed pending dictation and signal clips into the base's ``voices/``.

    ``owner`` and ``aliases`` name the owner: their dictation clips become
    owner samples, and their browser lines stay out of the signal samples.
    """
    base = paths.local_roots()
    directory = base.state / VOICES
    embedding = models.embedding_id(settings)
    stored = voice_samples(directory)
    # A sample of another embedding model cannot be compared, so the clip it
    # came from counts as pending again.
    current = [sample for sample in stored if sample.setup == embedding]
    stale = len(stored) - len(current)
    if stale:
        log.warning("diarization: %d voice samples of another model", stale)
    done = {sample.input for sample in current if sample.input}
    counts = Counter(sample.name for sample in current)
    excluded = {name for name in (owner, *aliases) if name}
    # Pending work is the retention window, as in lib.pending: older clips have
    # no audio left to cut.
    since = clock.utc_now().date() - timedelta(
        days=lib_config.load_common().retention_days
    )
    pending: list[tuple[str, paths.Roots, harvest.Sample]] = []
    for host, roots in all_roots():
        records = [
            record
            for record in read_records(roots.state / "text", since)
            if _usable(record)
        ]
        if owner:
            pending += [
                (host, roots, sample)
                for sample in harvest.owner(
                    records, name=owner, min_sample_s=settings.min_sample_s, done=done
                )
            ]
        lines = [record for record in records if record.get("channel") == "sys"]
        if lines:
            events = read_records(roots.state / "events/signals", since)
            pending += [
                (host, roots, sample)
                for sample in _signal(
                    lines,
                    events,
                    excluded=excluded,
                    min_sample_s=settings.min_sample_s,
                    done=done,
                )
            ]
    pending.sort(key=lambda item: item[2].start)
    # The cap comes first: a speaker at the cap must not hold the audio budget
    # that another speaker could use.
    allowed = harvest.bounded(
        harvest.capped(
            [sample for _, _, sample in pending],
            settings.max_samples_per_speaker,
            counts,
        ),
        settings.harvest_max_s,
    )
    # A sample is a frozen dataclass, so the kept ones identify the pairs.
    keep = set(allowed)
    written: list[VoiceSample] = []
    for host, roots, sample in pending:
        if sample not in keep:
            continue
        vector = _embed_sample(diarizer, roots, sample)
        if vector is None:
            continue
        record = VoiceSample(
            ts=clock.iso(),
            name=sample.name,
            source=sample.source,
            host=host,
            start=sample.start,
            end=sample.end,
            duration_s=round(sample.duration_s, 3),
            setup=embedding,
            embedding_b64=encode(vector),
            input=sample.input,
        )
        streams.append(
            streams.day_path(directory, clock.utc_now().date()),
            record.model_dump(mode="json"),
        )
        counts[sample.name] += 1
        written.append(record)
    return written


def voiceprints(
    settings: DiarizationConfig,
    entries: Sequence[Person],
    *,
    host: str,
    interaction: str,
) -> tuple[dict[str, Print], dict[str, str]]:
    """A print per person, and the clusters of this interaction the owner named.

    A print is the L2-normalized mean of the person's trusted samples: the
    centroids their people.yaml references point at in every host root, and
    their samples in ``voices/``. Every name in ``voices/`` gets a print, so a
    host without ``people.yaml`` still names the owner. A reference to this
    interaction also overrides the automatic name.
    """
    embedding = models.embedding_id(settings)
    vectors: dict[str, list[np.ndarray]] = {}
    evidence: dict[str, set[MatchSource]] = {}
    references: dict[str, str] = {}
    roots = dict(all_roots())
    index: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for person in entries:
        found = vectors.setdefault(person.name, [])
        seen = evidence.setdefault(person.name, set())
        for reference in person.voices:
            vector = _reference(index, roots, reference, embedding)
            if vector is not None:
                found.append(vector)
                seen.add("vault")
            if reference.host == host and reference.interaction == interaction:
                references[reference.cluster] = person.name
    skipped = 0
    for sample in voice_samples():
        if sample.setup != embedding:
            skipped += 1
            continue
        if sample.source == "signal" and not settings.use_signal_samples:
            continue
        vectors.setdefault(sample.name, []).append(decode(sample.embedding_b64))
        evidence.setdefault(sample.name, set()).add(sample.source)
    if skipped:
        # A model change invalidates prints made by the old one (ADR-0028).
        log.warning("diarization: skipped %d voice samples of another model", skipped)
    prints: dict[str, Print] = {}
    for name, found in vectors.items():
        if not found:
            continue
        prints[name] = Print(
            name=name,
            vector=match.centroid(found, [1.0] * len(found)),
            source=_best(evidence[name]),
        )
    return prints, references


def _best(seen: set[MatchSource]) -> MatchSource:
    for source in ("vault", "owner", "signal"):
        if source in seen:
            return source
    return "owner"


def _reference(
    index: dict[str, dict[str, list[dict[str, Any]]]],
    roots: dict[str, paths.Roots],
    reference: VoiceRef,
    embedding: str,
) -> np.ndarray | None:
    """The centroid a people.yaml reference points at, for this model."""
    root = roots.get(reference.host)
    if root is None:
        log.warning("diarization: no host root for %s", reference.host)
        return None
    by_interaction = index.get(reference.host)
    if by_interaction is None:
        by_interaction = index[reference.host] = _ok_records(root)
    records = by_interaction.get(reference.interaction, [])
    if not records:
        log.warning(
            "diarization: %s %s: no diarization record",
            reference.host,
            reference.interaction,
        )
        return None
    # A later re-run of an interaction leaves an older record behind; the one
    # of this embedding model wins.
    matching = [
        record
        for record in reversed(records)
        if record.get("embedding_setup") == embedding
    ]
    if not matching:
        log.warning(
            "diarization: %s %s %s: embedding model changed; skipping the reference",
            reference.host,
            reference.interaction,
            reference.cluster,
        )
        return None
    for record in matching:
        cluster = (record.get("clusters") or {}).get(reference.cluster) or {}
        if cluster.get("embedding_b64"):
            return decode(cluster["embedding_b64"])
    log.warning(
        "diarization: %s %s: no centroid for cluster %s",
        reference.host,
        reference.interaction,
        reference.cluster,
    )
    return None


def _ok_records(roots: paths.Roots) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for record in read_records(roots.state / RECORDS):
        if record.get("outcome") != "ok" or not record.get("input"):
            continue
        found.setdefault(record["input"], []).append(record)
    return found


def _usable(record: dict[str, Any]) -> bool:
    return bool(
        record.get("outcome") == "ok"
        and record.get("input")
        and record.get("start")
        and record.get("end")
    )


def _signal(
    lines: Sequence[dict[str, Any]],
    events: Sequence[dict[str, Any]],
    *,
    excluded: set[str],
    min_sample_s: float,
    done: set[str],
) -> list[harvest.Sample]:
    """One meeting at a time: a line two meetings name differently is unclear.

    A ``meeting-end`` clears the speaker set, so it goes to ``harvest`` too.
    """
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for event in events:
        if event.get("kind") in {"speaking", "meeting-end"}:
            key = (str(event.get("platform")), str(event.get("code")))
            groups.setdefault(key, []).append(event)
    found: dict[str, list[harvest.Sample]] = {}
    for group in groups.values():
        for sample in harvest.signal(
            lines, group, excluded=excluded, min_sample_s=min_sample_s, done=done
        ):
            found.setdefault(sample.input, []).append(sample)
    return [items[0] for items in found.values() if len(items) == 1]


def _embed_sample(
    diarizer: engine.Diarizer, roots: paths.Roots, sample: harvest.Sample
) -> np.ndarray | None:
    """Cut one sample from its root and embed it. None when there is no audio."""
    channel = "mic" if sample.source == "owner" else "sys"
    pcm = audio.cut(
        roots.state,
        channel,
        clock.parse_iso(sample.start),
        clock.parse_iso(sample.end),
    )
    values = samples(pcm)
    if not values.any():
        log.warning(
            "diarization: no audio for %s sample %s", sample.source, sample.input
        )
        return None
    try:
        return diarizer.embed(values)
    except (ValueError, RuntimeError) as error:
        log.warning("diarization: cannot embed %s: %s", sample.input, error)
        return None
