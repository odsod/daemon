"""Follow inputs, detect boundaries and drain gated work."""

import asyncio
import bisect
import json
import os
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

from odsod_daemon.components.interactions import batch, diarize
from odsod_daemon.components.interactions.boundaries import Boundary, Record, at, detect
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.components.interactions.contract import Interaction, MeetingRef
from odsod_daemon.components.interactions.speakers import Voices
from odsod_daemon.lib import audio, clock, config, healthfile, paths, streams

SOURCES = (
    "utterances/ambient",
    "utterances/dictation",
    "coverage",
    "text",
    "events/signals",
    "events/user",
    "events/capture",
    "events/calendar",
    "interactions",
    "finished/interactions",
)
FINISHED = "finished/interactions"
# The calendar belongs to the owner, not to a host: every host root reads it
# from the base's own root (ADR-0024, ADR-0025).
CALENDAR = "events/calendar"
# Detection reads the whole retention window (about 1 s on a busy day), and
# coverage records mark the view dirty several times a second. Interactions are
# batch work, so a boundary found up to 30 s late costs nothing.
DETECT_EVERY_S = 30.0
# One diarization child process at a time, across every host root of this
# base (ADR-0028). The lock belongs to the event loop, so separate loops (and
# tests) never share it.
_DIARIZE_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)
BOUNDARY_KINDS = {
    "utterance",
    "covered",
    "pin",
    "meeting-start",
    "meeting-end",
    "start",
    "gap",
    "stop",
    "interaction",
}


def diarize_lock() -> asyncio.Semaphore:
    """The child-process lock of the running loop, shared by every host root."""
    loop = asyncio.get_running_loop()
    lock = _DIARIZE_LOCKS.get(loop)
    if lock is None:
        lock = _DIARIZE_LOCKS[loop] = asyncio.Semaphore(1)
    return lock


def local_zone() -> ZoneInfo:
    name = os.environ.get("TZ")
    if not name:
        name = str(Path("/etc/localtime").resolve()).split("/zoneinfo/")[-1]
    return ZoneInfo(name)


class View:
    """Keep sorted input records; stream followers insert only new records."""

    def __init__(
        self, roots: paths.Roots, days: int, *, calendar_dir: Path | None = None
    ):
        self.roots = roots
        self.days = days
        self.calendar_dir = calendar_dir or roots.state / CALENDAR
        self.data: dict[str, list[Record]] = {name: [] for name in SOURCES}
        self.seen: set[tuple[str, str]] = set()
        self.tasks: dict[Path, asyncio.Task] = {}
        self.changed = asyncio.Event()
        self.dirty = True
        self.day = clock.utc_now().date()
        # Done ids, kept here so a step never globs the interaction streams.
        self.interactions: set[str] = set()
        self.finished: set[str] = set()

    def directory(self, source: str) -> Path:
        """The stream directory of a source; the calendar is never per host."""
        return self.calendar_dir if source == CALENDAR else self.roots.state / source

    def insert(self, source: str, record: Record) -> None:
        signature = source, json.dumps(record, sort_keys=True)
        if signature in self.seen:
            return
        self.seen.add(signature)
        bisect.insort_right(self.data[source], record, key=at)
        if source == "interactions":
            self.interactions.add(record["id"])
        elif source == FINISHED:
            self.finished.add(record["id"])
        if record["kind"] in BOUNDARY_KINDS and source != "utterances/dictation":
            self.dirty = True
        self.changed.set()

    def load(self) -> None:
        now = clock.utc_now()
        tomorrow = now.date() + timedelta(days=1)
        for source in SOURCES:
            directory = self.directory(source)
            if source == FINISHED:
                # A finished id never expires: the old reader saw every file.
                for path in sorted(directory.glob("*.jsonl")):
                    for record in streams.read_day(path):
                        self.insert(source, record)
                continue
            new, _ = streams.Window([directory], self.days).read(now)
            for record in new[directory]:
                self.insert(source, record)
            for record in streams.read_day(streams.day_path(directory, tomorrow)):
                self.insert(source, record)

    async def follow(self, source: str, path: Path) -> None:
        async for record in streams.follow(path, start_at_end=False, scan_s=5):
            self.insert(source, record)

    def refresh(self) -> None:
        today = clock.utc_now().date()
        first = today - timedelta(days=self.days)
        if self.day != today:
            for source in SOURCES:
                self.data[source] = [
                    r for r in self.data[source] if at(r).date() >= first
                ]
            self.seen = {
                (source, json.dumps(r, sort_keys=True))
                for source in SOURCES
                for r in self.data[source]
            }
            self.interactions = {r["id"] for r in self.data["interactions"]}
            for path in list(self.tasks):
                if path.stem < first.isoformat():
                    self.tasks.pop(path).cancel()
            self.dirty = True
            self.day = today
        for source in SOURCES:
            directory = self.directory(source)
            candidates = set(directory.glob("*.jsonl"))
            candidates.add(streams.day_path(directory, today))
            candidates.add(streams.day_path(directory, today + timedelta(days=1)))
            for path in candidates:
                if path.stem >= first.isoformat() and path not in self.tasks:
                    self.tasks[path] = asyncio.create_task(self.follow(source, path))
        for task in self.tasks.values():
            if task.done():
                task.result()  # Propagate unexpected reader failures to the pipeline.

    async def close(self) -> None:
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)


