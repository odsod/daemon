"""Fetch the owner's iCal feeds into a stream of event occurrences.

SUBSYSTEM: calendar
Reads: the Secret Service, the iCal feeds, events/calendar.
Writes: events/calendar, run/health/pipeline.json.
ADR: docs/adr/0025-calendar.md
"""

from __future__ import annotations

import logging

from odsod_daemon.components.calendar.config import CalendarConfig
from odsod_daemon.components.calendar.service import Calendar

SUBSYSTEM = "calendar"
CONFIG_MODEL = CalendarConfig

log = logging.getLogger(__name__)


async def run(config: CalendarConfig, *, once: bool = False) -> None:
    if not config.sources:
        log.info("no calendar sources configured: calendar off")
        return
    await Calendar(config).run(once=once)
