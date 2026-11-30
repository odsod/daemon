"""Poll the iCal feeds, write ``events/calendar/``, and report the Warning.

Only this module writes ``events/calendar/``. Only the health fault goes to
``run/health/calendar.json``. Each source keeps its own last state on any
failure, and the URL never reaches a log or a record (ADR-0025 "Failure
modes").
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from odsod_daemon.components.calendar import diff, feed, wallet
from odsod_daemon.components.calendar.config import CalendarConfig, CalendarSource
from odsod_daemon.components.calendar.contract import CalendarEvent
from odsod_daemon.lib import clock, documents, healthfile, paths, streams

log = logging.getLogger(__name__)

# httpx logs the whole URL at INFO, and httpcore logs it at DEBUG. The secret
# iCal URL must never reach a log (ADR-0025 "Secrets").
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

SERVICE = "calendar"
UNAVAILABLE = "calendar-unavailable"
STATE_FILE = "calendar-state.json"
FETCH_TIMEOUT_S = 30.0

Lookup = Callable[[str], wallet.Secret]


@dataclass(frozen=True)
class _Failure:
    reason: str
    fix: str | None = None


class _State(BaseModel):
    """Per-source fetch state across one-shot runs (run/calendar-state.json)."""

    since: dict[str, float] = Field(default_factory=dict)
    failing: dict[str, str] = Field(default_factory=dict)


PARSE = _Failure("bad feed")
INVALID = _Failure("bad URL", "Store the address again.")


def fetch(url: str) -> bytes:
    """One GET of a feed. Blocking, so the service calls it from a thread."""
    with httpx.Client(timeout=FETCH_TIMEOUT_S, follow_redirects=True) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.content


def _utc(moment: float) -> datetime:
    return datetime.fromtimestamp(moment, UTC)


def _host(url: str) -> str:
    return urlsplit(url).hostname or "unknown host"


def invalid(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme not in {"http", "https"} or not parts.hostname


def _span(seconds: float) -> str:
    return f"{seconds / 3600:g} h"


def _secret_failure(source: CalendarSource, secret: wallet.Secret) -> _Failure:
    if secret.state == "locked":
        return _Failure("locked", "Unlock KDE Wallet.")
    command = (
        f'secret-tool store --label="odsod-daemon calendar {source.name}" '
        f"service {wallet.SERVICE} calendar {source.name}"
    )
    return _Failure("missing", f"Store the address with `{command}`.")


def fetch_reason(error: Exception) -> str:
    """The fetch result, as the fault and ``odsodctl calendar check`` show it."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(error, httpx.TimeoutException):
        return "timeout"
    return "unreachable"


def _fetch_failure(error: Exception) -> _Failure:
    if isinstance(error, httpx.HTTPStatusError):
        return _Failure(fetch_reason(error))
    return _Failure(fetch_reason(error), "Check the network.")


