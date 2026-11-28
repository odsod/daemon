"""The ``calendar`` section: source names and their uniqueness."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from odsod_daemon.components.calendar.config import CalendarConfig, CalendarSource


@pytest.mark.parametrize(
    "name", ["work", "w", "personal-2", "a" * 32, "calendar-2-head"]
)
def test_a_source_name_is_a_lowercase_slug(name: str) -> None:
    assert CalendarSource(name=name).name == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "1work",
        "Work",
        "work_BAD",
        "work\n",
        "work\nmore",
        "work; rm -rf /",
        "work x",
        "a" * 33,
    ],
)
def test_a_bad_source_name_is_rejected(name: str) -> None:
    with pytest.raises(ValidationError):
        CalendarSource(name=name)


def test_source_names_are_unique() -> None:
    with pytest.raises(ValidationError):
        CalendarConfig(
            sources=[
                CalendarSource(name="work"),
                CalendarSource(name="personal"),
                CalendarSource(name="work"),
            ]
        )


def test_defaults() -> None:
    config = CalendarConfig()
    assert config.sources == []
    assert config.poll_s == 300
    assert config.window_back_h == 48
    assert config.window_ahead_h == 24
    assert config.unavailable_s == 3600
