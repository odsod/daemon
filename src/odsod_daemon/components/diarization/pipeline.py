"""Diarize one interaction channel: harvest, cut, chunk, embed, match, append.

The job is one child process per interaction (ADR-0028). ``enabled`` gates
interactions' child process, not this command: ``odsodctl diarize run`` works
on a disabled host, which is how the owner and the live test try it.
"""

from __future__ import annotations

import base64
import json
import logging
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import numpy as np
from pydantic import ValidationError

from odsod_daemon.components.diarization import (
    engine,
    harvest,
    match,
    models,
    people,
)
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.contract import (
    Channel,
    ClusterInfo,
    DiarizationRecord,
    NameSource,
    Outcome,
    Person,
    Segment,
    VoiceRef,
    VoiceSample,
)
from odsod_daemon.lib import audio, clock, documents, paths, streams
from odsod_daemon.lib import config as lib_config

log = logging.getLogger(__name__)

RECORDS = "diarization"
VOICES = "voices"
# Up to this much clean speech makes one cluster centroid (ADR-0028 step 5).
CENTROID_S = 30.0
# The spike measured the cluster threshold, not these three. The plan's bench
# grid starts at a 0.6 voiceprint threshold and a 0.05 lead (ADR-0028, plan
# step 9); linking two chunks of one voice sits well above 0.7.
LINK_THRESHOLD = 0.7
VOICEPRINT_THRESHOLD = 0.6
VOICEPRINT_MARGIN = 0.05


@dataclass(frozen=True)
class Print:
    """One person's voiceprint: the mean of their trusted samples."""

    name: str
    vector: np.ndarray
    # The best evidence behind the print, for the record's ``source``.
    source: NameSource


@dataclass(frozen=True)
class Analysis:
    """One interaction channel over all chunks."""

    clusters: list[match.Cluster]
    segments: list[Segment]


def roots_for(host: str) -> paths.Roots:
    """The host root of ``host``, or this root when ``host`` is this host."""
    local = paths.local_roots()
    if host == lib_config.host_name():
        return local
    state = local.state / paths.HOSTS / paths.check_host(host)
    return paths.Roots(state=state, run=state / "run", config=local.config)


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


def samples(pcm: bytes) -> np.ndarray:
    """Raw s16le PCM as float32 in -1..1, the shape sherpa-onnx takes."""
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def encode(vector: np.ndarray) -> str:
    """A centroid as base64 float32, about 1.4 KB (ADR-0028)."""
    return base64.b64encode(np.asarray(vector, dtype=np.float32).tobytes()).decode()


def decode(text: str) -> np.ndarray:
    return np.frombuffer(base64.b64decode(text), dtype=np.float32)


def chunk_bounds(duration_s: float, max_chunk_s: float) -> list[tuple[float, float]]:
    """Consecutive half-open chunks of at most ``max_chunk_s``."""
    bounds: list[tuple[float, float]] = []
    start = 0.0
    while start < duration_s - 1e-9:
        end = min(start + max_chunk_s, duration_s)
        bounds.append((start, end))
        start = end
    return bounds


def cluster_audio(
    chunk: np.ndarray,
    turns: Sequence[engine.Turn],
    min_sample_s: float,
    limit_s: float = CENTROID_S,
) -> np.ndarray:
    """Up to ``limit_s`` of a cluster's speech: its long turns, else all.

    A cluster of only short turns still needs an embedding to be numbered, so
    the short ones stand in when nothing is at least ``min_sample_s``.
    """
    long_turns = [turn for turn in turns if turn.end_s - turn.start_s >= min_sample_s]
    parts: list[np.ndarray] = []
    total = 0.0
    for turn in long_turns or turns:
        if total >= limit_s:
            break
        low = max(0, round(turn.start_s * audio.SAMPLE_RATE))
        high = min(len(chunk), round(turn.end_s * audio.SAMPLE_RATE))
        room = round((limit_s - total) * audio.SAMPLE_RATE)
        piece = chunk[low:high][:room]
        if piece.size:
            parts.append(piece)
            total += piece.size / audio.SAMPLE_RATE
    return np.concatenate(parts) if parts else np.zeros(0, np.float32)