class Calendar:
    def __init__(
        self,
        config: CalendarConfig,
        *,
        roots: paths.Roots | None = None,
        lookup: Lookup | None = None,
    ) -> None:
        self.config = config
        self.roots = (roots or paths.roots()).ensure()
        self.lookup = lookup or wallet.lookup
        self.stream_dir = self.roots.state / "events" / "calendar"
        self.health_path = self.roots.run / "health" / f"{SERVICE}.json"
        self.state_path = self.roots.run / STATE_FILE
        # The last record of each occurrence, per source name.
        self.state: dict[str, dict[diff.Key, CalendarEvent]] = {}
        # The last successful fetch of each source, by name.
        self.since: dict[str, float] = {}
        # The reported reason of each faulted source, or None after a restart.
        self.faults: dict[str, str | None] = {}
        self.failing: dict[str, str] = {}

    async def start(self, now: float | None = None) -> None:
        """Rebuild the last state from the own stream (ADR-0025 "Reads").

        A record enters the stream up to ``window_ahead_h`` before its start
        and stays useful until ``window_back_h`` after its end, so the read
        covers both windows and one more day.
        """
        moment = clock.wall() if now is None else now
        day = _utc(moment).date()
        span = self.config.window_back_h + self.config.window_ahead_h
        first = _utc(moment - span * 3600).date() - timedelta(days=1)
        self.state = {source.name: {} for source in self.config.sources}
        for key, event in diff.state(
            streams.read_days(self.stream_dir, first, day)
        ).items():
            self.state.setdefault(event.source, {})[key] = event
        saved = self._load_state()
        configured = {source.name for source in self.config.sources}
        self.since = {
            source.name: saved.since.get(source.name, moment)
            for source in self.config.sources
        }
        self.failing = {
            name: reason for name, reason in saved.failing.items() if name in configured
        }
        self._save_state()
        health = healthfile.HealthFile(self.health_path, SERVICE)
        self.faults = {
            fault.key: None
            for fault in health.faults
            if fault.code == UNAVAILABLE and fault.key is not None
        }
        for name in list(self.faults):
            if name not in configured:
                self._clear(name)

    async def poll(self, now: float | None = None) -> None:
        moment = clock.wall() if now is None else now
        for source in self.config.sources:
            try:
                await self._poll_source(source, moment)
            except Exception as error:
                # The calendar is best effort: one source never stops the rest.
                log.error(
                    "calendar %s: unexpected failure: %s",
                    source.name,
                    type(error).__name__,
                )

    async def run(self, *, once: bool = False) -> None:
        await self.start()
        if once:
            await self.poll()
            return
        while True:
            await self.poll()
            await clock.sleep(self.config.poll_s)

    def _load_state(self) -> _State:
        try:
            return _State.model_validate(documents.read_json(self.state_path))
        except OSError, ValueError:
            return _State()

    def _save_state(self) -> None:
        documents.write_json(
            self.state_path,
            _State(since=self.since, failing=self.failing).model_dump(),
        )

    def _window(self, moment: float) -> tuple[datetime, datetime]:
        return (
            _utc(moment - self.config.window_back_h * 3600),
            _utc(moment + self.config.window_ahead_h * 3600),
        )

    async def _poll_source(self, source: CalendarSource, moment: float) -> None:
        secret = await asyncio.to_thread(self.lookup, source.name)
        if secret.state != "found" or not secret.url:
            self._failed(source, moment, _secret_failure(source, secret))
            return
        url = secret.url
        if invalid(url):
            self._failed(source, moment, INVALID)
            return
        try:
            data = await asyncio.to_thread(fetch, url)
        except httpx.InvalidURL:
            self._failed(source, moment, INVALID)
            return
        except httpx.HTTPError as error:
            self._failed(source, moment, _fetch_failure(error), url)
            return
        start, end = self._window(moment)
        try:
            found = await asyncio.to_thread(feed.events, data, source, start, end)
        except feed.FeedError as error:
            log.debug("calendar %s: %s", source.name, error)
            self._failed(source, moment, PARSE, url)
            return
        self._write(source, moment, found, start, end)

    def _write(
        self,
        source: CalendarSource,
        moment: float,
        found: list[CalendarEvent],
        start: datetime,
        end: datetime,
    ) -> None:
        last = self.state.setdefault(source.name, {})
        for event in diff.changes(last, found, start=start, end=end):
            self._append(event, moment)
            last[diff.key(event)] = event
        self.since[source.name] = moment
        self.failing.pop(source.name, None)
        self._save_state()
        if source.name in self.faults:
            self._clear(source.name)

    def _append(self, event: CalendarEvent, moment: float) -> None:
        record = event.model_copy(update={"ts": clock.iso(_utc(moment))})
        streams.append(
            streams.day_path(self.stream_dir, _utc(moment).date()),
            record.model_dump(mode="json"),
        )

    def _failed(
        self,
        source: CalendarSource,
        moment: float,
        failure: _Failure,
        url: str | None = None,
    ) -> None:
        if self.failing.get(source.name) != failure.reason:
            self.failing[source.name] = failure.reason
            self._save_state()
            where = "" if url is None else f" at {_host(url)}"
            log.warning("calendar %s: %s%s", source.name, failure.reason, where)
        if moment - self.since.get(source.name, moment) < self.config.unavailable_s:
            return
        if self.faults.get(source.name) == failure.reason:
            return
        self.faults[source.name] = failure.reason
        health = healthfile.HealthFile(self.health_path, SERVICE)
        health.set(
            UNAVAILABLE,
            f"calendar `{source.name}`: no fetch for "
            f"{_span(self.config.unavailable_s)}: {failure.reason}",
            key=source.name,
            fix=failure.fix,
            since=clock.iso(_utc(self.since[source.name])),
        )
        health.rewrite()

    def _clear(self, name: str) -> None:
        self.faults.pop(name, None)
        health = healthfile.HealthFile(self.health_path, SERVICE)
        health.clear(UNAVAILABLE, key=name)
        health.rewrite()
