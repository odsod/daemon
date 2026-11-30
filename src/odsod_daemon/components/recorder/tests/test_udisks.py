"""The small, bus-free parts of the udisks client."""

from __future__ import annotations

from pathlib import Path

from odsod_daemon.components.recorder import udisks


def test_a_mount_point_loses_its_nul_terminator(tmp_path: Path) -> None:
    """UDisks2 sends MountPoints (aay) with a trailing NUL on every path."""
    assert udisks._path(str(tmp_path).encode() + b"\x00") == tmp_path
    assert udisks._path(b"\x00") is None
    assert udisks._path("/run/media/owner/Philips\x00") == Path(
        "/run/media/owner/Philips"
    )


def test_job_signals_do_not_wake_the_service() -> None:
    bus = udisks.DBusUdisks()
    bus._wake("/org/freedesktop/UDisks2/jobs/12", {})
    assert not bus._changed.is_set()
    bus._wake("/org/freedesktop/UDisks2/block_devices/sdb", {})
    assert bus._changed.is_set()


def test_the_already_mounted_error_is_recognised() -> None:
    error = Exception(
        "org.freedesktop.UDisks2.Error.AlreadyMounted: Device is already mounted"
    )
    assert udisks.already_mounted(error)
    assert not udisks.already_mounted(Exception("NotAuthorized"))
