"""Run the diarization child process and read its record (ADR-0028).

One child per interaction, at `nice(10)`, one at a time across host roots.
The child is `odsodctl diarize run`; it writes the record, so a crash between
the record and the document reuses it instead of diarizing twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import sys
from datetime import date, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from odsod_daemon.components.diarization.contract import DiarizationRecord
from odsod_daemon.components.interactions.boundaries import Boundary
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.lib import audio, clock, config, healthfile, paths, streams

log = logging.getLogger(__name__)

CODE = "diarization-unavailable"
# `nice` keeps the child out of the way of the other pipeline work.
NICE = ("nice", "-n", "10")
# A 3 h talk takes about 5 min on 4 threads (the model spike); the rest is
# model load and a slow host. `timeout_s` in the config overrides it.
DEFAULT_TIMEOUT_S = 900.0


class Settings(BaseModel):
    """The fields of the `diarization` section that interactions reads."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    timeout_s: float | None = Field(default=None, gt=0)
    max_attempts: int = Field(default=2, ge=1)


def load(roots: paths.Roots | None = None) -> Settings:
    return config.section("diarization", Settings, roots=roots)


def channel(roots: paths.Roots) -> str:
    """A recorder root diarizes `mic`; a desktop root diarizes `sys`."""
    return "mic" if audio.channels(roots.state) == ("mic",) else "sys"


def existing(
    state: Path,
    interaction: str,
    channel: str,
    *,
    since: date,
    until: date,
) -> DiarizationRecord | None:
    """The newest diarization record of this interaction and channel."""
    directory = state / "diarization"
    day = until
    while day >= since:
        for record in reversed(streams.read_day(streams.day_path(directory, day))):
            if record.get("input") != interaction:
                continue
            if record.get("channel") != channel:
                continue
            try:
                return DiarizationRecord.model_validate(record)
            except ValidationError as error:
                log.warning("diarization record for %s: %s", interaction, error)
        day -= timedelta(days=1)
    return None


def command(
    boundary: Boundary,
    host: str,
    channel: str,
    config: InteractionsConfig,
) -> list[str]:
    """The child command, with the owner's names for the sample harvest."""
    argv = [
        # The unit PATH lacks the tool venv: fall back to this interpreter's.
        shutil.which("odsodctl") or str(Path(sys.executable).with_name("odsodctl")),
        "diarize",
        "run",
        "--host",
        host,
        "--id",
        boundary.id,
        "--channel",
        channel,
        "--start",
        clock.iso(boundary.start),
        "--end",
        clock.iso(boundary.end),
        "--owner",
        config.owner_name,
    ]
    for alias in config.owner_aliases:
        argv += ["--owner-alias", alias]
    return argv


def failed(boundary: Boundary, message: str, health: healthfile.HealthFile) -> None:
    """Report `diarization-unavailable`; the document still publishes."""
    text = f"diarization of {boundary.id} failed: {message}"
    log.warning("%s", text)
    health.set(CODE, text)
    health.rewrite()


def _child_argv(argv: list[str]) -> list[str]:
    return [*NICE, *argv]


async def child(argv: list[str], timeout_s: float | None) -> str | None:
    """Run one child process. None on success, else one line about the fault."""
    limit = DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s
    try:
        process = await asyncio.create_subprocess_exec(
            *_child_argv(argv),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # A session of its own, so the whole tree dies with it.
            start_new_session=True,
        )
    except (OSError, ValueError) as error:
        return f"cannot start {argv[0]}: {error}"
    try:
        async with clock.timeout(limit):
            _, stderr = await process.communicate()
    except TimeoutError:
        await _kill(process)
        return f"timed out after {limit:.0f} s"
    except BaseException:
        # Shutdown or a cancel: a CPU-bound child must not outlive us.
        await _kill(process)
        raise
    if process.returncode == 0:
        return None
    lines = stderr.decode(errors="replace").strip().splitlines()
    return lines[-1] if lines else f"exit {process.returncode}"


async def _kill(process: asyncio.subprocess.Process) -> None:
    """Kill the child's process group and reap it."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


async def ensure(
    boundary: Boundary,
    roots: paths.Roots,
    host: str,
    settings: Settings,
    config: InteractionsConfig,
    *,
    semaphore: asyncio.Semaphore,
    health: healthfile.HealthFile,
) -> DiarizationRecord | None:
    """Diarize one interaction, retrying. None when names must fall back.

    An `ok`, `empty` or `expired` record is a result: `empty` and `expired`
    name nothing and are no fault. A failed child, a crash or a timeout is a
    fault after `max_attempts`, and the document falls back to Room, Others
    and the browser's names.
    """
    if not settings.enabled:
        return None
    channel_of = channel(roots)
    argv = command(boundary, host, channel_of, config)
    since, until = boundary.start.date(), clock.utc_now().date()
    attempts = max(1, settings.max_attempts)
    record = None
    error = None
    async with semaphore:
        for _ in range(attempts):
            error = await child(argv, settings.timeout_s)
            record = existing(
                roots.state, boundary.id, channel_of, since=since, until=until
            )
            if record is not None and record.outcome != "failed":
                break
        if record is not None and record.outcome != "failed":
            health.clear(CODE)
            health.rewrite()
            return record
        failed(boundary, error or "no record", health)
        return None
