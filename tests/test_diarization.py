"""Speaker diarization through interactions, with a fake child and no model.

`tests/testdata/diarization/odsodctl` stands in for the child process: it runs
the real diarization pipeline with a scripted engine, so interactions meets a
real `diarization/` record. The recorder and desktop rules, the fallbacks and
the vault reference are checked end to end through the CLI and the files.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from typer.testing import CliRunner

from odsod_daemon.cli import app
from odsod_daemon.components.diarization import models
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.voices import encode
from odsod_daemon.components.interactions.contract import parse_front_matter
from odsod_daemon.lib import audio, clock, streams

FAKE_BIN = Path(__file__).parent / "testdata/diarization"
EMBEDDING = models.embedding_id(DiarizationConfig())


def ident(start: datetime) -> str:
    """The interaction ID of a first utterance (ADR-0003)."""
    moment = start.astimezone(UTC)
    return moment.strftime("%Y%m%dT%H%M%S.") + f"{moment.microsecond // 1000:03d}Z"


def seed(
    root: Path,
    *,
    host: str = "test-host",
    recorder: bool = False,
    precedence: str = "signals_first",
    diarization: bool = True,
    start: datetime | None = None,
) -> datetime:
    """A temp base with four spoken lines, and the config of the test."""
    for name in ("state", "run", "config"):
        (root / name).mkdir(parents=True, exist_ok=True)
    if recorder:
        (root / "state/events/recorder").mkdir(parents=True, exist_ok=True)
    (root / "config/config.json").write_text(
        json.dumps(
            {
                "common": {
                    "host": host,
                    "inference": {
                        "llama_url": "http://localhost:8179/v1/chat/completions",
                        "whisper_url": "http://localhost:8178",
                    },
                },
                "interactions": {"speaker_precedence": precedence},
                "diarization": {"enabled": diarization, "timeout_s": 60},
            }
        )
    )
    start = start or clock.utc_now().replace(microsecond=0) - timedelta(hours=1)
    channel = "mic" if recorder else "sys"
    for index in range(4):
        at = start + timedelta(seconds=index * 10)
        line = {
            "ts": clock.iso(at),
            "kind": "utterance",
            "id": f"{channel}-{index}",
            "channel": channel,
            "start": clock.iso(at),
            "end": clock.iso(at + timedelta(seconds=10)),
        }
        streams.append(
            streams.day_path(root / "state/utterances/ambient", at.date()), line
        )
        streams.append(
            streams.day_path(root / "state/text", at.date()),
            dict(line, kind="text", input=line["id"], outcome="ok", text="Hej"),
        )
    # Non-zero audio of the whole range: the fake child cuts it like the
    # real one, and all-zero audio would read as `empty`.
    samples = (np.sin(np.arange(40 * audio.SAMPLE_RATE) / 8.0) * 8000).astype("<i2")
    offset = (
        round((start - audio.hour_start(start)).total_seconds()) * 2 * audio.SAMPLE_RATE
    )
    path = audio.hour_file(root / "state", channel, start)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(offset) + samples.tobytes())

    now = clock.utc_now()
    for name in ("mic", "sys"):
        streams.append(
            streams.day_path(root / "state/coverage", now.date()),
            dict(ts=clock.iso(now), kind="covered", channel=name, end=clock.iso(now)),
        )
    return start


def plan(root: Path, interaction: str, turns, vectors) -> None:
    (root / "state/diarization-plan").mkdir(parents=True, exist_ok=True)
    (root / "state/diarization-plan" / f"{interaction}.json").write_text(
        json.dumps({"turns": [turns], "vectors": vectors})
    )


def meeting(root: Path, start: datetime) -> None:
    """A Meet call with Alice as the browser's one other speaker."""
    day = start.date()
    directory = root / "state/events/signals"
    streams.append(
        streams.day_path(directory, day),
        dict(
            ts=clock.iso(start - timedelta(seconds=60)),
            at=clock.iso(start - timedelta(seconds=60)),
            kind="meeting-start",
            platform="meet",
            code="abc",
            title="Sync",
        ),
    )
    streams.append(
        streams.day_path(directory, day),
        dict(
            ts=clock.iso(start - timedelta(seconds=5)),
            at=clock.iso(start - timedelta(seconds=5)),
            kind="speaking",
            platform="meet",
            code="abc",
            names=["Alice"],
        ),
    )
    # The meeting end closes the interaction: an open meeting keeps it alive.
    streams.append(
        streams.day_path(directory, day),
        dict(
            ts=clock.iso(start + timedelta(seconds=60)),
            at=clock.iso(start + timedelta(seconds=60)),
            kind="meeting-end",
            platform="meet",
            code="abc",
        ),
    )


def owner_voice(root: Path, name: str, vector: list[float]) -> None:
    """A stored voice sample: the print that names a cluster."""
    now = clock.utc_now()
    streams.append(
        streams.day_path(root / "state/voices", now.date()),
        {
            "ts": clock.iso(now),
            "kind": "sample",
            "name": name,
            "source": "owner",
            "host": "test-host",
            "start": clock.iso(now - timedelta(seconds=10)),
            "end": clock.iso(now),
            "duration_s": 10.0,
            "setup": EMBEDDING,
            "embedding_b64": encode(np.array(vector)),
            "input": f"dic-{name}",
        },
    )