def analyse(
    diarizer: engine.Diarizer, values: np.ndarray, settings: DiarizationConfig
) -> Analysis:
    """Diarize each chunk, link the clusters, and place every segment."""
    duration = len(values) / audio.SAMPLE_RATE
    bounds = chunk_bounds(duration, settings.max_chunk_s)
    pieces: list[list[match.Piece]] = []
    raw: list[list[engine.Turn]] = []
    for start_s, end_s in bounds:
        chunk = values[
            round(start_s * audio.SAMPLE_RATE) : round(end_s * audio.SAMPLE_RATE)
        ]
        turns = diarizer.turns(chunk) if chunk.size else []
        pieces.append(_pieces(diarizer, chunk, turns, start_s, settings.min_sample_s))
        raw.append(turns)
    link = match.link(pieces, _link_threshold(settings))
    segments = [
        Segment(
            start_s=round(turn.start_s + bounds[index][0], 3),
            end_s=round(turn.end_s + bounds[index][0], 3),
            cluster=link.maps[index][str(turn.cluster)],
        )
        for index, turns in enumerate(raw)
        for turn in turns
    ]
    return Analysis(clusters=link.clusters, segments=segments)


def _pieces(
    diarizer: engine.Diarizer,
    chunk: np.ndarray,
    turns: Sequence[engine.Turn],
    offset_s: float,
    min_sample_s: float,
) -> list[match.Piece]:
    groups: dict[int, list[engine.Turn]] = {}
    for turn in turns:
        groups.setdefault(turn.cluster, []).append(turn)
    pieces = []
    for cluster, group in sorted(groups.items()):
        pieces.append(
            match.Piece(
                cluster=str(cluster),
                embedding=diarizer.embed(cluster_audio(chunk, group, min_sample_s)),
                duration_s=sum(turn.end_s - turn.start_s for turn in group),
                first_s=group[0].start_s + offset_s,
            )
        )
    return pieces


def _link_threshold(settings: DiarizationConfig) -> float:
    if settings.chunk_link_threshold is None:
        return LINK_THRESHOLD
    return settings.chunk_link_threshold


def build_engine(
    settings: DiarizationConfig, roots: paths.Roots | None = None
) -> engine.Diarizer:
    """The sherpa engine for this config, or raise ``models.SetupError``."""
    directory = models.directory(roots)
    if not models.ready(directory, settings.embedding_model):
        raise models.MissingModel(
            f"models are missing in {directory}; run `odsodctl diarize setup`"
        )
    return engine.SherpaDiarizer(
        segmentation=models.segmentation_file(directory),
        embedding=models.embedding_file(directory, settings.embedding_model),
        threads=settings.threads,
        cluster_threshold=settings.cluster_threshold,
        min_duration_on_s=settings.min_duration_on_s,
        min_duration_off_s=settings.min_duration_off_s,
    )


