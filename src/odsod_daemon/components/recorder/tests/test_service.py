"""One recorder run: mount, place, delete, eject, and the failure paths."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from odsod_daemon.components.recorder import service
from odsod_daemon.components.recorder.config import Device, RecorderConfig
from odsod_daemon.components.recorder.contract import PlaceResult, Recording
from odsod_daemon.components.recorder.tests.helpers import NAME, NOW
from odsod_daemon.components.recorder.tests.test_profiles import make_wav
from odsod_daemon.components.recorder.udisks import Candidate
from odsod_daemon.lib import clock, paths, streams

SERIAL = "CA4512482ADF0FEEEE"
BIN = Path(__file__).parents[5] / "tests/bin"


class FakeUdisks:
    """A fake bus: a fixed candidate list and a mount path the test owns."""

    def __init__(self, mount: Path, serial: str = SERIAL) -> None:
        self.mount_point = mount
        self.current = [Candidate(serial, "/block", "/drive", mount)]
        self.mounts: list[Candidate] = []
        self.unmounts: list[Candidate] = []
        self.offs: list[Candidate] = []
        self.closed = False
        self.mount_error: Exception | None = None
        self.event = asyncio.Event()

    async def candidates(self) -> list[Candidate]:
        return list(self.current)

    async def changed(self) -> None:
        await self.event.wait()
        self.event.clear()

    async def mount(self, candidate: Candidate) -> Path:
        self.mounts.append(candidate)
        if self.mount_error is not None:
            raise self.mount_error
        return self.mount_point

    async def unmount(self, candidate: Candidate) -> None:
        self.unmounts.append(candidate)

    async def power_off(self, candidate: Candidate) -> None:
        self.offs.append(candidate)

    async def close(self) -> None:
        self.closed = True


def configure(
    root: Path, *, role: str = "base", serial: str = SERIAL, device_name: str = NAME
) -> None:
    common = {
        "host": "test-host",
        "role": role,
        "retention_days": 14,
        "inference": {
            "whisper_url": "http://127.0.0.1:8178/v1/audio/transcriptions",
            "llama_url": "http://127.0.0.1:8179/v1/chat/completions",
        },
    }
    if role == "satellite":
        common["base"] = "desktop"
    devices = [{"name": device_name, "serial": serial, "profile": "philips-dvt"}]
    (root / "config/config.json").write_text(
        json.dumps({"common": common, "recorder": {"devices": devices}})
    )


def settings(serial: str = SERIAL) -> RecorderConfig:
    return RecorderConfig(
        devices=[Device(name=NAME, serial=serial, profile="philips-dvt")]
    )


def put(mount: Path, start: datetime, name: str = "REC001.WAV") -> Path:
    path = mount / "RECORD/Personal" / name
    make_wav(path, 2)
    modified = start + timedelta(seconds=2)
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    return path


def host(root: Path) -> Path:
    return root / "state/hosts" / NAME


def records(root: Path, stream: str) -> list[dict]:
    return [
        record
        for file in sorted((host(root) / stream).glob("*.jsonl"))
        for record in streams.read_day(file)
    ]


async def test_an_unknown_serial_is_never_mounted(root: Path, tmp_path: Path) -> None:
    """AC-6: a disk that is not set up is not mounted and its files are not read."""
    configure(root)
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount, serial="NOT-A-SET-UP-RECORDER")
    messages: list[str] = []

    async def notify(message: str) -> None:
        messages.append(message)

    await service.run(settings(), once=True, udisks=fake, notify=notify)

    assert fake.mounts == []
    assert path.exists()
    assert not host(root).exists()
    assert messages == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_the_base_places_deletes_and_ejects(root: Path, tmp_path: Path) -> None:
    configure(root)
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount)
    messages: list[str] = []

    async def notify(message: str) -> None:
        messages.append(message)

    (root / "run/health").mkdir(parents=True)
    (root / "run/health/pipeline.json").write_text(
        json.dumps(
            {
                "service": "pipeline",
                "ts": clock.iso(NOW),
                "faults": [
                    {
                        "code": "recorder-clock",
                        "key": f"{NAME}:OLD.WAV",
                        "since": clock.iso(NOW),
                        "message": "gone",
                    }
                ],
            }
        )
    )

    await service.run(settings(), once=True, udisks=fake, notify=notify)

    assert fake.mounts and fake.unmounts and fake.offs
    assert fake.closed
    assert json.loads((root / "run/health/pipeline.json").read_text())["faults"] == []
    assert not path.exists()
    assert list((host(root) / "audio/mic").glob("*.pcm"))
    assert [record["kind"] for record in records(root, "events/recorder")] == [
        "imported"
    ]
    assert messages == ["Recorder: placed 1 recordings (0 h 0 min). Safe to unplug."]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_a_skipped_recording_is_kept_and_warned(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(root)
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount)

    async def skip(name: str, meta: Recording, stream: object) -> PlaceResult:
        return PlaceResult(result="skipped", reason="future")

    monkeypatch.setattr(service, "place", skip)
    await service.run(settings(), once=True, udisks=fake, notify=noop)

    assert path.exists()
    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert [(fault["code"], fault["key"]) for fault in faults] == [
        ("recorder-clock", f"{NAME}:RECORD/Personal/REC001.WAV")
    ]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_a_place_error_keeps_the_file(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: a failed place deletes nothing."""
    configure(root)
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount)

    async def fail(name: str, meta: Recording, stream: object) -> object:
        raise OSError("No space left on device")

    monkeypatch.setattr(service, "place", fail)
    await service.run(settings(), once=True, udisks=fake, notify=noop)

    assert path.exists()
    assert not (host(root) / "audio").exists()
    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert [(fault["code"], fault["fix"]) for fault in faults] == [
        ("recorder-disk", None)
    ]
    assert fake.unmounts and fake.offs


