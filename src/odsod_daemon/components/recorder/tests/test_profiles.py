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
    "birth,ctime,mtime,length,expected",
    [
        (BIRTH, BIRTH + 1, BIRTH + 2, 1, BIRTH),
        (None, BIRTH, BIRTH + 60, 60, BIRTH),
        (None, BIRTH + 100, BIRTH + 60, 60, BIRTH),
        (0, BIRTH + 100, BIRTH + 60, 60, BIRTH),
    ],
)
def test_start_uses_birth_then_ctime_then_mtime(birth, ctime, mtime, length, expected):
    assert profiles.start_epoch(birth, ctime, mtime, length) == expected


@pytest.mark.parametrize(
    "mtime,expected", [(BIRTH + 65, False), (BIRTH + 65.1, True), (BIRTH + 120, True)]
)
def test_paused_is_more_than_five_seconds_after_the_start_and_length(mtime, expected):
    assert profiles.is_paused(BIRTH, BIRTH + 1, mtime, 60) is expected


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