def run_pass(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run one `odsodctl run interactions --once` and return the document."""
    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(root))
    monkeypatch.setenv("PATH", f"{FAKE_BIN}:{os.environ['PATH']}")
    result = CliRunner().invoke(app, ["run", "interactions", "--once"])
    assert result.exit_code == 0, result.output
    documents = sorted((root / "state/documents/interactions").glob("*.md"))
    assert len(documents) == 1, [path.name for path in documents]
    return documents[0].read_text()


def test_a_recorder_root_names_clusters_and_keeps_speaker_n(tmp_path, monkeypatch):
    root = tmp_path / "root"
    start = seed(root, recorder=True)
    owner_voice(root, "Alice", [1.0, 0.0])
    plan(
        root,
        ident(start),
        [[0.0, 10.0, 0], [10.0, 20.0, 1], [20.0, 30.0, 0], [30.0, 40.0, 1]],
        [[1.0, 0.0], [1.0, 0.0], [0.0, 1.0], [0.0, 1.0]],
    )

    document = run_pass(root, monkeypatch)

    assert "**Alice:**" in document
    assert "**Speaker 1:**" in document
    assert "spk:c0" in document and "spk:c1" in document
    meta = parse_front_matter(document)
    assert meta.diarization is not None
    assert meta.diarization["c0"].label == "Alice"
    assert meta.diarization["c0"].source == "owner"
    assert meta.diarization["c1"].label == "Speaker 1"
    # The label of an unknown voice is not a person.
    assert meta.participants == ["Alice"]
    day = clock.utc_now().date()
    record = streams.read_day(streams.day_path(root / "state/interactions", day))[0]
    assert record["outcome"] == "ok"
    # The document waits for the record: diarization wrote first.
    diarized = streams.read_day(streams.day_path(root / "state/diarization", day))
    assert [entry["outcome"] for entry in diarized] == ["ok"]
    finished = streams.read_day(
        streams.day_path(root / "state/finished/interactions", day)
    )
    assert len(finished) == 1
    assert diarized[0]["ts"] <= finished[0]["ts"]
    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert faults == []


def test_a_desktop_sys_line_follows_the_precedence(tmp_path, monkeypatch):
    signals = tmp_path / "signals"
    start = seed(signals, precedence="signals_first")
    meeting(signals, start)
    owner_voice(signals, "Bob", [0.0, 1.0])
    plan(
        signals,
        ident(start),
        [[0.0, 10.0, 0], [10.0, 20.0, 0], [20.0, 30.0, 0], [30.0, 40.0, 0]],
        [[0.0, 1.0], [0.0, 1.0], [0.0, 1.0], [0.0, 1.0]],
    )
    document = run_pass(signals, monkeypatch)
    # The browser's name wins; the cluster is still in the front matter.
    assert document.count("**Alice:**") == 4
    assert "**Bob:**" not in document

    prints = tmp_path / "prints"
    start = seed(prints, precedence="voiceprint_first")
    meeting(prints, start)
    owner_voice(prints, "Bob", [0.0, 1.0])
    plan(
        prints,
        ident(start),
        [[0.0, 10.0, 0], [10.0, 20.0, 0], [20.0, 30.0, 0], [30.0, 40.0, 0]],
        # The harvest of browser samples takes vectors too; keep the cluster
        # on the print, not on the fallback [1, 1] (cosine 0.71 < gate 0.8).
        [[0.0, 1.0]] * 8,
    )
    document = run_pass(prints, monkeypatch)
    # The print names the voice, so the browser's name does not.
    assert document.count("**Bob:**") == 4
    assert "**Alice:**" not in document
    meta = parse_front_matter(document)
    assert meta.diarization is not None
    assert meta.diarization["c0"].source == "owner"


def test_a_failing_child_publishes_with_fallbacks_and_a_warning(tmp_path, monkeypatch):
    root = tmp_path / "root"
    seed(root, recorder=True)  # no plan: the child exits non-zero

    document = run_pass(root, monkeypatch)

    assert "**Room:**" in document
    assert "diarization" not in document
    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert [fault["code"] for fault in faults] == ["diarization-unavailable"]
    assert "failed" in faults[0]["message"]
    record = streams.read_day(
        streams.day_path(root / "state/interactions", clock.utc_now().date())
    )[0]
    assert record["outcome"] == "ok"


def test_a_people_reference_names_the_voice_of_a_later_interaction(
    tmp_path, monkeypatch
):
    root = tmp_path / "root"
    start = seed(root, recorder=True)
    plan(
        root,
        ident(start),
        [[0.0, 10.0, 0], [10.0, 20.0, 0], [20.0, 30.0, 0], [30.0, 40.0, 0]],
        [[1.0, 0.0], [1.0, 0.0], [1.0, 0.0], [1.0, 0.0]],
    )
    first = run_pass(root, monkeypatch)
    assert "**Speaker 1:**" in first

    # The owner names that voice in the vault, then a later talk comes in.
    (root / "config/people.yaml").write_text(
        "- name: Alice Example\n  voices:\n"
        f"    - host: test-host\n      interaction: {ident(start)}\n"
        "      cluster: c0\n"
    )
    later = start + timedelta(minutes=30)
    seed(root, recorder=True, start=later)
    plan(
        root,
        ident(later),
        [[0.0, 10.0, 0], [10.0, 20.0, 0], [20.0, 30.0, 0], [30.0, 40.0, 0]],
        [[0.98, 0.2], [0.98, 0.2], [0.98, 0.2], [0.98, 0.2]],
    )
    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(root))
    monkeypatch.setenv("PATH", f"{FAKE_BIN}:{os.environ['PATH']}")
    result = CliRunner().invoke(app, ["run", "interactions", "--once"])
    assert result.exit_code == 0, result.output

    documents = sorted((root / "state/documents/interactions").glob("*.md"))
    assert len(documents) == 2
    second = documents[1].read_text()
    assert "**Alice Example:**" in second
    meta = parse_front_matter(second)
    assert meta.diarization is not None
    assert meta.diarization["c0"].name == "Alice Example"
    assert meta.diarization["c0"].source == "vault"
