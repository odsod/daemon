"""Poll, restart rebuild, the 1 h Warning and its clear against a fake feed."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from odsod_daemon.components import calendar as component
from odsod_daemon.components.calendar import wallet
from odsod_daemon.components.calendar.config import (
    CalendarConfig,
    CalendarSource,
)
from odsod_daemon.components.calendar.service import Calendar, Lookup
from odsod_daemon.lib import clock, documents, paths, streams

TESTDATA = Path(__file__).parent / "testdata"
# 2026-12-01T00:00Z: the window holds the Teams call and the moved weekly.
START = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
POLL_S = 300
WORK = CalendarSource(name="work", owner_emails=["owner@example.com"])
PERSONAL = CalendarSource(name="personal")
EMPTY = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Example//EN\r\nEND:VCALENDAR\r\n"


class FakeFeed:
    """Serve iCal files on 127.0.0.1; a status or a redirect fails the fetch."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {
            "secret.ics": (TESTDATA / "weekly.ics").read_bytes()
        }
        self.statuses: dict[str, int] = {}
        self.redirects: dict[str, str] = {}
        self.gets = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                outer.gets += 1
                name = urlsplit(self.path).path.lstrip("/")
                target = outer.redirects.get(name)
                if target is not None:
                    self.send_response(302)
                    self.send_header("location", target)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return
                data = outer.files.get(name)
                status = outer.statuses.get(name, 200 if data is not None else 404)
                self.send_response(status)
                self.send_header("content-length", str(len(data or b"")))
                self.end_headers()
                self.wfile.write(data or b"")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def url(self, name: str = "secret.ics") -> str:
        port = self.server.server_address[1]
        return f"http://127.0.0.1:{port}/{name}?token=x"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def fake_feed() -> Iterator[FakeFeed]:
    server = FakeFeed()
    try:
        yield server
    finally:
        server.close()


def make(lookup: Lookup, *sources: CalendarSource, **fields: Any) -> Calendar:
    settings = CalendarConfig(
        sources=list(sources) or [WORK],
        poll_s=POLL_S,
        unavailable_s=3600,
        **fields,
    )
    return Calendar(settings, roots=paths.roots(), lookup=lookup)


def found(url: str) -> Calendar:
    return make(lambda name: wallet.Secret("found", url))


def records(root: Path) -> list[dict[str, Any]]:
    directory = root / "state" / "events" / "calendar"
    return [
        record
        for path in sorted(directory.glob("*.jsonl"))
        for record in streams.read_day(path)
    ]


def faults(root: Path) -> list[dict[str, Any]]:
    path = root / "run" / "health" / "pipeline.json"
    if not path.exists():
        return []
    document = documents.read_json(path)
    return [f for f in document["faults"] if f["code"] == "calendar-unavailable"]


async def test_one_poll_writes_the_window_and_a_second_writes_nothing(
    fake_feed: FakeFeed, temp_root: Path
) -> None:
    service = found(fake_feed.url())
    await service.start(START)
    await service.poll(START)

    written = records(temp_root)
    assert [record["title"] for record in written] == [
        "Teams call",
        "Weekly sync (moved)",
    ]
    assert [record["status"] for record in written] == ["confirmed", "confirmed"]
    assert written[1]["occurrence"] == clock.iso(datetime(2026, 12, 1, 13, tzinfo=UTC))
    assert written[1]["start"] == clock.iso(datetime(2026, 12, 1, 15, tzinfo=UTC))
    assert written[0]["conference"] == "19:meeting_MDEyMzQ1@thread.v2"
    assert "http" not in json.dumps(written)
    assert fake_feed.gets == 1

    await service.poll(START + POLL_S)
    assert records(temp_root) == written
    assert fake_feed.gets == 2


