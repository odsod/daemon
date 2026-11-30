"""The queue keeps one set of watch tasks, also across UTC day changes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from odsod_daemon.components.transcription.queue import Inbox
from odsod_daemon.lib import clock


async def test_inbox_refresh_drops_cancelled_watch_tasks(tmp_path, monkeypatch) -> None:
    now = [datetime(2026, 11, 23, 12, tzinfo=UTC)]
    monkeypatch.setattr(clock, "utc_now", lambda: now[0])

    async def watch(self, path):
        await asyncio.Event().wait()

    monkeypatch.setattr(Inbox, "watch", watch)
    async with Inbox([tmp_path]) as inbox:
        for _ in range(10):
            now[0] += timedelta(days=1)
            inbox.refresh()
            await asyncio.sleep(0)
        assert len(inbox.tasks) <= 4
