"""The real diarization models on four LibriVox readers (ADR-0028).

Marked `live`: it needs the `diarize` extra and the pinned ONNX models. The
models go into the test's temp root, never into the live state; a directory
named by ``ODSOD_DAEMON_TEST_MODELS`` is linked in instead of downloading.

The test enrolls two readers from a first interaction, then checks a second
interaction: the four voices separate, the two enrolled ones get their names,
and the other two stay `Speaker N`. It runs the cluster threshold the spike
measured for clean studio voices (0.8); live audio starts at 1.0.
"""

from __future__ import annotations

import importlib.util
import json
import os
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from typer.testing import CliRunner

from odsod_daemon.cli import app
from odsod_daemon.components.diarization import models
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.lib import audio, clock, paths

pytestmark = pytest.mark.live

FIXTURES = Path(__file__).parent / "testdata/audio"
SECOND = audio.SAMPLE_RATE
HOST = "test-host"
# Silence between two turns, so the segmentation does not smear a boundary.
GAP = 0.6

# reader -> (fixture, windows of (offset, length) in seconds)
READERS = {
    "Availle": ("en-chinese-feet", [(0.0, 7.0), (3.8, 7.0)]),
    "Lars Rolander": ("sv-udhr-article1", [(0.0, 7.0), (7.4, 7.0)]),
    "David Clarke": ("en-study-in-scarlet", [(0.0, 7.0), (6.0, 7.0)]),
    "Adam": ("sv-udhr-preamble", [(0.0, 7.0), (6.0, 7.0)]),
}

# Interaction 1 enrolls two readers (Availle and Rolander).
TURNS_ONE = [
    ("Availle", 0.0, 8.0),
    ("Lars Rolander", 8.0, 8.0),
    ("Availle", 16.0, 8.0),
    ("Lars Rolander", 24.0, 7.0),
]
# Interaction 2 holds all four, twice each.
TURNS_TWO = [
    ("Availle", 0.0, 7.0),
    ("Lars Rolander", 7.0, 7.0),
    ("David Clarke", 14.0, 7.0),
    ("Adam", 21.0, 7.0),
    ("Availle", 28.0, 7.0),
    ("Lars Rolander", 35.0, 7.0),
    ("David Clarke", 42.0, 7.0),
    ("Adam", 49.0, 7.0),
]


def ident(start: datetime) -> str:
    """The interaction ID of a first utterance (ADR-0003)."""
    moment = start.astimezone(UTC)
    return moment.strftime("%Y%m%dT%H%M%S.") + f"{moment.microsecond // 1000:03d}Z"


def pcm_of(fixture: str) -> np.ndarray:
    with wave.open(str(FIXTURES / f"{fixture}.wav")) as handle:
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")


def splice(
    turns: list[tuple[str, float, float]],
) -> tuple[np.ndarray, list[tuple[str, float, float]]]:
    """One clip of the turns, each cut from its fixture, with gaps between.

    Returns the clip and each turn's span in it.
    """
    pieces: list[np.ndarray] = []
    spans: list[tuple[str, float, float]] = []
    used: dict[str, int] = {}
    cursor = 0.0
    for index, (reader, _start, length) in enumerate(turns):
        if index:
            pieces.append(np.zeros(round(GAP * SECOND), dtype="<i2"))
            cursor += GAP
        fixture, windows = READERS[reader]
        offset = windows[min(used.get(reader, 0), len(windows) - 1)][0]
        used[reader] = used.get(reader, 0) + 1
        low = round(offset * SECOND)
        piece = pcm_of(fixture)[low : low + round(length * SECOND)]
        pieces.append(piece)
        # The fixture may end before the requested length: the span follows
        # what was really cut.
        actual = piece.size / SECOND
        spans.append((reader, cursor, actual))
        cursor += actual
    return np.concatenate(pieces), spans


def write_pcm(root: Path, start: datetime, samples: np.ndarray) -> None:
    """Place the clip in the mic hour file at ``start``."""
    offset = round((start - audio.hour_start(start)).total_seconds() * SECOND) * 2
    path = audio.hour_file(root / "state", "mic", start)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray(path.read_bytes()) if path.is_file() else bytearray()
    if len(data) < offset:
        data += bytes(offset - len(data))
    data[offset : offset + 2 * samples.size] = samples.astype("<i2").tobytes()
    path.write_bytes(bytes(data))


def require_models(root: Path) -> None:
    if importlib.util.find_spec("sherpa_onnx") is None:
        pytest.skip("the diarize extra is not installed")
    settings = DiarizationConfig()
    directory = models.directory(
        paths.Roots(state=root / "state", run=root / "run", config=root / "config")
    )
    cached = os.environ.get("ODSOD_DAEMON_TEST_MODELS")
    if cached and not models.ready(directory, settings):
        source = Path(cached)
        directory.mkdir(parents=True, exist_ok=True)
        for model_name in (
            models.segmentation_file(source, settings.segmentation_model).name,
            models.embedding_file(source, settings.embedding_model).name,
        ):
            (directory / model_name).symlink_to(source / model_name)
    if not models.ready(directory, settings):
        pytest.skip(
            "the pinned models are missing; run `odsodctl diarize setup` in a "
            "temp root and set ODSOD_DAEMON_TEST_MODELS to its "
            "state/models/diarization"
        )


