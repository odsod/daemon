"""Read the audio buffer and append utterances before coverage."""

import asyncio
from datetime import UTC, datetime, timedelta

from odsod_daemon.components.segmentation.config import Speech
from odsod_daemon.components.segmentation.cutter import Cutter
from odsod_daemon.components.segmentation.mask import ranges, read_limit
from odsod_daemon.components.segmentation.vad import FRAME, Vad
from odsod_daemon.lib import audio, clock, config, documents, healthfile, paths, streams

# Zeros this long are a capture hole: capture writes a gap from 1 s, and 0.9 s
# leaves room for frame alignment. A shorter run is digital silence: it gets
# probability 0, and the cutter decides (ADR-0012 Frames).
HOLE_S = 0.9
# One pass per channel every 100 ms. Each pass reads status and lists files, so
# a shorter poll costs CPU on battery; frames catch up in a batch.
POLL_S = 0.1


def records(directory, retention_days=None):
    if retention_days is None:
        retention_days = config.load_common().retention_days
    today = clock.utc_now().date()
    return streams.read_days(directory, today - timedelta(days=retention_days), today)


def stamp(seconds: float) -> str:
    return clock.iso(datetime.fromtimestamp(seconds, UTC))


class ChannelRunner:
    def __init__(self, channel: str, speech: Speech):
        self.channel = channel
        self.roots = paths.roots()
        self.settings = speech.segmentation.for_channel(channel)
        self.vad = Vad(self.settings.energy_floor_dbfs)
        self.cursor: float | None = None
        self.cutter: Cutter | None = None
        self.hole: bool | None = None  # Set at the first zero frame of a run.
        self.last_advance = clock.monotonic()
        self.last_covered = 0.0
        self.retention_days = config.load_common().retention_days
        self.masks = []
        self.mask_version = None
        self.was_dictating = False
        self.masks_dirty = True
        self.done = {r["id"] for r in records(self.roots.state / "utterances/ambient")}
        ends = [
            clock.parse_iso(r["end"]).timestamp()
            for stream in ("coverage", "utterances/ambient")
            for r in records(self.roots.state / stream)
            if r["channel"] == channel
        ]
        self.resume = max(ends, default=0.0)

    def append(self, stream: str, record: dict) -> None:
        now = clock.utc_now()
        streams.append(
            streams.day_path(self.roots.state / stream, now.date()),
            {"ts": clock.iso(now), **record},
        )

    def emit(self, cuts) -> None:
        for cut in cuts:
            start, end = stamp(cut.start), stamp(cut.end)
            ident = f"{self.channel}-{start.replace('-', '').replace(':', '')}"
            if ident not in self.done:
                self.append(
                    "utterances/ambient",
                    {
                        "kind": "utterance",
                        "id": ident,
                        "channel": self.channel,
                        "start": start,
                        "end": end,
                        "vad": cut.vad,
                        "cut": cut.reason,
                    },
                )
                self.done.add(ident)
            self.cover(cut.end)

    def cover(self, end: float) -> None:
        if end > self.last_covered:
            self.append(
                "coverage",
                {"kind": "covered", "channel": self.channel, "end": stamp(end)},
            )
            self.last_covered = end

    def advance(self, *, once: bool, mono: float | None = None) -> None:
        if mono is None:
            mono = clock.monotonic()
        files = audio.hour_files(self.roots.state, self.channel)
        if not files:
            return
        oldest = audio._parse_hour(files[0]).timestamp()
        if self.cursor is None:
            self.cursor = max(oldest, self.resume)
            self.cutter = Cutter(self.settings, self.cursor)
        assert self.cutter is not None
        newest_dt = audio.covered_until(self.roots.state, self.channel)
        assert newest_dt is not None
        newest = newest_dt.timestamp()
        status_path = self.roots.run / "status.json"
        status = documents.read_json(status_path) if status_path.exists() else {}
        limit = (
            read_limit(newest, clock.wall(), status, once=once)
            if self.channel == "mic"
            else newest
        )
        dictating = status.get("mode") == "dictating"
        if self.was_dictating and not dictating:
            self.masks_dirty = True
        self.was_dictating = dictating
        if self.channel == "mic" and self.cursor < limit:
            directory = self.roots.state / "utterances/dictation"
            version = [
                (file.name, file.stat().st_size, file.stat().st_mtime_ns)
                for file in sorted(directory.glob("*.jsonl"))
            ]
            if self.masks_dirty or version != self.mask_version:
                # Read to the end before crossing a released dictation hold.
                self.masks = ranges(records(directory, self.retention_days))
                self.mask_version = version
                self.masks_dirty = False
        masks = self.masks
        idle = mono - self.last_advance >= self.settings.idle_close_s
        advanced = False
        while self.cursor < limit:
            # Derive frame ends from integer samples, not accumulated float steps.
            # Snap the cursor too: an idle stop leaves it at a wall time between
            # two samples, and the cut then rounds its start down while the end
            # rounds up, one sample past the frame.
            sample = round((self.cursor - oldest) * audio.SAMPLE_RATE)
            self.cursor = oldest + sample / audio.SAMPLE_RATE
            if self.cursor >= limit:
                break
            end = min(limit, oldest + (sample + FRAME) / audio.SAMPLE_RATE)
            if (
                not (once or idle)
                and end - self.cursor < FRAME / audio.SAMPLE_RATE - 0.000001
            ):
                break
            overlap = next(
                ((a, b) for a, b in masks if a < end and b > self.cursor), None
            )
            if overlap:
                a, b = overlap
                if a > self.cursor:
                    end = a
                else:
                    self.emit(self.cutter.boundary(self.cursor, "mask"))
                    self.cursor = min(b, limit)
                    self.cutter.floor = self.cursor
                    self.vad.reset()
                    advanced = True
                    continue
            pcm = audio.cut(
                self.roots.state,
                self.channel,
                datetime.fromtimestamp(self.cursor, UTC),
                datetime.fromtimestamp(end, UTC),
            )
            if not any(pcm):
                if self.hole is None:
                    self.hole = self.zeros_until(self.cursor + HOLE_S, limit, once)
                if self.hole is None:
                    break  # Wait until the audio shows if this is a hole.
                if self.hole:
                    self.emit(self.cutter.boundary(self.cursor, "end-of-audio"))
                    jump = self.next_hour(self.cursor, limit)
                    self.cursor = end if jump is None else jump
                    self.cutter.floor = self.cursor
                else:
                    self.emit(self.cutter.feed(self.cursor, end, 0.0))
                    self.cursor = end
                self.vad.reset()
            else:
                self.hole = None
                self.emit(self.cutter.feed(self.cursor, end, self.vad.probability(pcm)))
                self.cursor = end
            advanced = True
            safe = self.cutter.safe_end
            if safe - self.last_covered >= 60:
                self.cover(safe)
        if advanced:
            self.last_advance = mono
        if once or idle:
            self.emit(self.cutter.boundary(self.cursor, "end-of-audio"))
            self.cover(self.cursor)

    def next_hour(self, cursor: float, limit: float) -> float | None:
        """The start of the next hour file, or ``limit``; None inside a file.

        A hole that spans a missing hour file is crossed in one step. Zeros
        inside an existing file stay frame by frame, so its silence is read.
        """
        moment = datetime.fromtimestamp(cursor, UTC)
        if audio.hour_file(self.roots.state, self.channel, moment).exists():
            return None
        hour = audio.hour_start(moment)
        for path in audio.hour_files(self.roots.state, self.channel):
            start = audio._parse_hour(path)
            if start > hour:
                return min(start.timestamp(), limit)
        return limit

    def zeros_until(self, horizon: float, limit: float, once: bool) -> bool | None:
        """True when the audio stays zero up to horizon, or to the end in once.

        None when live audio does not reach horizon yet: decide on a later pass.
        """
        assert self.cursor is not None
        if horizon > limit and not once:
            return None
        pcm = audio.cut(
            self.roots.state,
            self.channel,
            datetime.fromtimestamp(self.cursor, UTC),
            datetime.fromtimestamp(min(horizon, limit), UTC),
        )
        return not any(pcm)


async def _channel(channel: str, speech: Speech, *, once: bool) -> None:
    worker = ChannelRunner(channel, speech)
    while True:
        await asyncio.to_thread(worker.advance, once=once, mono=clock.monotonic())
        if once:
            return
        await clock.sleep(POLL_S)


async def _heartbeat() -> None:
    while True:
        # Reload on the event loop so inference faults keep their own keys.
        healthfile.HealthFile(
            paths.roots().run / "health/speech.json", "speech"
        ).rewrite()
        await clock.sleep(60)


async def run(speech: Speech, *, once: bool = False) -> None:
    async with asyncio.TaskGroup() as group:
        for channel in audio.CHANNELS:
            group.create_task(_channel(channel, speech, once=once))
        if not once:
            group.create_task(_heartbeat())
