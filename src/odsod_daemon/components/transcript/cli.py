"""Read one local day's transcript as text or JSON."""

import re
import shlex
import subprocess
import sys
from datetime import date, time
from zoneinfo import ZoneInfo

import typer
from pydantic import BaseModel, Field

from odsod_daemon.components.transcript.config import local_zone
from odsod_daemon.components.transcript.contract import (
    Header,
    LineRecord,
    format_text,
    parse_file,
    parse_header,
)
from odsod_daemon.lib import cli, clock, config, paths, streams

app = typer.Typer(
    invoke_without_command=True, context_settings={"allow_interspersed_args": True}
)

TIME = re.compile(r"\d{2}:\d{2}(?::\d{2})?")


class TranscriptResult(BaseModel):
    day: str
    host: str
    finished: bool
    lines: list[LineRecord] = Field(default_factory=list)


@app.callback()
def transcript(
    day: str | None = typer.Option(None, "--day"),
    from_time: str | None = typer.Option(None, "--from", help="Local HH:MM[:SS]"),
    to_time: str | None = typer.Option(None, "--to", help="Local HH:MM[:SS]"),
    as_json: bool = typer.Option(False, "--json"),
    host: str | None = typer.Option(None, "--host", help="A satellite's host root"),
) -> None:
    selected = _day(day)
    lower = _clock(from_time, "--from")
    upper = _clock(to_time, "--to")
    common = config.load_common()
    if host is None and common.role == "satellite":
        # ADR-0024: the base makes this host's transcript.
        assert common.base is not None
        command = ["odsodctl", "transcript", "--host", common.host]
        for option, value in (
            ("--day", day),
            ("--from", from_time),
            ("--to", to_time),
        ):
            if value is not None:
                command += [option, value]
        command += ["--json"] if as_json else []
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                common.base,
                "--",
                *(shlex.quote(part) for part in command),
            ],
            check=False,
        )
        sys.exit(result.returncode)
    if host is not None and host != common.host:
        with paths.host(host):
            _show(selected, lower, upper, as_json)
        return
    _show(selected, lower, upper, as_json)


def _day(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise typer.BadParameter("use YYYY-MM-DD", param_hint="--day") from error


def _clock(value: str | None, param: str) -> time | None:
    if value is None:
        return None
    try:
        if TIME.fullmatch(value) is None:
            raise ValueError(value)
        return time.fromisoformat(value)
    except ValueError as error:
        raise typer.BadParameter("use HH:MM or HH:MM:SS", param_hint=param) from error


def _in_slice(
    line: LineRecord, day: date, lower: time | None, upper: time | None, zone: ZoneInfo
) -> bool:
    """Compare wall-clock (date, time): a fixed instant is wrong at a DST edge."""
    local = clock.parse_iso(line.start).astimezone(zone)
    moment = (local.date(), local.time())
    return (lower is None or moment >= (day, lower)) and (
        upper is None or moment < (day, upper)
    )


def _show(
    selected: date | None,
    lower: time | None,
    upper: time | None,
    as_json: bool,
) -> None:
    if selected is None:
        selected = clock.utc_now().astimezone(local_zone()).date()
    roots = paths.roots()
    host = config.host_name()
    name = f"{selected.isoformat()}-{host}.jsonl"
    path = roots.state / "documents/transcripts" / name
    text = path.read_text() if path.exists() else ""
    header: Header | None = parse_header(text)
    names = header.timezone if header else "local"
    zone = local_zone() if names == "local" else ZoneInfo(names)
    lines = sorted(
        (
            line
            for line in parse_file(text)
            if _in_slice(line, selected, lower, upper, zone)
        ),
        key=lambda line: clock.parse_iso(line.start),
    )
    if not as_json:
        output = "\n".join(format_text(line) for line in lines)
        if output:
            typer.echo(output)
        return
    finished = any(
        record["document"] == name
        for file in (roots.state / "finished/transcript").glob("*.jsonl")
        for record in streams.read_day(file)
    )
    result = TranscriptResult(
        day=selected.isoformat(), host=host, finished=finished, lines=lines
    )
    cli.emit(result, as_json=True, text=lambda _: "")
