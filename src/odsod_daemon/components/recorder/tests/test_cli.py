"""``odsodctl recorder place``: one JSON line and the exit codes."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from odsod_daemon.cli import app
from odsod_daemon.components.recorder.tests.helpers import (
    NAME,
    recording,
    tone,
    utc,
)

RUNNER = CliRunner()


def test_cli_places_and_prints_one_line(root: Path) -> None:
    data = tone(5)
    meta = recording(utc(2026, 11, 30, 21, 0), data).model_dump_json()

    result = RUNNER.invoke(
        app,
        ["recorder", "place", "--name", NAME, "--meta", meta],
        input=data,
    )

    assert result.exit_code == 0, result.output
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {"result": "placed", "reason": None}


def test_cli_exits_one_with_a_json_error_on_a_short_stream(root: Path) -> None:
    data = tone(5)
    meta = recording(utc(2026, 11, 30, 21, 0), data, length_s=10).model_dump_json()

    result = RUNNER.invoke(
        app,
        ["recorder", "place", "--name", NAME, "--meta", meta],
        input=data,
    )

    assert result.exit_code == 1
    payload = json.loads(result.stdout.strip())
    assert payload["result"] == "error"
    assert payload["reason"]
    assert json.loads(result.stderr.strip()) == payload