async def test_a_second_source_never_cancels_the_first(
    fake_feed: FakeFeed, temp_root: Path
) -> None:
    """Each source keeps its own state; a failing one cancels nothing."""
    fake_feed.files["work.ics"] = fake_feed.files["secret.ics"]
    fake_feed.files["personal.ics"] = (TESTDATA / "personal.ics").read_bytes()
    service = make(
        lambda name: wallet.Secret("found", fake_feed.url(f"{name}.ics")),
        WORK,
        PERSONAL,
    )
    await service.start(START)
    await service.poll(START)

    written = records(temp_root)
    assert [record["title"] for record in written] == [
        "Teams call",
        "Weekly sync (moved)",
        "Dentist",
    ]
    assert {record["source"] for record in written} == {"work", "personal"}
    assert all(record["status"] == "confirmed" for record in written)

    # The same feeds again: no churn between the sources.
    await service.poll(START + POLL_S)
    assert records(temp_root) == written

    # Personal fails: work keeps its state and nothing is cancelled.
    fake_feed.statuses["personal.ics"] = 500
    await service.poll(START + 2 * POLL_S)
    assert records(temp_root) == written

    # Personal comes back without its event: only that event is cancelled.
    fake_feed.statuses.pop("personal.ics")
    fake_feed.files["personal.ics"] = EMPTY
    await service.poll(START + 3 * POLL_S)
    written = records(temp_root)
    assert len(written) == 4
    assert written[-1]["source"] == "personal"
    assert written[-1]["status"] == "cancelled"
    assert all(
        record["status"] == "confirmed"
        for record in written
        if record["source"] == "work"
    )


async def test_a_restart_rebuilds_the_state_from_the_own_stream(
    fake_feed: FakeFeed, temp_root: Path
) -> None:
    first = found(fake_feed.url())
    await first.start(START)
    await first.poll(START)
    before = records(temp_root)
    assert len(before) == 2

    # A new process: the same feed gives no new record.
    second = found(fake_feed.url())
    await second.start(START + 600)
    await second.poll(START + 600)
    assert records(temp_root) == before

    # A title change is found against the rebuilt state.
    fake_feed.files["secret.ics"] = (
        (TESTDATA / "weekly.ics")
        .read_bytes()
        .replace(b"SUMMARY:Teams call", b"SUMMARY:Teams call (moved)")
    )
    await second.poll(START + 900)
    written = records(temp_root)
    assert len(written) == 3
    assert written[-1]["title"] == "Teams call (moved)"
    assert written[-1]["status"] == "confirmed"


async def test_a_restart_reads_records_written_before_the_window(
    fake_feed: FakeFeed, temp_root: Path
) -> None:
    """A record enters the stream up to window_ahead_h before its start."""
    fake_feed.files["secret.ics"] = (TESTDATA / "ahead.ics").read_bytes()
    early = datetime(2026, 12, 1, 2, 30, tzinfo=UTC).timestamp()
    late = datetime(2026, 12, 4, 1, tzinfo=UTC).timestamp()
    first = found(fake_feed.url())
    await first.start(early)
    await first.poll(early)
    before = records(temp_root)
    assert [record["title"] for record in before] == ["Ahead"]
    assert clock.parse_iso(before[0]["ts"]).date().isoformat() == "2026-12-01"

    second = found(fake_feed.url())
    await second.start(late)
    await second.poll(late)
    assert records(temp_root) == before


async def test_a_removed_occurrence_inside_the_window_is_cancelled(
    fake_feed: FakeFeed, temp_root: Path
) -> None:
    service = found(fake_feed.url())
    await service.start(START)
    await service.poll(START)
    assert len(records(temp_root)) == 2

    fake_feed.files["secret.ics"] = (TESTDATA / "weekly-no-teams.ics").read_bytes()
    await service.poll(START + POLL_S)
    written = records(temp_root)
    assert len(written) == 3
    assert written[-1]["title"] == "Teams call"
    assert written[-1]["status"] == "cancelled"

    # A cancelled occurrence is not cancelled again.
    await service.poll(START + 2 * POLL_S)
    assert len(records(temp_root)) == 3


