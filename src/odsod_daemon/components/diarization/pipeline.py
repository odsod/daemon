"""Diarize one interaction channel: cut, chunk, embed, match and append.

The job is one child process per interaction (ADR-0028). ``enabled`` gates
interactions' child process, not this command: ``odsodctl diarize run`` works
on a disabled host, which is how the owner and the live test try it.

The ``voices/`` store and the prints live in ``voices.py``; this module reads
them and never writes them.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import cast

import numpy as np

from odsod_daemon.components.diarization import engine, match, models, people
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.contract import (
    Channel,
    ClusterInfo,
    DiarizationRecord,
    MatchSource,
    Outcome,
    Segment,
)
from odsod_daemon.components.diarization.voices import (
    RECORDS,
    decode,
    encode,
    harvest_samples,
    samples,
    voiceprints,
)
from odsod_daemon.lib import audio, clock, documents, paths, streams
from odsod_daemon.lib import config as lib_config

log = logging.getLogger(__name__)

# Up to this much clean speech makes one cluster centroid (ADR-0028 step 5).
CENTROID_S = 30.0


@dataclass(frozen=True)
class Analysis:
    """One interaction channel over all chunks."""

    clusters: list[match.Cluster]
    segments: list[Segment]


@dataclass(frozen=True)
class Cached:
    """A saved analysis and the run time it was recorded with."""

    analysis: Analysis
    ms: int | None


def cache_path(setup: str, values: np.ndarray) -> Path | None:
    """Where this setup's analysis of this audio would be saved."""
    root = os.environ.get(paths.DIARIZE_CACHE)
    if not root:
        return None
    digest = hashlib.sha256(values.tobytes()).hexdigest()[:32]
    return Path(root) / setup / f"{digest}.json"


def read_analysis(setup: str, values: np.ndarray) -> Cached | None:
    """A saved analysis of the same audio and setup, or None.

    The bench saves what one setup clustered, so a voiceprint or precedence
    setup reuses it instead of paying the clustering again (ADR-0028). The
    names are still matched on every run, against that run's people, voices
    and voiceprint settings.
    """
    path = cache_path(setup, values)
    if path is None or not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        analysis = Analysis(
            clusters=[
                match.Cluster(
                    id=str(item["id"]),
                    embedding=decode(item["embedding_b64"]),
                    duration_s=float(item["duration_s"]),
                    first_s=float(item["first_s"]),
                )
                for item in value["clusters"]
            ],
            segments=[Segment.model_validate(item) for item in value["segments"]],
        )
        ms = value.get("ms")
    except KeyError, TypeError, ValueError:
        # A half-written or older file is no hit; the run clusters its own.
        return None
    return Cached(analysis=analysis, ms=ms if isinstance(ms, int) else None)


def write_analysis(
    setup: str, values: np.ndarray, analysis: Analysis, ms: int | None
) -> None:
    """Save one analysis, or nothing when no cache directory is set."""
    path = cache_path(setup, values)
    if path is None:
        return
    documents.write_json(
        path,
        {
            "ms": ms,
            "clusters": [
                {
                    "id": cluster.id,
                    "embedding_b64": encode(cluster.embedding),
                    "duration_s": cluster.duration_s,
                    "first_s": cluster.first_s,
                }
                for cluster in analysis.clusters
            ],
            "segments": [
                segment.model_dump(mode="json") for segment in analysis.segments
            ],
        },
    )


def roots_for(host: str) -> paths.Roots:
    """The host root of ``host``, or this root when ``host`` is this host."""
    local = paths.local_roots()
    if host == lib_config.host_name():
        return local
    state = local.state / paths.HOSTS / paths.check_host(host)
    return paths.Roots(state=state, run=state / "run", config=local.config)