class Worker:
    def __init__(self, settings: InteractionsConfig, roots: paths.Roots):
        self.config = settings
        self.roots = roots
        self.common = config.load_common(roots)
        self.host = config.host_name(roots)
        self.view = View(
            roots,
            self.common.retention_days,
            calendar_dir=paths.local_roots().state / CALENDAR,
        )
        self.view.load()
        self.boundaries: list[Boundary] = []
        self.zone = local_zone()
        self.detected_at = float("-inf")
        self.waiting_written = False
        self.waiting_message: str | None = None
        self.health = healthfile.HealthFile(
            roots.run / "health/pipeline.json", "pipeline"
        )
        self.diarize = diarize.load(roots)
        self.diarize_task: asyncio.Task | None = None
        self.diarize_tried: set[str] = set()

    def pending(self) -> list[Boundary]:
        data = self.view.data
        now = clock.utc_now()
        stale = self.view.dirty or any(
            e["kind"] == "stop" for e in data["events/capture"]
        )
        if stale and clock.monotonic() - self.detected_at >= DETECT_EVERY_S:
            self.detected_at = clock.monotonic()
            done = data["interactions"]
            # Start at the newest done interaction's start, not its end: it is
            # found again (same ID, skipped as done), and an utterance that
            # overlaps its end after a split is kept for the next one.
            latest = max(done, key=lambda r: r["end"], default=None)
            newest = clock.parse_iso(latest["start"]) if latest else None
            first = now - timedelta(days=self.common.retention_days)
            utterances = [
                u
                for u in data["utterances/ambient"]
                if clock.parse_iso(u["start"]) >= first
                and (newest is None or clock.parse_iso(u["start"]) >= newest)
            ]
            self.boundaries = detect(
                utterances,
                data["events/signals"] + data["events/user"],
                data["coverage"],
                data["events/capture"],
                now,
                self.config,
                channels=audio.channels(self.roots.state),
            )
            self.view.dirty = False
        done_ids = self.view.interactions
        spans = [
            (clock.parse_iso(r["start"]), clock.parse_iso(r["end"]))
            for r in data["interactions"]
        ]
        # A done interaction that straddles the retention start is found again
        # without its first utterances, under a new ID: skip it by its span.
        return [
            b
            for b in self.boundaries
            if b.id not in done_ids
            and not any(s <= b.start and b.end <= e for s, e in spans)
        ]

    def waiting(self, todo: list[Boundary]) -> None:
        old = [
            b
            for b in todo
            if (clock.utc_now() - b.end).total_seconds()
            > self.config.waiting_warn_h * 3600
        ]
        message = None
        if old:
            oldest = min(b.end for b in old).astimezone(self.zone).isoformat()
            message = f"{len(old)} interaction documents waiting since {oldest}"
        # Records wake the loop many times a second: write the fault only when
        # its text changes, not on every step.
        if self.waiting_written and message == self.waiting_message:
            return
        self.waiting_written = True
        self.waiting_message = message
        if message is None:
            self.health.clear("interactions-waiting")
        else:
            self.health.set("interactions-waiting", message)
        self.health.rewrite()

    def take_diarize_task(self) -> asyncio.Task | None:
        """The child process this pass started, once, for the loop to await."""
        task, self.diarize_task = self.diarize_task, None
        return task

    async def _run_diarize(self, boundary: Boundary) -> None:
        try:
            await diarize.ensure(
                boundary,
                self.roots,
                self.host,
                self.diarize,
                self.config,
                semaphore=diarize_lock(),
                health=self.health,
            )
        finally:
            self.diarize_tried.add(boundary.id)

    def voices(
        self, boundary: Boundary, events: list[Record]
    ) -> tuple[bool, Voices | None]:
        """(ready, voices). Not ready while the child process of step 5 runs.

        Returns no voices when diarization is off, when a crash already left a
        document, or when the interaction writes no document at all.
        """
        if not self.diarize.enabled:
            return True, None
        if batch.document_of(boundary, self.roots, self.host, self.zone) is not None:
            return True, None
        if batch.would_skip(
            boundary, self.view.data["text"], events, self.config, self.roots
        ):
            return True, None
        record = diarize.existing(
            self.roots.state,
            boundary.id,
            diarize.channel(self.roots),
            since=boundary.start.date(),
            until=clock.utc_now().date(),
        )
        if record is None and boundary.id not in self.diarize_tried:
            if self.diarize_task is None:
                self.diarize_task = asyncio.create_task(self._run_diarize(boundary))
            return False, None
        if (
            record is not None
            and record.outcome == "failed"
            and boundary.id not in self.diarize_tried
        ):
            # The child of this pass already wrote its own, better message.
            diarize.failed(boundary, record.error or "diarization failed", self.health)
        return True, Voices.of(record)

    def step(self) -> bool:
        todo = self.pending()
        self.waiting(todo)
        if not todo:
            return False
        data = self.view.data
        first = clock.utc_now() - timedelta(days=self.common.retention_days)
        ambient = [u for u in data["utterances/ambient"] if at(u) >= first]
        dictation = [u for u in data["utterances/dictation"] if at(u) >= first]
        if not batch.gate(ambient, dictation, data["text"]):
            return False
        boundary = todo[0]
        done = self.view.finished
        events = data["events/signals"] + data["events/user"]
        try:
            ready, voices = self.voices(boundary, events)
            if not ready:
                # The loop awaits the child, then calls step again to write.
                return True
            batch.process(
                boundary,
                data["text"],
                events,
                self.config,
                self.roots,
                self.host,
                self.zone,
                calendar=data[CALENDAR],
                done=done,
                voices=voices,
            )
        except ValueError as error:
            # A bad document front matter or meeting record: the same inputs
            # fail again, so the interaction is done with no retry.
            self.failed(boundary, error)
        # Include our writes now, without waiting for a follower wakeup.
        today = clock.utc_now().date()
        for source in ("interactions", FINISHED):
            path = streams.day_path(self.roots.state / source, today)
            for record in streams.read_day(path):
                self.view.insert(source, record)
        self.waiting(self.pending())
        return True

    def failed(self, boundary: Boundary, error: Exception) -> None:
        batch.append(
            self.roots.state / "interactions",
            Interaction(
                ts=clock.iso(),
                id=boundary.id,
                start=clock.iso(boundary.start),
                end=clock.iso(boundary.end),
                outcome="failed",
                end_cause=boundary.end_cause,
                meeting=None
                if boundary.meeting is None
                else MeetingRef.model_validate(boundary.meeting),
                error=" ".join(str(error).splitlines()),
            ).model_dump(mode="json"),
        )


async def _cancel(task: asyncio.Task | None) -> None:
    """Stop a diarization task and wait for it, on shutdown too."""
    if task is None:
        return
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


async def run(settings: InteractionsConfig, *, once: bool = False) -> None:
    worker = Worker(settings, paths.roots())
    running: asyncio.Task | None = None
    try:
        while True:
            if not once:
                worker.view.refresh()
            running = worker.take_diarize_task()
            if running is not None:
                await running
                running = None
                continue
            if worker.step():
                # Yield, so a backlog does not starve the other components.
                await asyncio.sleep(0)
                continue
            if once:
                return
            worker.view.changed.clear()
            try:
                async with clock.timeout(5):
                    await worker.view.changed.wait()
            except TimeoutError:
                pass
    finally:
        # A cancelled pass leaves no CPU-bound child behind.
        await _cancel(running)
        await _cancel(worker.take_diarize_task())
        await worker.view.close()
