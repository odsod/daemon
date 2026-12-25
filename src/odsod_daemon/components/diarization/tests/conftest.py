"""Fixtures for the diarization component tests."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from odsod_daemon.components.diarization.tests.helpers import START, configure
from odsod_daemon.lib import clock


@pytest.fixture
def root(temp_root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A temp base whose config names this host ``test-host``.

    The clock is an hour after ``START``, so its records stay in retention."""
    monkeypatch.setattr(clock, "utc_now", lambda: START + timedelta(hours=1))
    return configure(temp_root)
