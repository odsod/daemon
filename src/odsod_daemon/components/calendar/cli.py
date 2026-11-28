"""``odsodctl calendar check``: the wallet, the fetch and the next 24 h.

One line per configured source. It never prints the URL, a URL path or an
event title, and it writes nothing: no stream and no health file
(ADR-0025 "Components").
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import typer
from pydantic import BaseModel, Field

from odsod_daemon.components.calendar import feed, service, wallet
from odsod_daemon.components.calendar.config import CalendarConfig, CalendarSource
from odsod_daemon.lib import cli, clock, config, paths

app = typer.Typer(add_completion=False)

WINDOW = timedelta(hours=24)
NONE = "-"


class SourceCheck(BaseModel):
    name: str
    wallet: wallet.State
    fetch: str
    events: int | None = None
    ok: bool = False


class CheckReport(BaseModel):
    sources: list[SourceCheck] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(source.ok for source in self.sources)


def render(report: CheckReport) -> str:
    if not report.sources:
        return "no calendar sources configured"
    return "\n".join(
        f"{source.name}: wallet {source.wallet}; fetch {source.fetch}; "
        f"occurrences next 24 h: {NONE if source.events is None else source.events}"
        for source in report.sources
    )


async def check_all(
    settings: CalendarConfig, *, now: float | None = None
) -> CheckReport:
    moment = clock.wall() if now is None else now
    start = datetime.fromtimestamp(moment, UTC)
    end = start + WINDOW
    return CheckReport(
        sources=[await check_source(source, start, end) for source in settings.sources]
    )


async def check_source(
    source: CalendarSource, start: datetime, end: datetime
) -> SourceCheck:
    secret = await asyncio.to_thread(wallet.lookup, source.name)
    if secret.state != "found" or not secret.url:
        return SourceCheck(name=source.name, wallet=secret.state, fetch=NONE)
    url = secret.url
    if service.invalid(url):
        return SourceCheck(
            name=source.name, wallet="found", fetch=service.INVALID.reason
        )
    try:
        data = await asyncio.to_thread(service.fetch, url)
    except httpx.InvalidURL:
        # httpx is stricter than urlsplit: a bad port, a control character.
        return SourceCheck(
            name=source.name, wallet="found", fetch=service.INVALID.reason
        )
    except httpx.HTTPError as error:
        return SourceCheck(
            name=source.name, wallet="found", fetch=service.fetch_reason(error)
        )
    try:
        found = await asyncio.to_thread(feed.events, data, source, start, end)
    except feed.FeedError:
        return SourceCheck(name=source.name, wallet="found", fetch=service.PARSE.reason)
    return SourceCheck(
        name=source.name, wallet="found", fetch="ok", events=len(found), ok=True
    )


@app.command("check")
def check_command(
    as_json: bool = typer.Option(False, "--json", help="Print one JSON document."),
) -> None:
    """Check the wallet, the fetch and the next 24 h of each source."""
    roots = paths.roots()
    settings = config.section("calendar", CalendarConfig, roots=roots)
    report = asyncio.run(check_all(settings))
    cli.emit(report, as_json=as_json, text=render)
    if not report.ok:
        raise typer.Exit(1)