async def test_an_ffmpeg_error_keeps_the_file_and_goes_on(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(root)
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount)

    async def broken(source: Path) -> asyncio.subprocess.Process:
        process = await asyncio.create_subprocess_exec(
            "sh",
            "-c",
            "exit 1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        return process

    monkeypatch.setattr(service, "ffmpeg", broken)
    await service.run(settings(), once=True, udisks=fake, notify=noop)

    assert path.exists()
    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert [fault["code"] for fault in faults] == ["recorder-file"]


async def test_a_denied_mount_sets_the_fault(root: Path, tmp_path: Path) -> None:
    configure(root)
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount)
    fake.mount_error = OSError("not authorized")
    messages: list[str] = []

    async def notify(message: str) -> None:
        messages.append(message)

    await service.run(settings(), once=True, udisks=fake, notify=notify)

    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert [(fault["code"], fault["fix"]) for fault in faults] == [
        ("recorder-mount", "run sudo odsodctl install --system")
    ]
    assert path.exists()
    assert fake.unmounts == [] and messages == []


def test_remote_command_quotes_the_remote_arguments(root: Path) -> None:
    meta = Recording(
        file="RECORD/Personal/REC001.WAV",
        size=10,
        created=NOW,
        modified=NOW,
        start=NOW,
        length_s=1,
        format="wav",
        from_host="test-host",
    )
    command = service.remote_command(
        paths.roots(),
        "desktop",
        Device(name=NAME, serial=SERIAL, profile="philips-dvt"),
        meta,
    )
    assert command[0] == "ssh"
    assert "BatchMode=yes" in command
    assert command[-2] == "desktop"
    assert shlex.split(command[-1]) == [
        "odsodctl",
        "recorder",
        "place",
        "--name",
        NAME,
        "--meta",
        meta.model_dump_json(),
    ]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_an_unreachable_base_keeps_the_files(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(root, role="satellite")
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount)
    home = tmp_path / "remote"
    home.mkdir()
    monkeypatch.setenv("FAKE_SSH_HOME", str(home))
    monkeypatch.setenv("FAKE_SSH_DOWN", "1")
    monkeypatch.setenv("PATH", f"{BIN}{os.pathsep}{os.environ['PATH']}")
    messages: list[str] = []

    async def notify(message: str) -> None:
        messages.append(message)

    await service.run(settings(), once=True, udisks=fake, notify=notify)

    assert path.exists()
    assert not host(root).exists()
    assert fake.unmounts and fake.offs
    assert messages == ["Recorder: base not reachable. Recordings kept."]


async def noop(message: str) -> None:
    return None