async def test_an_hour_without_a_fetch_warns_and_a_fetch_clears_it(
    fake_feed: FakeFeed, temp_root: Path
) -> None:
    fake_feed.statuses["secret.ics"] = 500
    service = found(fake_feed.url())
    await service.start(START)
    await service.poll(START)
    assert faults(temp_root) == []

    await service.poll(START + 3600)
    fault = faults(temp_root)[0]
    assert fault["key"] == "work"
    assert "`work`" in fault["message"]
    assert "1 h" in fault["message"]
    assert "HTTP 500" in fault["message"]
    assert fault["fix"] is None

    fake_feed.statuses.pop("secret.ics")
    await service.poll(START + 3900)
    assert faults(temp_root) == []
    assert len(records(temp_root)) == 2


async def test_a_changed_reason_updates_the_fault_and_keeps_since(
    temp_root: Path,
) -> None:
    secret = [wallet.Secret("locked")]
    service = make(lambda name: secret[0])
    await service.start(START)
    await service.poll(START + 3600)
    first = faults(temp_root)[0]
    assert "KDE Wallet locked" in first["message"]
    assert first["fix"] == "Unlock KDE Wallet."

    secret[0] = wallet.Secret("missing")
    await service.poll(START + 3900)
    second = faults(temp_root)[0]
    assert "secret missing" in second["message"]
    assert "secret-tool store" in second["fix"]
    assert second["since"] == first["since"]


async def test_the_fault_survives_a_restart_until_a_fetch(
    fake_feed: FakeFeed, temp_root: Path
) -> None:
    fake_feed.statuses["secret.ics"] = 503
    broken = found(fake_feed.url())
    await broken.start(START)
    await broken.poll(START + 7200)
    assert faults(temp_root)

    restarted = found(fake_feed.url())
    await restarted.start(START + 7500)
    assert faults(temp_root)
    fake_feed.statuses.pop("secret.ics")
    await restarted.poll(START + 7500)
    assert faults(temp_root) == []


@pytest.mark.parametrize(
    ("secret", "reason", "fix"),
    [
        (
            wallet.Secret("locked"),
            "KDE Wallet locked",
            "Unlock KDE Wallet.",
        ),
        (
            wallet.Secret("missing"),
            "secret missing",
            "secret-tool store",
        ),
        (
            wallet.Secret("found", "not a url"),
            "invalid URL",
            "Store the address again.",
        ),
    ],
)
async def test_a_wallet_problem_names_the_reason_and_the_fix(
    fake_feed: FakeFeed,
    temp_root: Path,
    secret: wallet.Secret,
    reason: str,
    fix: str,
) -> None:
    service = make(lambda name: secret)
    await service.start(START)
    await service.poll(START + 7200)

    fault = faults(temp_root)[0]
    assert reason in fault["message"]
    assert fix in fault["fix"]
    assert fake_feed.gets == 0
    assert records(temp_root) == []


async def test_no_log_record_at_debug_holds_the_url(
    fake_feed: FakeFeed, temp_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-11: the secret address never reaches a log, a record or health."""
    caplog.set_level(logging.DEBUG)
    service = found(fake_feed.url("secret.ics"))
    await service.start(START)
    await service.poll(START)

    fake_feed.statuses["secret.ics"] = 403
    await service.poll(START + POLL_S)

    fake_feed.statuses.pop("secret.ics")
    fake_feed.redirects["redirect.ics"] = fake_feed.url("secret.ics")
    redirected = found(fake_feed.url("redirect.ics"))
    await redirected.start(START)
    await redirected.poll(START)

    health = temp_root / "run" / "health" / "pipeline.json"
    written = records(temp_root)
    assert len(written) == 2
    # The redirect was followed: the first feed, the 403, the 302 and the GET.
    assert fake_feed.gets == 4
    for text in (
        caplog.text,
        health.read_text() if health.exists() else "",
        json.dumps(written),
    ):
        for secret_part in ("secret.ics", "redirect.ics", "token"):
            assert secret_part not in text


async def test_no_sources_idles(temp_root: Path) -> None:
    await component.run(CalendarConfig())
    assert not (temp_root / "run" / "health" / "pipeline.json").exists()
    assert not (temp_root / "state" / "events" / "calendar").exists()


async def test_once_polls_once_and_returns(fake_feed: FakeFeed) -> None:
    service = found(fake_feed.url())
    await service.run(once=True)
    assert fake_feed.gets == 1
