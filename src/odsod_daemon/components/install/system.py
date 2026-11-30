"""Build and install the keys service as root.

ADR-0006 "`odsodctl install --system` (root)". The owner comes from
``SUDO_UID``. Every path takes a prefix, so tests write into a temp root.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from odsod_daemon.components.keys.contract import C_SOURCE_DIR, SYSTEM_UNIT
from odsod_daemon.components.recorder.contract import RecorderConfig
from odsod_daemon.lib import documents, paths

BINARY_NAME = "odsod-daemon-keys"
BINARY_PATH = Path("usr/local/bin") / BINARY_NAME
UNIT_DIR = Path("etc/systemd/system")
UNIT_PATH = UNIT_DIR / SYSTEM_UNIT
DROPIN_PATH = UNIT_DIR / f"{SYSTEM_UNIT}.d" / "notify.conf"
NOTIFY_UNIT = "odsod-daemon-notify-system@.service"
NOTIFY_PATH = UNIT_DIR / NOTIFY_UNIT
DROPIN_TEMPLATE = "odsod-daemon-keys-notify.conf"
POLKIT_TEMPLATE = "50-odsod-daemon-recorder.rules"
POLKIT_PATH = Path("etc/polkit-1/rules.d") / POLKIT_TEMPLATE
GCC_TIMEOUT_S = 120
SYSTEMCTL_TIMEOUT_S = 120


class SystemError(RuntimeError):
    """The system install cannot run or failed."""


@dataclass(frozen=True)
class SystemInstall:
    binary_changed: bool
    unit_changed: bool
    restarted: bool


def install_system(
    *,
    prefix: Path = Path("/"),
    environ: Mapping[str, str] | None = None,
    odsodctl: Path | None = None,
) -> SystemInstall:
    """Build and install the keys binary, its system unit and the notify unit."""
    env = os.environ if environ is None else environ
    uid, gid, owner = _owner(env)
    command = Path(sys.argv[0]).resolve() if odsodctl is None else odsodctl
    if not command.is_absolute():
        raise SystemError(f"odsodctl path is not absolute: {command}")

    serials = _recorder_serials(env, uid)
    rendered = {
        UNIT_PATH: _render(_keys_template(), uid=uid, gid=gid),
        DROPIN_PATH: _render(_template(DROPIN_TEMPLATE)),
        NOTIFY_PATH: _render(
            _template(NOTIFY_UNIT), owner=owner, uid=uid, odsodctl=command
        ),
    }
    if serials:
        rendered[POLKIT_PATH] = _render(
            _template(POLKIT_TEMPLATE),
            owner=json.dumps(owner),
            serials=json.dumps(serials),
        )

    with tempfile.TemporaryDirectory(prefix="odsod-daemon-keys-") as work:
        binary = _build(Path(work))
        binary_changed = _install_file(prefix / BINARY_PATH, binary.read_bytes(), 0o755)

    unit_changed = False
    for path, text in rendered.items():
        unit_changed |= _install_file(prefix / path, text.encode(), 0o644)
    if not serials:
        _remove_file(prefix / POLKIT_PATH)

    changed = binary_changed or unit_changed
    if changed:
        _systemctl("daemon-reload")
    _systemctl("enable", SYSTEM_UNIT)
    restarted = False
    if changed:
        _systemctl("restart", SYSTEM_UNIT)
        restarted = True
    give_back(Path(sys.prefix), uid, gid)
    return SystemInstall(binary_changed, unit_changed, restarted)


def give_back(venv: Path, uid: int, gid: int) -> int:
    """Chown files root wrote into the owner's venv, such as __pycache__.

    Python running as root writes bytecode next to the owner's modules, and
    the next user deploy cannot replace those files. Only a venv the owner
    owns is touched.
    """
    try:
        if venv.stat().st_uid != uid:
            return 0
    except OSError:
        return 0
    count = 0
    for root, dirs, files in os.walk(venv):
        for name in [*dirs, *files]:
            path = os.path.join(root, name)
            try:
                if _file_uid(path) == 0:
                    _lchown(path, uid, gid)
                    count += 1
            except OSError:
                continue
    return count


def _file_uid(path: str) -> int:
    return os.lstat(path).st_uid


def _lchown(path: str, uid: int, gid: int) -> None:
    os.lchown(path, uid, gid)


def _recorder_serials(env: Mapping[str, str], uid: int) -> list[str]:
    """The set-up serials in the owner's recorder config, or none.

    A config file that exists but cannot be read or validated stops the
    install, so a typo never removes a working polkit rule.
    """
    local = {key: value for key, value in env.items() if key != "XDG_CONFIG_HOME"}
    local["HOME"] = pwd.getpwuid(uid).pw_dir
    roots = paths.local_roots(local)
    if not roots.config_file.exists():
        return []
    try:
        raw = documents.read_json(roots.config_file)
    except (OSError, ValueError) as error:
        raise SystemError(f"cannot read {roots.config_file}: {error}") from error
    recorder = raw.get("recorder") if isinstance(raw, dict) else None
    if recorder is None:
        return []
    if not isinstance(recorder, dict):
        raise SystemError(f"{roots.config_file}: section 'recorder' must be an object")
    try:
        section = RecorderConfig.model_validate(recorder)
    except ValueError as error:
        raise SystemError(f"{roots.config_file}: recorder section: {error}") from error
    return [device.serial for device in section.devices if device.serial]


def _owner(env: Mapping[str, str]) -> tuple[int, int, str]:
    text = env.get("SUDO_UID", "").strip()
    if not text:
        raise SystemError("SUDO_UID is not set; run `sudo odsodctl install --system`")
    try:
        uid = int(text)
    except ValueError as error:
        raise SystemError(f"SUDO_UID is not a number: {text!r}") from error
    try:
        entry = pwd.getpwuid(uid)
    except KeyError as error:
        raise SystemError(f"SUDO_UID {uid}: no such user") from error
    owner = env.get("SUDO_USER") or entry.pw_name
    gid_text = env.get("SUDO_GID", "").strip()
    gid = int(gid_text) if gid_text.isdigit() else entry.pw_gid
    return uid, gid, owner


def _build(work: Path) -> Path:
    package = resources.files("odsod_daemon.components.keys")
    with resources.as_file(package.joinpath(C_SOURCE_DIR)) as source:
        copied = work / "c"
        shutil.copytree(Path(str(source)), copied)

    binary = work / BINARY_NAME
    result = subprocess.run(
        [
            "gcc",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-o",
            str(binary),
            str(copied / "io.c"),
            str(copied / "state.c"),
        ],
        capture_output=True,
        text=True,
        timeout=GCC_TIMEOUT_S,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise SystemError(f"gcc failed: {detail}")
    if not binary.is_file():
        raise SystemError("gcc wrote no binary")
    return binary


def _install_file(path: Path, data: bytes, mode: int) -> bool:
    try:
        if path.read_bytes() == data and path.stat().st_mode & 0o777 == mode:
            return False
    except FileNotFoundError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_bytes(data)
    temporary.chmod(mode)
    temporary.replace(path)
    return True


def _remove_file(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def _systemctl(*arguments: str) -> None:
    result = subprocess.run(
        ["systemctl", *arguments],
        capture_output=True,
        text=True,
        timeout=SYSTEMCTL_TIMEOUT_S,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise SystemError(f"systemctl {' '.join(arguments)} failed: {detail}")


def _render(text: str, **values: object) -> str:
    for name, value in values.items():
        text = text.replace("{{" + name + "}}", str(value))
    return text


def _keys_template() -> str:
    package = resources.files("odsod_daemon.components.keys")
    return package.joinpath(SYSTEM_UNIT).read_text(encoding="utf-8")


def _template(name: str) -> str:
    units = resources.files("odsod_daemon.components.install").joinpath("units")
    return units.joinpath(name).read_text(encoding="utf-8")
