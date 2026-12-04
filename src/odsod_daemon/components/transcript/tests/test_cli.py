import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from odsod_daemon.cli import app
from odsod_daemon.components.transcript import lines
from odsod_daemon.components.transcript.config import TranscriptConfig
from odsod_daemon.components.transcript.contract import (
    EventLine,
    format_text,
    parse_file,
)
from odsod_daemon.components.transcript.tests.conftest import append
from odsod_daemon.components.transcript.tests.test_core import RECORDS, ZONE
from odsod_daemon.components.transcript.writer import Writer
from odsod_daemon.lib import clock


def test_read_text_and_json(transcript_root, monkeypatch):
    now = clock.parse_iso("2026-11-23T12:10:00Z")
    monkeypatch.setattr(clock, "utc_now", lambda: now)
    append(transcript_root, "text", RECORDS[2])
    writer = Writer(TranscriptConfig())
    writer.flush(now)
    original = writer.path(now.date()).read_bytes()
    expected = "\n".join(format_text(line) for line in parse_file(original.decode()))
    result = CliRunner().invoke(app, ["transcript"])
    assert result.exit_code == 0 and result.output == expected + "\n"
    result = CliRunner().invoke(app, ["transcript", "--day", "2026-11-23", "--json"])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert (
        body["day"] == "2026-11-23"
        and body["host"] == "test-host"
        and not body["finished"]
    )
    assert body["lines"][0] == {
        "kind": "line",
        "id": "dic-first",
        "tag": "dic",
        "start": "2026-11-23T13:01:00.000+01:00",
        "end": "2026-11-23T13:01:04.000+01:00",
        "text": "Why does this work?",
        "lang": None,
    }
    assert writer.path(now.date()).read_bytes() == original


def test_missing_day_and_invalid_day(transcript_root):
    runner = CliRunner()
    result = runner.invoke(app, ["transcript", "--day", "2020-01-01", "--json"])
    assert result.exit_code == 0 and json.loads(result.output)["lines"] == []
    assert runner.invoke(app, ["transcript", "--day", "bad"]).exit_code == 2


def test_note_pin_while_pipeline_down(transcript_root):
    runner = CliRunner()
    assert runner.invoke(app, ["note", "My note"]).exit_code == 0
    assert runner.invoke(app, ["pin"]).exit_code == 0
    writer = Writer(TranscriptConfig())
    writer.flush()
    records = json.loads(runner.invoke(app, ["transcript", "--json"]).output)["lines"]
    assert [r["tag"] for r in records] == ["nfo", "pin"]


def write_day(indexes):
    writer = Writer(TranscriptConfig())
    for index in indexes:
        line = lines.from_record(RECORDS[index], ZONE)
        assert line is not None
        writer.append(line)
    return writer


@pytest.mark.parametrize(
    "options,expected",
    [
        ([], ["sys-first", "dic-first"]),
        (["--from", "13:01"], ["dic-first"]),
        (["--from", "13:00:01"], ["dic-first"]),
        (["--to", "13:01"], ["sys-first"]),
        (["--to", "13:01:01"], ["sys-first", "dic-first"]),
        (["--from", "13:00", "--to", "13:01"], ["sys-first"]),
    ],
)
def test_slice_bounds_are_local_start_times(transcript_root, options, expected):
    """ADR-0029: a line is in the slice when `from <= start < to`; either
    bound can be left out."""
    write_day((0, 2))
    result = CliRunner().invoke(
        app, ["transcript", "--day", "2026-11-23", "--json", *options]
    )
    assert result.exit_code == 0, result.output
    assert [line["id"] for line in json.loads(result.output)["lines"]] == expected


def test_out_of_order_arrival_is_sorted_by_start(transcript_root):
    write_day((2, 0))
    result = CliRunner().invoke(app, ["transcript", "--day", "2026-11-23", "--json"])
    assert [line["id"] for line in json.loads(result.output)["lines"]] == [
        "sys-first",
        "dic-first",
    ]


def note(key: str, start: str) -> EventLine:
    return EventLine(id=key, start=start, text="x", tag="nfo")


def ids(result) -> list[str]:
    assert result.exit_code == 0, result.output
    return [line["id"] for line in json.loads(result.output)["lines"]]


@pytest.mark.parametrize(
    "options,expected",
    [
        (["--from", "02:30", "--to", "03:30"], ["after"]),
        (["--to", "02:30"], ["before"]),
    ],
)
def test_spring_forward_slice_uses_wall_clock(transcript_root, options, expected):
    """02:00..02:59 does not exist on 2026-03-29; a fixed instant would put
    both bounds at the pre-transition offset and drop or keep the wrong line."""
    writer = Writer(TranscriptConfig())
    writer.append(note("before", "2026-03-29T01:30:00.000+01:00"))
    writer.append(note("after", "2026-03-29T03:05:00.000+02:00"))
    result = CliRunner().invoke(
        app, ["transcript", "--day", "2026-03-29", "--json", *options]
    )
    assert ids(result) == expected


def test_fall_back_slice_keeps_both_passes(transcript_root):
    """02:15 happens twice on 2026-10-25; a fold=0 bound drops the second."""
    writer = Writer(TranscriptConfig())
    writer.append(note("first", "2026-10-25T02:15:00.000+02:00"))
    writer.append(note("second", "2026-10-25T02:15:00.000+01:00"))
    result = CliRunner().invoke(
        app,
        [
            "transcript",
            "--day",
            "2026-10-25",
            "--from",
            "02:00",
            "--to",
            "02:30",
            "--json",
        ],
    )
    assert ids(result) == ["first", "second"]


def test_satellite_validates_and_quotes_before_ssh(transcript_root, monkeypatch):
    (transcript_root / "config/config.json").write_text(
        json.dumps(
            {
                "common": {
                    "host": "laptop",
                    "role": "satellite",
                    "base": "desktop",
                    "inference": {
                        "whisper_url": "http://localhost:8178",
                        "llama_url": "http://localhost:8179",
                    },
                }
            }
        )
    )
    calls = []

    def run(command, check=False):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("odsod_daemon.components.transcript.cli.subprocess.run", run)
    runner = CliRunner()
    assert runner.invoke(app, ["transcript", "--from", ""]).exit_code == 2
    assert runner.invoke(app, ["transcript", "--day", "bad"]).exit_code == 2
    assert calls == []


@pytest.mark.parametrize("option,value", [("--from", "bad"), ("--to", "25:00")])
def test_invalid_bound(transcript_root, option, value):
    result = CliRunner().invoke(app, ["transcript", option, value])
    assert result.exit_code == 2


def test_satellite_forwards_the_slice(transcript_root, monkeypatch):
    (transcript_root / "config/config.json").write_text(
        json.dumps(
            {
                "common": {
                    "host": "laptop",
                    "role": "satellite",
                    "base": "desktop",
                    "inference": {
                        "whisper_url": "http://localhost:8178",
                        "llama_url": "http://localhost:8179",
                    },
                }
            }
        )
    )
    calls = []

    def run(command, check=False):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("odsod_daemon.components.transcript.cli.subprocess.run", run)
    result = CliRunner().invoke(
        app, ["transcript", "--from", "10:15", "--to", "10:40", "--json"]
    )
    assert result.exit_code == 0, result.output
    assert calls == [
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "desktop",
            "--",
            "odsodctl",
            "transcript",
            "--host",
            "laptop",
            "--from",
            "10:15",
            "--to",
            "10:40",
            "--json",
        ]
    ]
