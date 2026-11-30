"""The runner reports a held event loop and clears it after a quiet minute."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from odsod_daemon.lib import clock, documents, paths
from odsod_daemon.services import runner


class FakeMono:
    """Two calls per tick: the second is 1.5 s late once, then on time."""

    def __init__(self) -> None:
        self.now = 0.0
        self.calls = 0

    def __call__(self) -> float:
        self.calls += 1
        if self.calls == 2:
            self.now += runner.LOOP_TICK_S + 1.5
        elif self.calls > 2 and self.calls % 2 == 0:
            self.now += runner.LOOP_TICK_S
        return self.now


class NoResume:
    at: float | None = None

    def poll(self) -> float | None:
        return None


class OneResume:
    """The first tick spans a resume from suspend."""

    at: float | None = None

    def __init__(self) -> None:
        self.seen = False

    def poll(self) -> float | None:
        if not self.seen:
            self.seen = True
            self.at = 1000.0
        return self.at


def start(
    monkeypatch: pytest.MonkeyPatch, resume: Any
) -> tuple[asyncio.Task[None], asyncio.Event, asyncio.Event]:
    """Run the monitor one tick at a time, under the test's control."""
    monkeypatch.setattr(clock, "monotonic", FakeMono())
    monkeypatch.setattr(clock, "Resume", resume)
    at_tick = asyncio.Event()
    advance = asyncio.Event()

    async def sleep(_seconds: float) -> None:
        at_tick.set()
        await advance.wait()
        advance.clear()

    monkeypatch.setattr(clock, "sleep", sleep)
    return asyncio.create_task(runner._loop_lag("test")), at_tick, advance


def faults(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return documents.read_json(path)["faults"]


async def test_loop_lag_sets_a_fault_and_clears_it(
    temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = paths.roots().run / "health/test.json"
    task, at_tick, advance = start(monkeypatch, NoResume)
    try:
        for tick in range(1, 63):
            await at_tick.wait()
            at_tick.clear()
            if tick == 2:
                assert [fault["code"] for fault in faults(path)] == ["loop-stalled"]
                assert "1.50" in faults(path)[0]["message"]
            if tick == 62:
                assert faults(path) == []
                break
            advance.set()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def test_a_resume_tick_is_not_a_stall(
    temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = paths.roots().run / "health/test.json"
    task, at_tick, advance = start(monkeypatch, OneResume)
    try:
        for _ in range(4):
            await at_tick.wait()
            at_tick.clear()
            assert faults(path) == []
            advance.set()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
