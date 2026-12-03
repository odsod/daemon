"""Recorder profiles: which files to import and how to read their times.

The DVT2075 writes ``RECORD/<scene>/RECnnn.WAV``. Its FAT times have no
zone: the UTC fields are the recorder's wall time (ADR-0026 "Profiles").
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import wave
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from odsod_daemon.components.recorder.contract import Recording

# The DVT2075 closes a file up to 6 s after its last sample, with no pause
# (FAT modified times have 2 s steps). A shorter pause moves audio by less
# than this, which no reader notices.
PAUSE_S = 10.0
FFPROBE_TIMEOUT_S = 30.0
AT_FDCWD = -100
STATX_BTIME = 0x800


class _Timestamp(ctypes.Structure):
    _fields_ = [
        ("tv_sec", ctypes.c_int64),
        ("tv_nsec", ctypes.c_uint32),
        ("reserved", ctypes.c_int32),
    ]


class _Statx(ctypes.Structure):
    """The prefix of ``struct statx`` that holds ``stx_btime``.

    The kernel wants a 256-byte buffer; the unnamed spare tail keeps the
    size and the offsets through ``stx_mnt_id`` right.
    """

    _fields_ = [
        ("stx_mask", ctypes.c_uint32),
        ("stx_blksize", ctypes.c_uint32),
        ("stx_attributes", ctypes.c_uint64),
        ("stx_nlink", ctypes.c_uint32),
        ("stx_uid", ctypes.c_uint32),
        ("stx_gid", ctypes.c_uint32),
        ("stx_mode", ctypes.c_uint16),
        ("spare0", ctypes.c_uint16 * 1),
        ("stx_ino", ctypes.c_uint64),
        ("stx_size", ctypes.c_uint64),
        ("stx_blocks", ctypes.c_uint64),
        ("stx_attributes_mask", ctypes.c_uint64),
        ("stx_atime", _Timestamp),
        ("stx_btime", _Timestamp),
        ("stx_ctime", _Timestamp),
        ("stx_mtime", _Timestamp),
        ("stx_rdev_major", ctypes.c_uint32),
        ("stx_rdev_minor", ctypes.c_uint32),
        ("stx_dev_major", ctypes.c_uint32),
        ("stx_dev_minor", ctypes.c_uint32),
        ("stx_mnt_id", ctypes.c_uint64),
        ("spare", ctypes.c_uint8 * 104),
    ]


def _statx_function() -> Any:
    try:
        function = cast(Any, ctypes.CDLL(None, use_errno=True).statx)
    except AttributeError, OSError:
        return None
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(_Statx),
    ]
    function.restype = ctypes.c_int
    return function


_STATX = _statx_function()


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


def birth_time(path: Path) -> float | None:
    """The file's creation time from ``statx``, or None when it has none.

    Linux 3.14 has no ``st_birthtime``; on vfat ``st_ctime`` is the change
    time, not the FAT creation time, so only ``STATX_BTIME`` is right.
    """
    if _STATX is None:
        return None
    info = _Statx()
    if _STATX(AT_FDCWD, os.fsencode(path), 0, STATX_BTIME, ctypes.byref(info)) != 0:
        return None
    if not info.stx_mask & STATX_BTIME:
        return None
    born = info.stx_btime.tv_sec + info.stx_btime.tv_nsec / 1_000_000_000
    return born if born > 0 else None


def start_epoch(birth: float | None, mtime: float, length: float) -> float:
    """The recording start: the birth time, else modified minus the length."""
    if birth is not None and birth > 0:
        return birth
    return mtime - length


def is_paused(birth: float | None, mtime: float, length: float) -> bool:
    """Only a known birth time can show a pause before the audio starts."""
    if birth is None or birth <= 0:
        return False
    return mtime - (birth + length) > PAUSE_S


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
        birth = birth_time(path)
        start = start_epoch(birth, stat.st_mtime, length)
        return Recording(
            file=str(path.relative_to(mount)),
            size=stat.st_size,
            created=to_utc(start, zone),
            modified=to_utc(stat.st_mtime, zone),
            start=to_utc(start, zone),
            length_s=length,
            pcm_bytes=0,
            format=path.suffix.lower().lstrip("."),
            paused=is_paused(birth, stat.st_mtime, length),
            from_host=from_host,
        )


PHILIPS = Profile("philips-dvt", ("RECORD/*/REC*.WAV", "RECORD/*/REC*.MP3"))

PROFILES = {PHILIPS.name: PHILIPS}
