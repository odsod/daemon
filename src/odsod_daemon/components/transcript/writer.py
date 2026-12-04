"""Follow input streams and append complete lines with their checkpoint keys."""

import asyncio
import logging
import os
from datetime import date, datetime, timedelta
from pathlib import Path

from odsod_daemon.components.transcript import days, echo, gaps, lines
from odsod_daemon.components.transcript.config import TranscriptConfig, local_zone
from odsod_daemon.components.transcript.contract import (
    FinishedTranscript,
    Header,
    LineRecord,
    parse_file,
)
from odsod_daemon.lib import audio, clock, config, documents, paths, streams

INPUTS = (
    "text",
    "events/signals",
    "events/user",
    "events/capture",
    "utterances/ambient",
    "utterances/dictation",
    "coverage",
)
log = logging.getLogger(__name__)


class Writer:
    def __init__(self, settings: TranscriptConfig):
        self.settings = settings
        self.roots = paths.roots()
        common = config.load_common()
        self.host = config.host_name()
        self.retention = common.retention_days
        self.zone = local_zone()
        self.directory = self.roots.state / "documents/transcripts"
        self.closed = {
            record["document"]
            for file in (self.roots.state / "finished/transcript").glob("*.jsonl")
            for record in streams.read_day(file)
        }
        self.keys: dict[date, set[str]] = {}
        # Echo drops are final: decide each once, not on every flush.
        self.dropped: dict[date, set[str]] = {}
        self.logged: set[str] = set()
        # ADR-0015 "Main loop": each new record goes to the pure parts once.
        # The writer keeps what it has read and the lines that wait.
        self.paths = {stream: self.roots.state / stream for stream in INPUTS}
        self.window = streams.Window(self.paths.values(), self.retention + 1)
        self.waiting: list[dict] = []
        self.days: set[date] = set()
        self.coverage: dict[str, datetime] = {}
        self.recover()

    @property
    def inputs(self) -> dict[str, list[dict]]:
        return {
            stream: self.window.records[path] for stream, path in self.paths.items()
        }

    def read(self, now: datetime) -> dict[str, list[dict]]:
        """Add the new input records to the window and return them."""
        new, reset = self.window.read(now)
        if reset:
            # A new day or a replaced file: read the window again from the
            # start, as a restart does.
            self.waiting.clear()
            self.days.clear()
            self.coverage.clear()
        return {stream: new[path] for stream, path in self.paths.items()}

    def path(self, day: date) -> Path:
        return self.directory / f"{day.isoformat()}-{self.host}.jsonl"

    def recover(self) -> None:
        for path in self.directory.glob(f"*-{self.host}.jsonl"):
            if path.name in self.closed:
                continue
            data = path.read_bytes()
            if not data.endswith(b"\n"):
                data = data[: data.rfind(b"\n") + 1]
                with path.open("r+b") as handle:
                    handle.truncate(len(data))
            day = date.fromisoformat(path.name[:10])
            self.keys[day] = {line.id for line in parse_file(data.decode())}

    def _day(self, line: LineRecord) -> date:
        return clock.parse_iso(line.start).astimezone(self.zone).date()

    def append(self, line: LineRecord) -> None:
        day = self._day(line)
        path = self.path(day)
        if path.name in self.closed:
            if line.id not in self.logged:
                log.info(
                    "ignore line %s for finished transcript %s", line.id, path.name
                )
                self.logged.add(line.id)
            return
        keys = self.keys.setdefault(day, set())
        if line.id in keys:
            return
        if not path.exists() or path.stat().st_size == 0:
            documents.write(
                path,
                Header(
                    host=self.host,
                    date=day.isoformat(),
                    timezone=self.zone.key,
                ).model_dump_json()
                + "\n",
            )
        data = (line.model_dump_json() + "\n").encode()
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            if os.write(fd, data) != len(data):
                raise OSError("partial transcript line write")
        finally:
            os.close(fd)
        keys.add(line.id)

    def flush(self, now: datetime | None = None) -> None:
        now = now or clock.utc_now()
        new = self.read(now)
        inputs = self.inputs
        texts = inputs["text"]
        utterances = inputs["utterances/ambient"] + inputs["utterances/dictation"]
        channels = audio.channels(self.roots.state)
        off = gaps.ranges(inputs["events/capture"], now)
        coverage = self.coverage
        for record in new["coverage"]:
            channel, end = record["channel"], clock.parse_iso(record["end"])
            coverage[channel] = max(coverage.get(channel, end), end)
        echo_index: echo.Index | None = None
        candidates: list[tuple[datetime, LineRecord]] = []
        held: set[date] = set()
        for record in new["utterances/ambient"] + new["utterances/dictation"]:
            self.days.add(clock.parse_iso(record["start"]).astimezone(self.zone).date())
        # A line is final once it is written, dropped or ignored: only a held
        # line waits for the next flush.
        waiting = sorted(
            self.waiting + new["text"] + new["events/user"] + new["events/signals"],
            key=lambda r: r["ts"],
        )
        self.waiting = []
        for record in waiting:
            line = lines.from_record(record, self.zone)
            if line is None:
                continue
            day = self._day(line)
            self.days.add(day)
            if line.id in self.keys.get(day, set()) or line.id in self.dropped.get(
                day, set()
            ):
                continue
            # A finished day takes no lines (append ignores them): skip the check.
            if line.tag == "mic" and self.path(day).name not in self.closed:
                if echo_index is None:
                    echo_index = echo.index(utterances, texts)
                decision = echo.decide(
                    record,
                    echo_index,
                    coverage,
                    now,
                    self.settings,
                    channels=channels,
                )
                if decision == "drop":
                    self.dropped.setdefault(day, set()).add(line.id)
                    continue
                capped = now >= days.bounds(day, self.zone)[1] + timedelta(
                    hours=self.settings.finish_cap_h
                )
                if decision == "hold" and not capped:
                    held.add(day)
                    self.waiting.append(record)
                    continue
            candidates.append((clock.parse_iso(record["ts"]), line))
        relevant = set(self.keys) | self.days
        for line in gaps.lines(
            off,
            inputs["events/user"],
            inputs["events/capture"],
            self.settings,
            self.zone,
        ):
            relevant.add(self._day(line))
            # A gap arrives when it closes, after already-arrived speech and events.
            candidates.append((now, line))
        cutoff = now.astimezone(self.zone).date() - timedelta(days=self.retention)
        for _, line in sorted(candidates, key=lambda pair: pair[0]):
            if self._day(line) >= cutoff:
                self.append(line)
        for day in sorted(relevant):
            if day < cutoff or self.path(day).name in self.closed:
                continue
            pending = days.missing(day, self.zone, utterances, texts)
            decision = days.finish(
                day,
                self.zone,
                now,
                coverage,
                off,
                pending,
                day in held,
                self.settings,
                channels=channels,
            )
            if decision is None:
                continue
            if decision == "cap":
                for line in days.capped_lines(pending, self.zone):
                    self.append(line)
            if not self.path(day).exists():
                continue
            record = FinishedTranscript(
                ts=clock.iso(now),
                document=self.path(day).name,
                day=day.isoformat(),
                capped=decision == "cap",
            )
            streams.append(
                streams.day_path(self.roots.state / "finished/transcript", now.date()),
                record.model_dump(mode="json"),
            )
            self.closed.add(record.document)


async def _follow(path: Path, wake: asyncio.Event) -> None:
    async for _ in streams.follow(path, start_at_end=False):
        wake.set()


async def run(settings: TranscriptConfig, *, once: bool = False) -> None:
    writer = Writer(settings)
    if once:
        writer.flush()
        return
    wake = asyncio.Event()
    watched_day = None
    watchers: list[asyncio.Task] = []
    try:
        while True:
            today = clock.utc_now().date()
            if watched_day != today:
                for task in watchers:
                    task.cancel()
                await asyncio.gather(*watchers, return_exceptions=True)
                watchers = [
                    asyncio.create_task(
                        _follow(
                            streams.day_path(writer.roots.state / stream, day), wake
                        )
                    )
                    for stream in INPUTS
                    for day in (today, today + timedelta(days=1))
                ]
                watched_day = today
            wake.clear()
            writer.flush()
            try:
                async with clock.timeout(1):
                    await wake.wait()
            except TimeoutError:
                pass
            # Surface a failed follower instead of silently losing wakeups.
            for task in watchers:
                if task.done():
                    task.result()
    finally:
        for task in watchers:
            task.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
