import json

import pytest
from typer.testing import CliRunner

from odsod_daemon.cli import app
from odsod_daemon.components.health.contract import (
    Backlog,
    DictationState,
    RecorderState,
    StatusReport,
)
from odsod_daemon.components.status.render import render


@pytest.mark.parametrize(
    "state,exit_code", [("running", 0), ("warning", 1), ("error", 2), ("unknown", 3)]
)
def test_status_exit_codes(fake_control, monkeypatch, state, exit_code):
    async def report():
        return StatusReport(
            state=state,
            exit_code=exit_code,
            backlog=Backlog(count=2, seconds=12),
            mode="idle",
            dictation=DictationState(available=False, reason="session-down"),
            ts="now",
        )

    monkeypatch.setattr("odsod_daemon.components.status.cli.report", report)
    result = CliRunner().invoke(app, ["status", "--json"])
    assert result.exit_code == exit_code
    data = json.loads(result.stdout)
    assert data["state"] == state
    text = CliRunner().invoke(app, ["status"]).stdout
    assert state in text
    assert "12 seconds" in text
    assert "session-down" in text
    assert data["ts"] in text


def test_status_unknown_on_unavailable_manager(fake_control, monkeypatch):
    async def broken():
        raise RuntimeError("manager unavailable")

    monkeypatch.setattr("odsod_daemon.components.status.cli.report", broken)
    result = CliRunner().invoke(app, ["status", "--json"])
    assert result.exit_code == 3
    assert json.loads(result.stdout)["state"] == "unknown"
    assert "manager unavailable" in result.stdout


def test_calendar_line_lists_each_source() -> None:
    report = StatusReport(
        state="warning",
        exit_code=1,
        backlog=Backlog(count=0, seconds=0),
        mode="idle",
        dictation=DictationState(available=True, reason="connected"),
        ts="now",
        calendar={"work": "ok", "personal": "locked"},
    )
    assert "calendar: work ok, personal locked" in render(report)


def test_no_calendar_line_without_sources() -> None:
    report = StatusReport(
        state="running",
        exit_code=0,
        backlog=Backlog(count=0, seconds=0),
        mode="idle",
        dictation=DictationState(available=True, reason="connected"),
        ts="now",
    )
    assert "calendar:" not in render(report)


def test_recorder_lines_list_each_last_import_and_waiting_audio() -> None:
    report = StatusReport(
        state="running",
        exit_code=0,
        backlog=Backlog(count=0, seconds=0),
        mode="idle",
        dictation=DictationState(available=True, reason="connected"),
        ts="now",
        recorders={
            "odsod-voicetracer": RecorderState(
                last_import="2026-11-30T22:00:00.000Z", waiting=12, seconds=240
            ),
            "old-recorder": RecorderState(),
        },
    )
    text = render(report)
    assert (
        "recorder odsod-voicetracer: last import 2026-11-30T22:00:00.000Z, "
        "12 utterances (4 min) waiting" in text
    )
    assert (
        "recorder old-recorder: last import none, 0 utterances (0 min) waiting" in text
    )


def test_status_json_lists_recorders(fake_control, monkeypatch) -> None:
    async def report():
        return StatusReport(
            state="running",
            exit_code=0,
            backlog=Backlog(count=0, seconds=0),
            mode="idle",
            dictation=DictationState(available=True, reason="connected"),
            ts="now",
            recorders={
                "odsod-voicetracer": RecorderState(
                    last_import="2026-11-30T22:00:00.000Z", waiting=12, seconds=240
                )
            },
        )

    monkeypatch.setattr("odsod_daemon.components.status.cli.report", report)
    result = CliRunner().invoke(app, ["status", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["recorders"] == {
        "odsod-voicetracer": {
            "last_import": "2026-11-30T22:00:00.000Z",
            "waiting": 12,
            "seconds": 240.0,
        }
    }
    text = CliRunner().invoke(app, ["status"]).stdout
    assert (
        "recorder odsod-voicetracer: last import 2026-11-30T22:00:00.000Z, "
        "12 utterances (4 min) waiting" in text
    )
