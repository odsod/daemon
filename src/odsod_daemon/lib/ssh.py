"""SSH options for a satellite's connection to the base (ADR-0024)."""

from __future__ import annotations

import shlex
from pathlib import Path


def command(control: Path) -> str:
    return (
        "ssh -o BatchMode=yes -o ConnectTimeout=10 -o ControlMaster=auto"
        f" -o ControlPersist=60 -o ControlPath={shlex.quote(str(control))}"
    )
