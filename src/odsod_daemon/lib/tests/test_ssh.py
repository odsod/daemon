import shlex
from pathlib import Path

from odsod_daemon.lib import ssh


def test_a_control_path_with_a_space_stays_one_argument() -> None:
    command = ssh.command(Path("/tmp/a b/recorder-ssh"))
    assert "ControlPath=/tmp/a b/recorder-ssh" in shlex.split(command)
