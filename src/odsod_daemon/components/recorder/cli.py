"""``odsodctl recorder place``: place one recording into a host root."""

from __future__ import annotations

import asyncio
import json
import sys

import typer

from odsod_daemon.components.recorder.contract import Recording
from odsod_daemon.components.recorder.place import ByteStream, place

app = typer.Typer(no_args_is_help=True, add_completion=False)


class Stdin:
    """Read ``sys.stdin`` in a thread, so ``place`` streams it."""

    async def read(self, n: int = -1) -> bytes:
        return await asyncio.to_thread(sys.stdin.buffer.read, n)


@app.command("place")
def place_command(
    name: str = typer.Option(..., "--name", help="The recorder's host root name."),
    meta: str = typer.Option(..., "--meta", help="The recording as JSON."),
) -> None:
    """Place one recording from stdin into the recorder's host root."""
    stream: ByteStream = Stdin()
    try:
        result = asyncio.run(place(name, Recording.model_validate_json(meta), stream))
    except (OSError, ValueError) as error:
        payload = json.dumps({"result": "error", "reason": str(error)})
        typer.echo(payload)
        typer.echo(payload, err=True)
        raise typer.Exit(1) from error
    typer.echo(result.model_dump_json())
