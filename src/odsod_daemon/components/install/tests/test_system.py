from __future__ import annotations

import json
import os
import pwd
from pathlib import Path

import pytest

from odsod_daemon.components.install import system as install_system

FAKE_BIN = Path(__file__).parent / "bin"
ODSODCTL = Path("/usr/local/bin/odsodctl")


@pytest.fixture
def fake_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    log = tmp_path / "log"
    log.mkdir()
    monkeypatch.setenv("PATH", f"{FAKE_BIN}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    entry = pwd.getpwuid(os.getuid())
    monkeypatch.setenv("SUDO_UID", str(entry.pw_uid))
    monkeypatch.setenv("SUDO_GID", str(entry.pw_gid))
    monkeypatch.setenv("SUDO_USER", entry.pw_name)
    monkeypatch.delenv("FAKE_GCC_FAIL", raising=False)
    monkeypatch.delenv("FAKE_GCC_CONTENT", raising=False)
    return log


def calls(log: Path) -> list[str]:
    path = log / "systemctl.log"
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def clear(log: Path) -> None:
    path = log / "systemctl.log"
    path.unlink(missing_ok=True)


def root(tmp_path: Path) -> Path:
    return tmp_path / "root"


def install(prefix: Path) -> install_system.SystemInstall:
    return install_system.install_system(prefix=prefix, odsodctl=ODSODCTL)


def test_first_install_writes_the_binary_and_units(
    tmp_path: Path, fake_tools: Path
) -> None:
    prefix = root(tmp_path)
    result = install(prefix)

    assert result.binary_changed is True
    assert result.unit_changed is True
    assert result.restarted is True

    binary = prefix / install_system.BINARY_PATH
    assert binary.read_text(encoding="utf-8") == "fake keys binary one\n"
    assert binary.stat().st_mode & 0o777 == 0o755

    entry = pwd.getpwuid(os.getuid())
    unit = (prefix / install_system.UNIT_PATH).read_text(encoding="utf-8")
    assert "ExecStart=/usr/local/bin/odsod-daemon-keys" in unit
    assert "Restart=always" in unit
    assert "Nice=-20" in unit
    # systemd sets a RuntimeDirectory= owner again before ExecStart, so the
    # socket would be root's (live laptop, 2026-11-24).
    assert "RuntimeDirectory" not in unit
    assert f"chown {entry.pw_uid}:{entry.pw_gid} /run/odsod-daemon-keys" in unit

    dropin = (prefix / install_system.DROPIN_PATH).read_text(encoding="utf-8")
    assert "OnFailure=odsod-daemon-notify-system@%n.service" in dropin

    notify = (prefix / install_system.NOTIFY_PATH).read_text(encoding="utf-8")
    assert f"User={entry.pw_name}" in notify
    assert f"DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{entry.pw_uid}/bus" in notify
    assert f"ExecStart={ODSODCTL} notify-failed %i" in notify

    assert calls(fake_tools) == [
        "daemon-reload",
        "enable odsod-daemon-keys.service",
        "restart odsod-daemon-keys.service",
    ]


def test_second_install_with_no_change_restarts_nothing(
    tmp_path: Path, fake_tools: Path
) -> None:
    prefix = root(tmp_path)
    install(prefix)
    clear(fake_tools)

    result = install(prefix)
    assert result.binary_changed is False
    assert result.unit_changed is False
    assert result.restarted is False
    assert calls(fake_tools) == ["enable odsod-daemon-keys.service"]


def test_a_changed_binary_restarts_keys(
    tmp_path: Path, fake_tools: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = root(tmp_path)
    install(prefix)
    clear(fake_tools)
    monkeypatch.setenv("FAKE_GCC_CONTENT", "two")

    result = install(prefix)
    assert result.binary_changed is True
    assert result.restarted is True
    assert "restart odsod-daemon-keys.service" in calls(fake_tools)
    assert (prefix / install_system.BINARY_PATH).read_text(
        encoding="utf-8"
    ) == "fake keys binary two\n"


def test_a_changed_unit_restarts_keys(tmp_path: Path, fake_tools: Path) -> None:
    prefix = root(tmp_path)
    install(prefix)
    clear(fake_tools)
    (prefix / install_system.UNIT_PATH).unlink()

    result = install(prefix)
    assert result.binary_changed is False
    assert result.unit_changed is True
    assert result.restarted is True
    assert calls(fake_tools) == [
        "daemon-reload",
        "enable odsod-daemon-keys.service",
        "restart odsod-daemon-keys.service",
    ]


def test_no_sudo_uid_refuses_and_writes_nothing(
    tmp_path: Path, fake_tools: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SUDO_UID")
    prefix = root(tmp_path)
    with pytest.raises(install_system.SystemError, match="SUDO_UID"):
        install(prefix)
    assert not prefix.exists()


def test_a_failed_build_keeps_the_old_binary(
    tmp_path: Path, fake_tools: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = root(tmp_path)
    install(prefix)
    clear(fake_tools)
    monkeypatch.setenv("FAKE_GCC_FAIL", "1")

    with pytest.raises(install_system.SystemError, match="gcc failed"):
        install(prefix)
    assert (prefix / install_system.BINARY_PATH).read_text(
        encoding="utf-8"
    ) == "fake keys binary one\n"
    assert calls(fake_tools) == []


def test_units_are_written_with_the_owner_mode(
    tmp_path: Path, fake_tools: Path
) -> None:
    prefix = root(tmp_path)
    install(prefix)
    for path in (
        install_system.UNIT_PATH,
        install_system.DROPIN_PATH,
        install_system.NOTIFY_PATH,
    ):
        assert (prefix / path).stat().st_mode & 0o777 == 0o644


def test_give_back_chowns_only_root_files_in_the_owners_venv(
    tmp_path: Path, monkeypatch
) -> None:
    from odsod_daemon.components.install import system

    venv = tmp_path / "venv"
    cache = venv / "lib/site-packages/odsod_daemon/__pycache__"
    cache.mkdir(parents=True)
    (cache / "cli.cpython-314.pyc").write_bytes(b"")
    (venv / "lib/site-packages/odsod_daemon/cli.py").write_text("")
    me = os.getuid()
    root_owned = {str(cache), str(cache / "cli.cpython-314.pyc")}
    chowned = []
    monkeypatch.setattr(
        system, "_file_uid", lambda p: 0 if p in root_owned else os.lstat(p).st_uid
    )
    monkeypatch.setattr(system, "_lchown", lambda p, u, g: chowned.append((p, u, g)))
    assert system.give_back(venv, me, 1234) == 2
    assert sorted(p for p, _, _ in chowned) == sorted(root_owned)
    assert {(u, g) for _, u, g in chowned} == {(me, 1234)}
    chowned.clear()
    assert system.give_back(venv, me + 1, 1234) == 0 and not chowned


def recorder_config(root: Path, serials: list[str]) -> None:
    (root / "config").mkdir(parents=True, exist_ok=True)
    devices = [
        {"name": f"recorder{index}", "serial": serial, "profile": "philips-dvt"}
        for index, serial in enumerate(serials)
    ]
    (root / "config/config.json").write_text(
        json.dumps({"recorder": {"devices": devices}})
    )


def test_the_polkit_rule_lists_only_the_set_up_serials(
    tmp_path: Path, fake_tools: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = root(tmp_path)
    daemon = tmp_path / "daemon"
    recorder_config(daemon, ["CA4512482ADF0FEEEE", "SECOND-SERIAL"])
    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(daemon))

    install(prefix)

    rule = (prefix / install_system.POLKIT_PATH).read_text(encoding="utf-8")
    entry = pwd.getpwuid(os.getuid())
    assert "polkit.addRule(function(action, subject)" in rule
    assert "org.freedesktop.udisks2.filesystem-mount-other-seat" in rule
    assert "org.freedesktop.udisks2.filesystem-unmount-others" in rule
    assert "org.freedesktop.udisks2.power-off-drive-other-seat" in rule
    assert f"subject.user !== {json.dumps(entry.pw_name)}" in rule
    assert 'var serials = ["CA4512482ADF0FEEEE", "SECOND-SERIAL"];' in rule
    assert 'serials.indexOf(action.lookup("drive.serial")) >= 0' in rule
    assert "return polkit.Result.YES;" in rule
    assert (prefix / install_system.POLKIT_PATH).stat().st_mode & 0o777 == 0o644


def test_no_recorders_writes_no_rule_and_removes_an_old_one(
    tmp_path: Path, fake_tools: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = root(tmp_path)
    old = prefix / install_system.POLKIT_PATH
    old.parent.mkdir(parents=True)
    old.write_text("// old rule\n", encoding="utf-8")
    daemon = tmp_path / "daemon"
    recorder_config(daemon, [])
    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(daemon))

    install(prefix)

    assert not old.exists()


def test_a_missing_recorder_config_writes_no_rule(
    tmp_path: Path, fake_tools: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = root(tmp_path)
    daemon = tmp_path / "daemon"
    (daemon / "config").mkdir(parents=True)
    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(daemon))

    install(prefix)

    assert not (prefix / install_system.POLKIT_PATH).exists()


def test_a_broken_config_stops_the_install_and_keeps_the_rule(
    tmp_path: Path, fake_tools: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = root(tmp_path)
    old = prefix / install_system.POLKIT_PATH
    old.parent.mkdir(parents=True)
    old.write_text("// old rule\n", encoding="utf-8")
    daemon = tmp_path / "daemon"
    (daemon / "config").mkdir(parents=True)
    (daemon / "config/config.json").write_text("{bad json", encoding="utf-8")
    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(daemon))

    with pytest.raises(install_system.SystemError, match="cannot read"):
        install(prefix)

    assert old.read_text(encoding="utf-8") == "// old rule\n"


def test_a_bad_recorder_section_stops_the_install(
    tmp_path: Path, fake_tools: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = root(tmp_path)
    daemon = tmp_path / "daemon"
    recorder_config(daemon, [])
    (daemon / "config/config.json").write_text(
        json.dumps(
            {
                "recorder": {
                    "devices": [
                        {"name": "odsod-voicetracer", "serial": "x", "profile": "nope"}
                    ]
                }
            }
        )
    )
    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(daemon))

    with pytest.raises(install_system.SystemError, match="recorder section"):
        install(prefix)

    assert not (prefix / install_system.POLKIT_PATH).exists()
