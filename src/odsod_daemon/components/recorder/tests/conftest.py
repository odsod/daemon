"""Fixtures for the recorder place tests: a temp root and a fixed clock."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from odsod_daemon.components.recorder.tests.helpers import NOW
from odsod_daemon.lib import clock


@pytest.fixture
def root(temp_root: Path) -> Path:
    common = {
        "inference": {
            "whisper_url": "http://127.0.0.1:8178/v1/audio/transcriptions",
            "llama_url": "http://127.0.0.1:8179/v1/chat/completions",
        },
        "retention_days": 14,
        "host": "desktop",
    }
    (temp_root / "config/config.json").write_text(json.dumps({"common": common}))
    return temp_root


@pytest.fixture(autouse=True)
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clock, "utc_now", lambda: NOW)