def run(
    settings: DiarizationConfig,
    *,
    host: str,
    interaction: str,
    channel: str,
    start: datetime,
    end: datetime,
    owner: str = "",
    diarizer: engine.Diarizer | None = None,
) -> DiarizationRecord:
    """Diarize one interaction channel and append its record (ADR-0028).

    ``owner`` names the owner's dictation clips and keeps their browser lines
    out of the signal samples; without it only signal samples are harvested.
    """
    if channel not in audio.CHANNELS:
        raise ValueError(f"bad channel: {channel!r}")
    typed = cast(Channel, channel)
    roots = roots_for(host)
    began = clock.monotonic()
    setup = models.setup_id(settings)
    try:
        diarizer = diarizer or build_engine(settings, roots)
    except (models.SetupError, engine.EngineUnavailable) as error:
        log.warning("diarization unavailable: %s", error)
        return _append(
            roots,
            setup,
            interaction=interaction,
            channel=typed,
            start=start,
            end=end,
            outcome="failed",
            error=str(error),
            ms=_ms(began),
        )

    try:
        harvest_samples(diarizer, settings, setup, owner=owner)
    except (OSError, RuntimeError, ValueError) as error:
        # A sample that will not embed must not cost the interaction its record.
        log.warning("diarization: harvest stopped: %s", error)

    values = samples(audio.cut(roots.state, channel, start, end))
    if values.any():
        outcome, analysis = "ok", analyse(diarizer, values, settings)
    elif _on_disk(roots, channel, start, end):
        outcome, analysis = "empty", Analysis(clusters=[], segments=[])
    else:
        outcome, analysis = "expired", Analysis(clusters=[], segments=[])

    clusters: dict[str, ClusterInfo] = {}
    if analysis.clusters:
        names, scores, sources = _names(
            settings, setup, analysis.clusters, host=host, interaction=interaction
        )
        labels = match.display_labels(names)
        clusters = {
            cluster.id: ClusterInfo(
                label=labels[index],
                name=names[index],
                score=scores[index],
                source=sources[index],
                duration_s=round(cluster.duration_s, 3),
                embedding_b64=encode(cluster.embedding),
            )
            for index, cluster in enumerate(analysis.clusters)
        }
    return _append(
        roots,
        setup,
        interaction=interaction,
        channel=typed,
        start=start,
        end=end,
        outcome=outcome,
        segments=analysis.segments,
        clusters=clusters,
        ms=_ms(began),
    )


def _on_disk(roots: paths.Roots, channel: str, start: datetime, end: datetime) -> bool:
    """At least one hour file of the range is still there (its audio is zeros).

    No hour file at all means retention took the range: ``expired``, not
    ``empty`` (ADR-0028).
    """
    hours = max(1, math.ceil((end - start).total_seconds() / 3600))
    return any(
        audio.hour_file(roots.state, channel, start + timedelta(hours=index)).is_file()
        for index in range(hours)
    )


def _names(
    settings: DiarizationConfig,
    setup: str,
    clusters: Sequence[match.Cluster],
    *,
    host: str,
    interaction: str,
) -> tuple[list[str | None], list[float | None], list[NameSource | None]]:
    """Name each cluster: a people.yaml reference first, then a print match."""
    entries = people.current(paths.local_roots())
    prints, references = voiceprints(
        settings, setup, entries, host=host, interaction=interaction
    )
    threshold = (
        VOICEPRINT_THRESHOLD
        if settings.voiceprint_threshold is None
        else settings.voiceprint_threshold
    )
    margin = (
        VOICEPRINT_MARGIN
        if settings.voiceprint_margin is None
        else settings.voiceprint_margin
    )
    names: list[str | None] = []
    scores: list[float | None] = []
    sources: list[NameSource | None] = []
    for cluster in clusters:
        referenced = references.get(cluster.id)
        if referenced is not None:
            names.append(referenced)
            scores.append(None)
            sources.append("vault")
            continue
        found = {
            print_.name: match.cosine(cluster.embedding, print_.vector)
            for print_ in prints.values()
        }
        name = match.choose(found, threshold, margin)
        names.append(name)
        scores.append(found[name] if name is not None else None)
        sources.append(prints[name].source if name is not None else None)
    return names, scores, sources


