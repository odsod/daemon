"""Profile tables: birth time to UTC, paused, and a real WAV file."""

from __future__ import annotations

import os
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from odsod_daemon.components.recorder import profiles
from odsod_daemon.components.recorder.tests.helpers import NAME, NOW
from odsod_daemon.lib import clock

STOCKHOLM = ZoneInfo("Europe/Stockholm")
BIRTH = datetime(2026, 11, 30, 18, 43, 54, tzinfo=UTC).timestamp()


@pytest.mark.parametrize(
    "zone,expected",
    [
        (ZoneInfo("UTC"), datetime(2026, 11, 30, 18, 43, 54, tzinfo=UTC)),
        (STOCKHOLM, datetime(2026, 11, 30, 17, 43, 54, tzinfo=UTC)),
        (ZoneInfo("America/New_York"), datetime(2026, 11, 30, 23, 43, 54, tzinfo=UTC)),
    ],
)
def test_birth_time_is_wall_time_in_the_local_zone(zone, expected):
    """The FAT fields are wall time; the zone gives the true UTC instant."""
    assert profiles.to_utc(BIRTH, zone) == expected


@pytest.mark.parametrize(
    "birth,mtime,length,expected",
    [
        (BIRTH, BIRTH + 1, 1, BIRTH),
        (None, BIRTH + 60, 60, BIRTH),
        (0, BIRTH + 60, 60, BIRTH),
    ],
)
def test_start_uses_birth_else_modified_minus_length(birth, mtime, length, expected):
    assert profiles.start_epoch(birth, mtime, length) == expected


@pytest.mark.parametrize(
    "birth,mtime,length,expected",
    [
        (BIRTH, BIRTH + 66, 60, False),
        (BIRTH, BIRTH + 70, 60, False),
        (BIRTH, BIRTH + 70.1, 60, True),
        (BIRTH, BIRTH + 120, 60, True),
        (None, BIRTH + 1000, 60, False),
        (0, BIRTH + 1000, 60, False),
    ],
)
def test_paused_needs_a_known_birth_time(birth, mtime, length, expected):
    assert profiles.is_paused(birth, mtime, length) is expected


def test_birth_time_of_a_new_file(tmp_path: Path) -> None:
    path = tmp_path / "new"
    path.write_bytes(b"")
    born = profiles.birth_time(path)
    if born is None:
        pytest.skip("the test filesystem reports no birth time")
    assert abs(born - clock.wall()) < 5
    assert profiles.birth_time(tmp_path / "missing") is None


def make_wav(path: Path, seconds: float = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rate = 48_000
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x01\x00\x02\x00" * round(rate * seconds))


def test_profile_reads_the_wav_length_and_the_mtime_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "UTC")
    mount = tmp_path / "mount"
    path = mount / "RECORD/Personal/REC001.WAV"
    make_wav(path, 2)
    start = NOW - timedelta(hours=1)
    modified = start + timedelta(seconds=2)
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    monkeypatch.setattr(profiles, "birth_time", lambda value: None)

    profile = profiles.PROFILES["philips-dvt"]
    [found] = profile.paths(mount)
    assert found == path
    recording = profile.recording(mount, found, NAME, profiles.local_zone())
    assert recording.file == "RECORD/Personal/REC001.WAV"
    assert recording.size == path.stat().st_size
    assert recording.start == start
    assert recording.length_s == pytest.approx(2)
    assert recording.format == "wav"
    assert recording.paused is False
    assert recording.from_host == NAME


def test_profile_ignores_lower_case_names(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    make_wav(mount / "RECORD/Personal/rec001.WAV", 1)
    assert profiles.PROFILES["philips-dvt"].paths(mount) == []


def test_ffprobe_timeout_is_a_profile_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    mp3 = tmp_path / "REC001.MP3"
    mp3.write_bytes(b"\xff\xfb" * 100)

    def slow(*args: object, **kwargs: object) -> object:
        raise subprocess.TimeoutExpired(cmd="ffprobe", timeout=30.0)

    monkeypatch.setattr(profiles.subprocess, "run", slow)
    with pytest.raises(profiles.ProfileError):
        profiles.length_s(mp3)


def test_profile_uses_the_birth_time_not_the_change_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "UTC")
    mount = tmp_path / "mount"
    path = mount / "RECORD/Personal/REC001.WAV"
    make_wav(path, 2)
    birth = NOW - timedelta(hours=3)
    modified = birth + timedelta(seconds=2)
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    monkeypatch.setattr(profiles, "birth_time", lambda value: birth.timestamp())

    recording = profiles.PHILIPS.recording(mount, path, NAME, profiles.local_zone())

    assert recording.start == birth
    assert recording.created == birth
    assert recording.paused is False
