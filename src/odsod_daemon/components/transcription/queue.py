"""Pending records in priority order, with stream wakeups for live workers."""

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from pathlib import Path

from odsod_daemon.components.segmentation.runner import records
from odsod_daemon.lib import clock, streams


def pending(
    inputs: list[dict], outputs: list[dict], *, field: str = "id"
) -> list[dict]:
    done = {r["input"] for r in outputs}
    unique = {r[field]: r for r in inputs if r[field] not in done}
    return sorted(
        unique.values(), key=lambda r: (r.get("channel") != "dic", r["start"], r[field])
    )


class Backlog:
    """The available inputs of a window, updated from new records only.

    A worker dequeues one item at a time. It keeps the done ids of its outputs
    and the inputs that wait, so it reads only the records added since the last
    item. A reset (a new day or a replaced file) rebuilds both from the window.
    """

    def __init__(
        self,
        inputs: list[Path],
        output: Path,
        *,
        days: int,
        field: str = "id",
        keep: Callable[[dict], bool] | None = None,
    ) -> None:
        self.inputs = inputs
        self.output = output
        self.field = field
        self.keep = keep
        self.window = streams.Window([*inputs, output], days)
        self.done: set[str] = set()
        self.items: dict[str, dict] = {}

    def read(self, now: datetime) -> list[dict]:
        """Read new records and return the pending inputs in queue order."""
        new, reset = self.window.read(now)
        if reset:
            self.done = set()
            self.items = {}
            self._add(self.output, self.window.records[self.output])
            for directory in self.inputs:
                self._add(directory, self.window.records[directory])
        else:
            self._add(self.output, new[self.output])
            for directory in self.inputs:
                self._add(directory, new[directory])
        return sorted(
            self.items.values(),
            key=lambda r: (r.get("channel") != "dic", r["start"], r[self.field]),
        )

    def _add(self, directory: Path, records: list[dict]) -> None:
        if directory == self.output:
            for record in records:
                self.done.add(record["input"])
                self.items.pop(record["input"], None)
            return
        for record in records:
            if self.keep is not None and not self.keep(record):
                continue
            key = record[self.field]
            if key not in self.done:
                self.items[key] = record


class Inbox(AbstractAsyncContextManager):
    """Wake for input writes. A timer covers midnight and missed notifications."""

    def __init__(self, directories: list[Path]):
        self.directories = directories
        self.event = asyncio.Event()
        self.tasks: list[asyncio.Task] = []
        self.day = None

    async def __aenter__(self):
        self.refresh()
        return self

    def refresh(self) -> None:
        # Drop tasks that an earlier rollover cancelled.
        self.tasks = [task for task in self.tasks if not task.done()]
        today = clock.utc_now().date()
        if self.day == today:
            return
        for task in self.tasks:
            task.cancel()
        self.day = today
        self.tasks += [
            asyncio.create_task(self.watch(streams.day_path(directory, day)))
            for directory in self.directories
            for day in (today, today + timedelta(days=1))
        ]

    async def watch(self, path: Path):
        async for _ in streams.follow(path, start_at_end=False):
            self.event.set()

    def prepare(self) -> None:
        self.refresh()
        self.event.clear()

    async def wait(self) -> None:
        try:
            async with clock.timeout(2):
                await self.event.wait()
        except TimeoutError:
            pass

    async def __aexit__(self, *args):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


__all__ = ["Backlog", "Inbox", "pending", "records"]