def chunk_bounds(duration_s: float, max_chunk_s: float) -> list[tuple[float, float]]:
    """Consecutive half-open chunks of at most ``max_chunk_s``."""
    bounds: list[tuple[float, float]] = []
    start = 0.0
    while start < duration_s - 1e-9:
        end = min(start + max_chunk_s, duration_s)
        bounds.append((start, end))
        start = end
    return bounds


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
        turns = _turns(diarizer, chunk)
        pieces.append(_pieces(diarizer, chunk, turns, start_s, settings.min_sample_s))
        raw.append(turns)
    link = match.link(pieces, settings.chunk_link_threshold)
    segments = sorted(
        (
            Segment(
                start_s=round(turn.start_s + bounds[index][0], 3),
                end_s=round(turn.end_s + bounds[index][0], 3),
                cluster=link.maps[index][str(turn.cluster)],
            )
            for index, turns in enumerate(raw)
            for turn in turns
        ),
        key=lambda segment: (segment.start_s, segment.end_s),
    )
    analysis = Analysis(clusters=link.clusters, segments=segments)
    if settings.cluster_merge_threshold is None:
        return analysis
    clusters, merged = match.merge(
        analysis.clusters, analysis.segments, settings.cluster_merge_threshold
    )
    return Analysis(clusters=clusters, segments=merged)


def _turns(diarizer: engine.Diarizer, chunk: np.ndarray) -> list[engine.Turn]:
    """The engine's turns, without the empty ones and in time order."""
    if not chunk.size:
        return []
    turns = [
        turn
        for turn in diarizer.turns(chunk)
        if round(turn.end_s * audio.SAMPLE_RATE)
        > round(turn.start_s * audio.SAMPLE_RATE)
    ]
    return sorted(turns, key=lambda turn: (turn.start_s, turn.end_s))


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
    return [
        match.Piece(
            cluster=str(cluster),
            embedding=_embed_cluster(diarizer, chunk, group, min_sample_s),
            duration_s=sum(turn.end_s - turn.start_s for turn in group),
            first_s=min(turn.start_s for turn in group) + offset_s,
        )
        for cluster, group in sorted(groups.items())
    ]


def _embed_cluster(
    diarizer: engine.Diarizer,
    chunk: np.ndarray,
    turns: Sequence[engine.Turn],
    min_sample_s: float,
    limit_s: float = CENTROID_S,
) -> np.ndarray:
    """L2-normalized mean of a cluster's clean turns (ADR-0028 step 5).

    Each turn is embedded on its own, so two turns are never spliced into one
    waveform and read as a single voice. A cluster of only short turns still
    needs a print to be numbered, so the short ones stand in.
    """
    long_turns = [turn for turn in turns if turn.end_s - turn.start_s >= min_sample_s]
    vectors: list[np.ndarray] = []
    weights: list[float] = []
    total = 0.0
    for turn in long_turns or turns:
        if total >= limit_s:
            break
        low = max(0, round(turn.start_s * audio.SAMPLE_RATE))
        high = min(len(chunk), round(turn.end_s * audio.SAMPLE_RATE))
        piece = chunk[low:high][: round((limit_s - total) * audio.SAMPLE_RATE)]
        if not piece.size:
            continue
        vectors.append(diarizer.embed(piece))
        weights.append(piece.size / audio.SAMPLE_RATE)
        total += weights[-1]
    if not vectors:
        raise ValueError("a cluster of no audio has no print")
    return match.centroid(vectors, weights)


