"""Recorder profiles: which files to import and how to read their times.

The DVT2075 writes ``RECORD/<scene>/RECnnn.WAV``. Its FAT times have no
zone: the UTC fields are the recorder's wall time (ADR-0026 "Profiles").
"""

from __future__ import annotations

import os
import subprocess
import wave
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from odsod_daemon.components.recorder.contract import Recording

PAUSE_S = 5.0
FFPROBE_TIMEOUT_S = 30.0


class ProfileError(ValueError):
    """A file that a profile cannot read: keep it and warn."""


def local_zone() -> ZoneInfo:
    name = os.environ.get("TZ")
    if not name:
        name = str(Path("/etc/localtime").resolve()).split("/zoneinfo/")[-1]
    return ZoneInfo(name)


def to_utc(epoch: float, zone: ZoneInfo) -> datetime:
    """Read a FAT timestamp's UTC fields as wall time in ``zone``."""
    return datetime.fromtimestamp(epoch, UTC).replace(tzinfo=zone).astimezone(UTC)


def start_epoch(
    birth: float | None, ctime: float, mtime: float, length: float
) -> float:
    """The recording start from the file times.

    vfat keeps the creation time in ``ctime``, and its value is never after
    ``mtime``. A later ``ctime`` is a metadata change; then the modified time
    minus the length is the best estimate.
    """
    if birth is not None and birth > 0:
        return birth
    if 0 < ctime <= mtime:
        return ctime
    return mtime - length


def is_paused(birth: float | None, ctime: float, mtime: float, length: float) -> bool:
    start = start_epoch(birth, ctime, mtime, length)
    return mtime - (start + length) > PAUSE_S


def length_s(path: Path) -> float:
    if path.suffix.upper() == ".WAV":
        try:
            with wave.open(str(path)) as wav:
                rate = wav.getframerate()
                if rate <= 0:
                    raise ProfileError(f"{path.name}: no sample rate")
                return wav.getnframes() / rate
        except (wave.Error, EOFError) as error:
            raise ProfileError(f"{path.name}: {error}") from error
    if path.suffix.upper() == ".MP3":
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True,
                text=True,
                timeout=FFPROBE_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise ProfileError(f"{path.name}: {error}") from error
        try:
            duration = float(result.stdout.strip())
        except ValueError as error:
            detail = (result.stderr or result.stdout).strip()
            raise ProfileError(f"{path.name}: {detail or 'no duration'}") from error
        if result.returncode != 0 or duration <= 0:
            raise ProfileError(f"{path.name}: ffprobe exit {result.returncode}")
        return duration
    raise ProfileError(f"{path.name}: no profile for this format")


@dataclass(frozen=True)
class Profile:
    name: str
    patterns: tuple[str, ...]

    def paths(self, mount: Path) -> list[Path]:
        found = {
            path
            for pattern in self.patterns
            for path in mount.glob(pattern)
            if path.is_file()
        }
        return sorted(found)

    def recording(
        self, mount: Path, path: Path, from_host: str, zone: ZoneInfo
    ) -> Recording:
        stat = path.stat()
        length = length_s(path)
        birth = getattr(stat, "st_birthtime", None)
        start = start_epoch(birth, stat.st_ctime, stat.st_mtime, length)
        return Recording(
            file=str(path.relative_to(mount)),
            size=stat.st_size,
            created=to_utc(start, zone),
            modified=to_utc(stat.st_mtime, zone),
            start=to_utc(start, zone),
            length_s=length,
            pcm_bytes=0,
            format=path.suffix.lower().lstrip("."),
            paused=is_paused(birth, stat.st_ctime, stat.st_mtime, length),
            from_host=from_host,
        )


PHILIPS = Profile("philips-dvt", ("RECORD/*/REC*.WAV", "RECORD/*/REC*.MP3"))

PROFILES = {PHILIPS.name: PHILIPS}