def voiceprints(
    settings: DiarizationConfig,
    setup: str,
    entries: Sequence[Person],
    *,
    host: str,
    interaction: str,
) -> tuple[dict[str, Print], dict[str, str]]:
    """A print per person, and the clusters of this interaction the owner named.

    A print is the L2-normalized mean of the person's trusted samples: the
    centroids their people.yaml references point at in every host root, and
    the owner and (when the config allows it) signal samples in ``voices/``.
    A reference to this interaction also overrides the automatic name.
    """
    vectors: dict[str, list[np.ndarray]] = {}
    evidence: dict[str, set[NameSource]] = {}
    references: dict[str, str] = {}
    roots = dict(all_roots())
    stored = voice_samples()
    stale = sum(1 for sample in stored if sample.setup != setup)
    if stale:
        # A model change invalidates prints made by the old one (ADR-0028).
        log.warning("diarization: skipped %d voice samples from another model", stale)
    for person in entries:
        found = vectors.setdefault(person.name, [])
        seen = evidence.setdefault(person.name, set())
        for reference in person.voices:
            vector = _reference(roots, reference, setup)
            if vector is not None:
                found.append(vector)
                seen.add("vault")
            if reference.host == host and reference.interaction == interaction:
                references[reference.cluster] = person.name
        for sample in stored:
            if sample.name != person.name or sample.setup != setup:
                continue
            if sample.source == "signal" and not settings.use_signal_samples:
                continue
            found.append(decode(sample.embedding_b64))
            seen.add(sample.source)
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


def _best(seen: set[NameSource]) -> NameSource:
    for source in ("vault", "owner", "signal"):
        if source in seen:
            return source
    return "owner"


def _reference(
    roots: dict[str, paths.Roots], reference: VoiceRef, setup: str
) -> np.ndarray | None:
    roots_by_host = roots.get(reference.host)
    if roots_by_host is None:
        log.warning("diarization: no host root for %s", reference.host)
        return None
    for record in read_records(roots_by_host.state / RECORDS):
        if record.get("input") != reference.interaction:
            continue
        cluster = (record.get("clusters") or {}).get(reference.cluster) or {}
        if not cluster.get("embedding_b64"):
            continue
        if record.get("setup") != setup:
            log.warning(
                "diarization: %s %s %s: model changed; skipping the reference",
                reference.host,
                reference.interaction,
                reference.cluster,
            )
            return None
        return decode(cluster["embedding_b64"])
    log.warning(
        "diarization: %s %s %s: no centroid in diarization/",
        reference.host,
        reference.interaction,
        reference.cluster,
    )
    return None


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


def harvest_samples(
    diarizer: engine.Diarizer,
    settings: DiarizationConfig,
    setup: str,
    *,
    owner: str = "",
) -> list[VoiceSample]:
    """Embed pending dictation and signal clips into the base's ``voices/``."""
    base = paths.local_roots()
    directory = base.state / VOICES
    stored = voice_samples(directory)
    done = {sample.input for sample in stored if sample.input}
    counts = Counter(sample.name for sample in stored)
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
                    excluded={owner} if owner else set(),
                    min_sample_s=settings.min_sample_s,
                    done=done,
                )
            ]
    pending.sort(key=lambda item: item[2].start)
    # ``bounded`` keeps a prefix, so the pairs follow the same order.
    within_budget = harvest.bounded(
        [sample for _, _, sample in pending], settings.harvest_max_s
    )
    written: list[VoiceSample] = []
    for host, roots, sample in pending[: len(within_budget)]:
        if (
            settings.max_samples_per_speaker is not None
            and counts[sample.name] >= settings.max_samples_per_speaker
        ):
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
            setup=setup,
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
    """One meeting at a time: a line two meetings name differently is unclear."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for event in events:
        if event.get("kind") == "speaking":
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


def _append(
    roots: paths.Roots,
    setup: str,
    *,
    interaction: str,
    channel: Channel,
    start: datetime,
    end: datetime,
    outcome: Outcome,
    segments: Sequence[Segment] = (),
    clusters: dict[str, ClusterInfo] | None = None,
    ms: int | None = None,
    error: str | None = None,
) -> DiarizationRecord:
    record = DiarizationRecord(
        ts=clock.iso(),
        input=interaction,
        outcome=outcome,
        channel=channel,
        start=clock.iso(start),
        end=clock.iso(end),
        segments=list(segments),
        clusters=clusters or {},
        setup=setup,
        ms=ms,
        error=error,
    )
    streams.append(
        streams.day_path(roots.state / RECORDS, clock.utc_now().date()),
        record.model_dump(mode="json"),
    )
    return record


def _ms(began: float) -> int:
    return round((clock.monotonic() - began) * 1000)
