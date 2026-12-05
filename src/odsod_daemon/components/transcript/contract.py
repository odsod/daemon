"""Models of what the transcript component writes.

The daily transcript is JSONL: one header record, then one line record per
event (ADR-0029). Each line model holds exactly its tag's fields.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    ValidationError,
    model_serializer,
)

DOCUMENT_TYPE = "transcripts"
log = logging.getLogger(__name__)


class FinishedTranscript(BaseModel):
    model_config = ConfigDict(extra="allow")

    ts: str
    kind: Literal["finished"] = "finished"
    document: str
    type: Literal["transcripts"] = DOCUMENT_TYPE
    day: str
    capped: bool = False


class Header(BaseModel):
    kind: Literal["header"] = "header"
    type: Literal["transcript"] = "transcript"
    version: Literal[2] = 2
    host: str
    date: str
    timezone: str


class LineBase(BaseModel):
    kind: Literal["line"] = "line"
    id: str


# Each line model lists its fields in ADR-0029 order: the JSON keeps it.


class SpeechLine(LineBase):
    tag: Literal["mic", "sys", "dic"]
    start: str
    end: str
    text: str
    lang: str | None
    heard: str | None = None

    @model_serializer(mode="wrap")
    def _drop_empty_heard(self, handler: SerializerFunctionWrapHandler) -> Any:
        # ADR-0029: `heard` is absent when cleanup kept the text; the other
        # `null` fields stay.
        data = handler(self)
        if data.get("heard") is None:
            data.pop("heard", None)
        return data


class EventLine(LineBase):
    tag: Literal["nfo", "pin"]
    start: str
    end: None = None
    text: str


class MeetingLine(LineBase):
    tag: Literal["mtg"] = "mtg"
    start: str
    end: None = None
    text: str
    event: Literal["start", "end"]
    platform: str
    code: str
    title: str | None


class GapLine(LineBase):
    tag: Literal["gap"] = "gap"
    start: str
    end: str
    text: str
    gap: Literal["not-recording", "untranscribed"]
    cause: str
    channels: list[str]


LineRecord = Annotated[
    SpeechLine | EventLine | MeetingLine | GapLine, Field(discriminator="tag")
]

_LINES = TypeAdapter(LineRecord)
_HEADER = TypeAdapter(Header)


def iso_local(moment: datetime) -> str:
    """A local time with milliseconds and offset, as ADR-0029 writes it."""
    return moment.isoformat(timespec="milliseconds")


def format_text(line: LineRecord) -> str:
    """The terminal form: one physical line, no key comment."""
    stamp = datetime.fromisoformat(line.start).strftime("%H:%M:%S")
    text = " ".join(line.text.split())
    return f"[{stamp}] {EMOJI[line.tag]} **{line.tag}** {text}"


def _records(text: str) -> Iterator[dict[str, Any]]:
    """The complete records, split on `\\n` only.

    An incomplete trailing line is ignored. Blank, corrupt, and non-object
    lines are skipped so one bad byte cannot crash a restart.
    """
    for raw in text.split("\n")[:-1]:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("skip a corrupt transcript line")
            continue
        if isinstance(record, dict):
            yield record
        else:
            log.warning("skip a transcript line that is not an object")


def parse_file(text: str) -> list[LineRecord]:
    """Parse the complete line records; ignore an incomplete trailing line."""
    found: list[LineRecord] = []
    for record in _records(text):
        if record.get("kind") != "line":
            continue
        try:
            found.append(_LINES.validate_python(record))
        except ValidationError as error:
            log.warning("skip an invalid transcript line: %s", error)
    return found


def parse_header(text: str) -> Header | None:
    first = next(_records(text), None)
    if first is None or first.get("kind") != "header":
        return None
    try:
        return _HEADER.validate_python(first)
    except ValidationError:
        return None


EMOJI = {
    "mic": "🎤",
    "sys": "🔊",
    "dic": "⌨️",
    "nfo": "📝",
    "pin": "📍",
    "mtg": "🪟",
    "gap": "⏸️",
}
