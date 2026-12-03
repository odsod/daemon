"""``odsodctl diarize`` and ``odsodctl voices`` (ADR-0028)."""

from __future__ import annotations

from typing import Annotated

import typer
from pydantic import BaseModel, Field

from odsod_daemon.components.diarization import models, pipeline, voices
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.contract import DiarizationRecord
from odsod_daemon.lib import cli as output
from odsod_daemon.lib import clock, config

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Diarize an interaction channel and keep the voice samples.",
)
voices_app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Inspect and delete the stored voice samples.",
)


class SetupResult(BaseModel):
    directory: str
    ready: bool
    changes: list[str] = Field(default_factory=list)


class VoiceRow(BaseModel):
    name: str
    owner_samples: int = 0
    owner_s: float = 0
    signal_samples: int = 0
    signal_s: float = 0


class VoicesResult(BaseModel):
    voices: list[VoiceRow] = Field(default_factory=list)


class ForgotResult(BaseModel):
    name: str
    removed: int


def _setup_text(result: SetupResult) -> str:
    state = "ready" if result.ready else "missing"
    lines = [f"{result.directory}: {state}"]
    return "\n".join([*lines, *result.changes])


def _record_text(record: DiarizationRecord) -> str:
    line = (
        f"{record.input} {record.channel}: {record.outcome},"
        f" {len(record.segments)} segments, {len(record.clusters)} clusters"
    )
    return line if record.error is None else f"{line}: {record.error}"


def _voices_text(result: VoicesResult) -> str:
    if not result.voices:
        return "no voice samples"
    return "\n".join(
        f"{row.name}: {row.owner_samples} owner samples ({row.owner_s:.0f} s),"
        f" {row.signal_samples} signal samples ({row.signal_s:.0f} s)"
        for row in result.voices
    )


@app.command("setup")
def setup_command(
    check: bool = typer.Option(False, "--check", help="Print the state only."),
    as_json: bool = typer.Option(False, "--json", help="Print one JSON document."),
) -> None:
    """Download and unpack the pinned models."""
    settings = config.section("diarization", DiarizationConfig)
    directory = models.directory()
    changes: list[str] = []
    try:
        if not check:
            # Progress goes to stderr: --json owns stdout.
            changes = models.ensure(
                directory, settings, lambda text: typer.echo(text, err=True)
            )
        result = SetupResult(
            directory=str(directory),
            ready=models.ready(directory, settings),
            changes=changes,
        )
    except models.SetupError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    output.emit(result, as_json=as_json, text=_setup_text)
    if not result.ready:
        raise typer.Exit(1)


@app.command("run")
def run_command(
    host: str = typer.Option(..., "--host", help="Host root that holds the audio."),
    interaction: str = typer.Option(..., "--id", help="Interaction ID (echoed back)."),
    channel: str = typer.Option(..., "--channel", help="mic or sys."),
    start: str = typer.Option(..., "--start", help="Interaction start, ISO 8601."),
    end: str = typer.Option(..., "--end", help="Interaction end, ISO 8601."),
    owner: str = typer.Option(
        "", "--owner", help="The owner's name, for their dictation clips."
    ),
    owner_alias: Annotated[
        list[str] | None,
        typer.Option(
            "--owner-alias",
            help="Another name the browser shows for the owner. Repeatable.",
        ),
    ] = None,
    as_json: bool = typer.Option(False, "--json", help="Print one JSON document."),
) -> None:
    """Diarize one interaction channel and append its record."""
    settings = config.section("diarization", DiarizationConfig)
    try:
        record = pipeline.run(
            settings,
            host=host,
            interaction=interaction,
            channel=channel,
            start=clock.parse_iso(start),
            end=clock.parse_iso(end),
            owner=owner,
            owner_aliases=owner_alias or (),
        )
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from error
    output.emit(record, as_json=as_json, text=_record_text)
    if record.outcome == "failed":
        raise typer.Exit(1)


@voices_app.command("list")
def list_command(
    as_json: bool = typer.Option(False, "--json", help="Print one JSON document."),
) -> None:
    """Print each name with its sample counts and seconds per source."""
    rows: dict[str, VoiceRow] = {}
    for sample in voices.voice_samples():
        row = rows.setdefault(sample.name, VoiceRow(name=sample.name))
        if sample.source == "owner":
            row.owner_samples += 1
            row.owner_s += sample.duration_s
        else:
            row.signal_samples += 1
            row.signal_s += sample.duration_s
    result = VoicesResult(voices=[rows[name] for name in sorted(rows)])
    output.emit(result, as_json=as_json, text=_voices_text)


@voices_app.command("forget")
def forget_command(
    name: str = typer.Argument(..., help="The person's name."),
    as_json: bool = typer.Option(False, "--json", help="Print one JSON document."),
) -> None:
    """Delete every stored sample of one name."""
    result = ForgotResult(name=name, removed=voices.forget(name))
    output.emit(
        result,
        as_json=as_json,
        text=lambda value: f"{value.name}: forgot {value.removed} samples",
    )
