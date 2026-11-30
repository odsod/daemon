"""Place recordings from a portable recorder into its host root.

SUBSYSTEM: recorder
Reads: udisks2 over the system bus, the recorder's files, common config.
Writes: the base's host root through ``place``, run/health/pipeline.json;
it deletes imported files from the recorder and ejects it.
ADR: docs/adr/0026-portable-recorder.md
"""

from __future__ import annotations

import logging

from odsod_daemon.components.recorder import service
from odsod_daemon.components.recorder.config import RecorderConfig

SUBSYSTEM = "recorder"
CONFIG_MODEL = RecorderConfig

log = logging.getLogger(__name__)

__all__ = ["CONFIG_MODEL", "run"]


async def run(config: RecorderConfig, *, once: bool = False) -> None:
    if not config.devices:
        log.info("no recorder devices configured: recorder off")
        return
    await service.run(config, once=once)