def configure(root: Path) -> None:
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config/config.json").write_text(
        """{
  "common": {
    "host": "test-host",
    "inference": {
      "whisper_url": "http://localhost:8178/v1/audio/transcriptions",
      "llama_url": "http://localhost:8179/v1/chat/completions"
    }
  },
  "interactions": {"owner_name": "Owner"},
  "diarization": {"enabled": true, "threads": 4, "cluster_threshold": 0.8}
}
"""
    )


def run_diarize(root: Path, ident: str, start: datetime, end: datetime):
    result = CliRunner().invoke(
        app,
        [
            "diarize",
            "run",
            "--host",
            HOST,
            "--id",
            ident,
            "--channel",
            "mic",
            "--start",
            clock.iso(start),
            "--end",
            clock.iso(end),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    record = json.loads(result.stdout)
    assert record["outcome"] == "ok", record
    return record


def cluster_of(record: dict, start_s: float, end_s: float) -> str | None:
    """The cluster with the most overlap with one span."""
    best, best_overlap = None, 0.0
    for segment in record["segments"]:
        overlap = min(segment["end_s"], end_s) - max(segment["start_s"], start_s)
        if overlap > best_overlap:
            best, best_overlap = segment["cluster"], overlap
    return best


def majority(record: dict, reader: str, spans: list[tuple[str, float, float]]) -> str:
    """The cluster that holds most of one reader's speech."""
    totals: dict[str, float] = {}
    for name, start, length in spans:
        if name != reader:
            continue
        cluster = cluster_of(record, start, start + length)
        if cluster is not None:
            totals[cluster] = totals.get(cluster, 0.0) + length
    assert totals, f"{reader}: no cluster at all"
    return max(totals, key=lambda cluster: totals[cluster])


def named_share_is(reader: str):
    """A predicate factory: a cluster carries this reader's name."""

    def accept(info: dict) -> bool:
        return bool(info.get("name") == reader)

    return accept


def share(
    record: dict,
    spans: list[tuple[str, float, float]],
    reader: str,
    accept,
) -> float:
    """Share of one reader's speech inside the clusters ``accept`` likes."""
    total = 0.0
    hits = 0.0
    for name, start, length in spans:
        if name != reader:
            continue
        total += length
        for segment in record["segments"]:
            overlap = min(segment["end_s"], start + length) - max(
                segment["start_s"], start
            )
            if overlap <= 0:
                continue
            info = record["clusters"].get(segment["cluster"]) or {}
            if accept(info):
                hits += overlap
    return hits / total if total else 0.0


def test_two_enrolled_readers_are_named_and_the_others_stay_speaker_n(temp_root):
    root = temp_root
    configure(root)
    require_models(root)

    first_start = clock.utc_now().replace(microsecond=0) - timedelta(hours=2)
    first_clip, first_spans = splice(TURNS_ONE)
    write_pcm(root, first_start, first_clip)
    first = run_diarize(
        root,
        ident(first_start),
        first_start,
        first_start + timedelta(seconds=first_clip.size / SECOND),
    )

    # Enroll the two readers the first interaction separated.
    enrolled = {
        reader: majority(first, reader, first_spans)
        for reader in ("Availle", "Lars Rolander")
    }
    assert enrolled["Availle"] != enrolled["Lars Rolander"]
    (root / "config/people.yaml").write_text(
        "".join(
            f"- name: {reader}\n  voices:\n    - host: {HOST}\n"
            f"      interaction: {ident(first_start)}\n      cluster: {cluster}\n"
            for reader, cluster in enrolled.items()
        )
    )

    second_start = first_start + timedelta(minutes=30)
    second_clip, second_spans = splice(TURNS_TWO)
    write_pcm(root, second_start, second_clip)
    second = run_diarize(
        root,
        ident(second_start),
        second_start,
        second_start + timedelta(seconds=second_clip.size / SECOND),
    )

    # The four voices separate, and the two enrolled ones carry their names.
    assert len(second["clusters"]) >= 3
    for reader in ("Availle", "Lars Rolander"):
        named = share(second, second_spans, reader, named_share_is(reader))
        assert named > 0.5, (reader, named)

    # The two readers that were never enrolled keep `Speaker N` clusters.
    for reader in ("David Clarke", "Adam"):
        unnamed = share(
            second, second_spans, reader, lambda info: info.get("name") is None
        )
        assert unnamed > 0.75, (reader, unnamed)
