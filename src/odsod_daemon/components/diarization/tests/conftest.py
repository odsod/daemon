"""Fixtures for the diarization component tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from odsod_daemon.components.diarization.tests.helpers import configure


@pytest.fixture
def root(temp_root: Path) -> Path:
    """A temp base whose config names this host ``test-host``."""
    return configure(temp_root)