def build_engine(settings: DiarizationConfig) -> engine.Diarizer:
    """The sherpa engine for this config, or raise ``models.SetupError``.

    Models live once, in the base root: a satellite or recorder host root has
    no ``models/`` of its own (ADR-0024).
    """
    directory = models.directory(paths.local_roots())
    if not models.ready(directory, settings):
        raise models.MissingModel(
            f"models are missing in {directory}; run `odsodctl diarize setup`"
        )
    return engine.SherpaDiarizer(
        segmentation=models.segmentation_file(directory, settings.segmentation_model),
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
    owner_aliases: Sequence[str] = (),
    diarizer: engine.Diarizer | None = None,
) -> DiarizationRecord:
    """Diarize one interaction channel and append its record (ADR-0028).

    ``owner`` and ``owner_aliases`` name the owner's dictation clips and keep
    their browser lines out of the signal samples; without them only signal
    samples are harvested.
    """
    if channel not in audio.CHANNELS:
        raise ValueError(f"bad channel: {channel!r}")
    typed = cast(Channel, channel)
    roots = roots_for(host)
    began = clock.monotonic()
    # An unpinned model key raises here, so the fingerprints stay inside the
    # guard and the failed record simply has none.
    setup: str | None = None
    embedding: str | None = None
    try:
        setup = models.setup_id(settings)
        embedding = models.embedding_id(settings)
        diarizer = diarizer or build_engine(settings)
    except (models.SetupError, engine.EngineUnavailable) as error:
        log.warning("diarization unavailable: %s", error)
        return _append(
            roots,
            setup,
            embedding,
            interaction=interaction,
            channel=typed,
            start=start,
            end=end,
            outcome="failed",
            error=str(error),
            ms=_ms(began),
        )

    try:
        harvest_samples(diarizer, settings, owner=owner, aliases=owner_aliases)
    except (OSError, RuntimeError, ValueError) as error:
        # A sample that will not embed must not cost the interaction its record.
        log.warning("diarization: harvest stopped: %s", error)

    values = samples(audio.cut(roots.state, channel, start, end))
    cached = read_analysis(setup, values) if setup and values.any() else None
    if cached is not None:
        outcome, analysis = "ok", cached.analysis
    elif values.any():
        outcome, analysis = "ok", analyse(diarizer, values, settings)
    elif _on_disk(roots, channel, start, end):
        outcome, analysis = "empty", Analysis(clusters=[], segments=[])
    else:
        outcome, analysis = "expired", Analysis(clusters=[], segments=[])

    clusters: dict[str, ClusterInfo] = {}
    if analysis.clusters:
        names, scores, sources = _names(
            settings, analysis.clusters, host=host, interaction=interaction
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
    record = _append(
        roots,
        setup,
        embedding,
        interaction=interaction,
        channel=typed,
        start=start,
        end=end,
        outcome=outcome,
        segments=analysis.segments,
        clusters=clusters,
        # A cached analysis keeps its own time, so `diarize_rtf` stays real.
        ms=cached.ms if cached is not None and cached.ms is not None else _ms(began),
    )
    if cached is None and outcome == "ok" and setup is not None:
        write_analysis(setup, values, analysis, record.ms)
    return record


def _on_disk(roots: paths.Roots, channel: str, start: datetime, end: datetime) -> bool:
    """At least one hour file of the range is still there (its audio is zeros).

    The walk visits every hour the range touches, so a range that crosses an
    hour start is not mistaken for one. No hour file at all means retention
    took the range: ``expired``, not ``empty`` (ADR-0028).
    """
    cursor = audio.hour_start(start)
    while cursor < end:
        if audio.hour_file(roots.state, channel, cursor).is_file():
            return True
        cursor += timedelta(hours=1)
    return False


def _names(
    settings: DiarizationConfig,
    clusters: Sequence[match.Cluster],
    *,
    host: str,
    interaction: str,
) -> tuple[list[str | None], list[float | None], list[MatchSource | None]]:
    """Name each cluster: a people.yaml reference first, then a print match."""
    prints, references = voiceprints(
        settings,
        people.current(paths.local_roots()),
        host=host,
        interaction=interaction,
    )
    names: list[str | None] = []
    scores: list[float | None] = []
    sources: list[MatchSource | None] = []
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
        name = match.choose(
            found, settings.voiceprint_threshold, settings.voiceprint_margin
        )
        names.append(name)
        scores.append(found[name] if name is not None else None)
        sources.append(prints[name].source if name is not None else None)
    return names, scores, sources


def _append(
    roots: paths.Roots,
    setup: str | None,
    embedding: str | None,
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
        embedding_setup=embedding,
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
