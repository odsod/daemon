"""The diarize and voices commands, and people.yaml in ``config check``."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
from typer.testing import CliRunner

from odsod_daemon.cli import app
from odsod_daemon.components.diarization import models, voices
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.tests.helpers import (
    HOST,
    START,
    stamp,
)
from odsod_daemon.lib import streams

EMBEDDING = models.embedding_id(DiarizationConfig())


def invoke(*args: str):
    return CliRunner().invoke(app, list(args))


def write_sample(
    root: Path, name: str, source: str = "owner", seconds: float = 10.0
) -> None:
    streams.append(
        streams.day_path(root / "state/voices", START.date()),
        {
            "ts": stamp(),
            "kind": "sample",
            "name": name,
            "source": source,
            "host": HOST,
            "start": stamp(),
            "end": stamp(seconds),
            "duration_s": seconds,
            "setup": EMBEDDING,
            "embedding_b64": voices.encode(np.array([1.0, 0.0])),
            "input": f"{name}-{source}-{seconds}",
        },
    )


def test_voices_list_counts_the_samples_of_each_source(root):
    write_sample(root, "Alice")
    write_sample(root, "Alice", seconds=5)
    write_sample(root, "Alice", source="signal", seconds=3)
    write_sample(root, "Bob", seconds=7)

    result = invoke("voices", "list")
    assert result.exit_code == 0, result.output
    assert "Alice: 2 owner samples (15 s), 1 signal samples (3 s)" in result.output
    assert "Bob: 1 owner samples (7 s), 0 signal samples (0 s)" in result.output

    as_json = invoke("voices", "list", "--json")
    assert json.loads(as_json.output) == {
        "voices": [
            {
                "name": "Alice",
                "owner_samples": 2,
                "owner_s": 15.0,
                "signal_samples": 1,
                "signal_s": 3.0,
            },
            {
                "name": "Bob",
                "owner_samples": 1,
                "owner_s": 7.0,
                "signal_samples": 0,
                "signal_s": 0.0,
            },
        ]
    }


def test_voices_forget_removes_every_sample_of_one_name(root):
    write_sample(root, "Alice")
    write_sample(root, "Alice", source="signal")
    write_sample(root, "Bob")

    result = invoke("voices", "forget", "Alice")
    assert result.exit_code == 0, result.output
    assert "Alice: forgot 2 samples" in result.output
    assert [sample.name for sample in voices.voice_samples()] == ["Bob"]

    again = invoke("voices", "forget", "Alice", "--json")
    assert json.loads(again.output) == {"name": "Alice", "removed": 0}


def test_voices_list_is_empty_without_samples(root):
    result = invoke("voices", "list")
    assert result.exit_code == 0
    assert result.output.strip() == "no voice samples"


def test_diarize_setup_keeps_progress_off_stdout(root, monkeypatch):
    """--json owns stdout; the download chatter goes to stderr."""
    monkeypatch.setattr(
        models,
        "ensure",
        lambda directory, settings, progress: (
            progress("downloading model.tar.bz2") or ["downloaded model.tar.bz2"]
        ),
    )
    monkeypatch.setattr(models, "ready", lambda directory, settings: True)

    result = invoke("diarize", "setup", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "directory": str(root / "state/models/diarization"),
        "ready": True,
        "changes": ["downloaded model.tar.bz2"],
    }
    assert "downloading" not in result.stdout
    assert "downloading" in result.stderr


def test_diarize_setup_check_reports_missing_models(root):
    result = invoke("diarize", "setup", "--check")
    assert result.exit_code == 1
    assert "missing" in result.output

    as_json = invoke("diarize", "setup", "--check", "--json")
    assert json.loads(as_json.output) == {
        "directory": str(root / "state/models/diarization"),
        "ready": False,
        "changes": [],
    }
    assert not (root / "state/models/diarization").exists()


def test_diarize_run_refuses_a_bad_channel(root):
    result = invoke(
        "diarize",
        "run",
        "--host",
        HOST,
        "--id",
        "i1",
        "--channel",
        "dic",
        "--start",
        stamp(),
        "--end",
        stamp(10),
    )
    assert result.exit_code == 2
    assert "bad channel" in result.output


def test_diarize_run_exits_non_zero_on_a_failed_record(root):
    result = invoke(
        "diarize",
        "run",
        "--host",
        HOST,
        "--id",
        "i1",
        "--channel",
        "mic",
        "--start",
        stamp(),
        "--end",
        stamp(10),
        "--json",
    )
    assert result.exit_code == 1
    record = json.loads(result.output)
    assert record["outcome"] == "failed"
    assert record["error"] is not None
    assert record["input"] == "i1" and record["channel"] == "mic"
    assert record["start"] == stamp() and record["end"] == stamp(10)


def test_diarize_run_takes_repeated_owner_aliases(root):
    result = invoke(
        "diarize",
        "run",
        "--host",
        HOST,
        "--id",
        "i1",
        "--channel",
        "mic",
        "--start",
        stamp(),
        "--end",
        stamp(10),
        "--owner",
        "Oscar",
        "--owner-alias",
        "Oscar Tile",
        "--owner-alias",
        "O. S.",
        "--json",
    )
    # No models here, so the run fails, but both flags parsed.
    assert result.exit_code == 1
    assert json.loads(result.stdout)["outcome"] == "failed"


def test_config_check_validates_people_yaml(root):
    good = invoke("config", "check")
    assert good.exit_code == 0, good.output

    (root / "config/people.yaml").write_text("- [\n")
    bad = invoke("config", "check")
    assert bad.exit_code == 1
    assert "people.yaml" in bad.output


def test_config_check_accepts_a_good_people_file(root):
    (root / "config/people.yaml").write_text(
        "- name: Alice Example\n  aliases: [Alice]\n  owner: agents\n"
    )
    result = invoke("config", "check", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"ok": True, "errors": []}
