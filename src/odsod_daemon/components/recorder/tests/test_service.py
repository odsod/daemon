"""One recorder run: mount, place, delete, eject, and the failure paths."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from odsod_daemon.components.recorder import profiles, service
from odsod_daemon.components.recorder.config import Device, RecorderConfig
from odsod_daemon.components.recorder.contract import PlaceResult, Recording
from odsod_daemon.components.recorder.tests.helpers import NAME, NOW
from odsod_daemon.components.recorder.tests.test_profiles import make_wav
from odsod_daemon.components.recorder.udisks import Candidate
from odsod_daemon.lib import clock, paths, streams

SERIAL = "CA4512482ADF0FEEEE"
BIN = Path(__file__).parents[5] / "tests/bin"


@pytest.fixture(autouse=True)
def no_birth_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """These fixtures set the modified time; the real birth time is now."""
    monkeypatch.setattr(profiles, "birth_time", lambda path: None)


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
    assert messages == [
        "Recorder: sending 1 recording (0 h 0 min) to the base",
        "Recorder: sent 1 recording. Safe to unplug.",
    ]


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


async def test_a_failed_conversion_commits_nothing(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR Run step 1: a nonzero ffmpeg leaves no imported record behind."""
    configure(root)
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount)

    async def broken(source: Path, destination: Path) -> asyncio.subprocess.Process:
        destination.write_bytes(bytes(32_000))
        return await asyncio.create_subprocess_exec(
            "sh",
            "-c",
            "echo 'I/O error' >&2; exit 1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    monkeypatch.setattr(service, "convert", broken)
    await service.run(settings(), once=True, udisks=fake, notify=noop)

    assert path.exists()
    assert not (host(root) / "events/recorder").joinpath("*.jsonl").exists()
    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert [fault["code"] for fault in faults] == ["recorder-file"]
    assert not list((root / "state/tmp/recorder").glob("*.pcm"))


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
        pcm_bytes=10,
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
    assert messages == [
        "Recorder: sending 1 recording (0 h 0 min) to the base",
        "Recorder: base not reachable. Recordings kept.",
    ]


async def noop(message: str) -> None:
    return None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_the_remote_error_reason_sets_the_disk_fault(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A satellite's ENOSPC reason arrives on stdout, not stderr."""
    configure(root, role="satellite")
    mount = tmp_path / "mount"
    path = put(mount, NOW - timedelta(hours=1))
    fake = FakeUdisks(mount)
    script = (
        "import json, sys; sys.stdin.buffer.read(); "
        "print(json.dumps({'result': 'error', 'reason': "
        "'[Errno 28] No space left on device'})); sys.exit(1)"
    )
    monkeypatch.setattr(
        service, "remote_command", lambda *args: [sys.executable, "-c", script]
    )

    await service.run(settings(), once=True, udisks=fake, notify=noop)

    assert path.exists()
    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert [fault["code"] for fault in faults] == ["recorder-disk"]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_only_clock_skips_are_warned(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An expired recording is kept and counted, but is no clock fault."""
    configure(root)
    mount = tmp_path / "mount"
    future = put(mount, NOW + timedelta(hours=1), "REC001.WAV")
    expired = put(mount, NOW - timedelta(days=30), "REC002.WAV")

    async def skip(name: str, meta: Recording, stream: object) -> PlaceResult:
        reason = "future" if meta.file.endswith("REC001.WAV") else "expired"
        return PlaceResult(result="skipped", reason=reason)

    monkeypatch.setattr(service, "place", skip)
    messages: list[str] = []

    async def notify(message: str) -> None:
        messages.append(message)

    await service.run(settings(), once=True, udisks=FakeUdisks(mount), notify=notify)

    assert future.exists() and expired.exists()
    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert [(fault["code"], fault["key"]) for fault in faults] == [
        ("recorder-clock", f"{NAME}:RECORD/Personal/REC001.WAV"),
        ("recorder-file", f"{NAME}:RECORD/Personal/REC002.WAV"),
    ]
    assert "clock" in faults[0]["message"].lower()
    assert "older than the audio period" in faults[1]["message"]
    assert "delete it from the recorder by hand" in faults[1]["message"]
    assert messages[-1] == (
        "Recorder: sent 0 recordings. 2 kept on the recorder. Safe to unplug."
    )


async def test_a_udisks_error_does_not_escape(root: Path, tmp_path: Path) -> None:
    configure(root)

    class Down:
        def __init__(self) -> None:
            self.closed = 0

        async def candidates(self) -> list[Candidate]:
            raise service.UdisksError("service unknown")

        async def changed(self) -> None:
            raise AssertionError("changed after a failed scan")

        async def mount(self, candidate: Candidate) -> Path:
            raise AssertionError("mount after a failed scan")

        async def unmount(self, candidate: Candidate) -> None:
            raise AssertionError

        async def power_off(self, candidate: Candidate) -> None:
            raise AssertionError

        async def close(self) -> None:
            self.closed += 1

    fake = Down()
    await service.run(settings(), once=True, udisks=fake, notify=noop)

    assert fake.closed == 1


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed")
async def test_a_device_is_handled_once_per_plug_in(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(root)
    mount = tmp_path / "mount"
    put(mount, NOW - timedelta(hours=1))

    class Stop(Exception):
        pass

    class Busy(FakeUdisks):
        def __init__(self, mount: Path) -> None:
            super().__init__(mount)
            self.waits = 0

        async def changed(self) -> None:
            self.waits += 1
            if self.waits > 3:
                raise Stop
            return

    async def skip(name: str, meta: Recording, stream: object) -> PlaceResult:
        return PlaceResult(result="skipped", reason="future")

    monkeypatch.setattr(service, "place", skip)
    fake = Busy(mount)
    with pytest.raises(Stop):
        await service.run(settings(), once=False, udisks=fake, notify=noop)

    assert len(fake.mounts) == 1
    assert fake.waits == 4


async def test_an_unplugged_run_stops_without_file_faults(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(root)
    mount = tmp_path / "mount"
    put(mount, NOW - timedelta(hours=1), "REC001.WAV")
    put(mount, NOW - timedelta(minutes=30), "REC002.WAV")

    async def broken(source: Path, destination: Path) -> asyncio.subprocess.Process:
        shutil.rmtree(mount)
        return await asyncio.create_subprocess_exec(
            "sh",
            "-c",
            "echo 'Input/output error' >&2; exit 1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    monkeypatch.setattr(service, "convert", broken)
    messages: list[str] = []

    async def notify(message: str) -> None:
        messages.append(message)

    await service.run(settings(), once=True, udisks=FakeUdisks(mount), notify=notify)

    faults = json.loads((root / "run/health/pipeline.json").read_text())["faults"]
    assert not [fault for fault in faults if fault["code"] == service.FILE]
    assert messages == [
        "Recorder: sending 2 recordings (0 h 0 min) to the base",
        "Recorder: unplugged during transfer. Plug in again.",
    ]
    assert not records(root, "events/recorder")


def test_the_notifications_count_recordings_in_the_plural() -> None:
    assert (
        service._sending(1, 60)
        == "Recorder: sending 1 recording (0 h 1 min) to the base"
    )
    assert (
        service._sending(2, 3660)
        == "Recorder: sending 2 recordings (1 h 1 min) to the base"
    )
    assert (
        service._message(1, 0, False, True, False)
        == "Recorder: sent 1 recording. Safe to unplug."
    )
    assert (
        service._message(2, 1, False, True, False)
        == "Recorder: sent 2 recordings. 1 kept on the recorder. Safe to unplug."
    )


async def test_a_reconnect_right_after_an_eject_is_ignored(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(root)
    mount = tmp_path / "mount"
    mount.mkdir()
    now = [1000.0]
    monkeypatch.setattr(clock, "monotonic", lambda: now[0])

    class Stop(Exception):
        pass

    class Replugs(FakeUdisks):
        """Gone, back 10 s after the eject, gone, then back 70 s after it."""

        def __init__(self, mount: Path) -> None:
            super().__init__(mount)
            self.plugged = list(self.current)
            self.steps = [
                ([], 5.0),
                (self.plugged, 10.0),
                ([], 20.0),
                (self.plugged, 70.0),
            ]

        async def changed(self) -> None:
            if not self.steps:
                raise Stop
            self.current, after = self.steps.pop(0)
            now[0] = 1000.0 + after

    fake = Replugs(mount)
    with pytest.raises(Stop):
        await service.run(settings(), once=False, udisks=fake, notify=noop)

    assert len(fake.mounts) == 2
    assert len(fake.offs) == 2
