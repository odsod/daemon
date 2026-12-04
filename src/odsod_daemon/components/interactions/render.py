"""Render immutable interaction documents and their file names."""

import re
import unicodedata
from datetime import datetime, tzinfo

import yaml

from odsod_daemon.components.calendar.contract import CalendarEvent
from odsod_daemon.components.interactions.boundaries import Boundary, Record, at, key
from odsod_daemon.components.interactions.calendar import title
from odsod_daemon.components.interactions.config import InteractionsConfig
from odsod_daemon.components.interactions.contract import (
    CalendarMatch,
    ClusterMatch,
    InteractionDocument,
    MeetingInfo,
)
from odsod_daemon.components.interactions.speakers import OTHERS, ROOM, Voices
from odsod_daemon.lib import clock

# The label of a voice that no print named (ADR-0028 `Speaker N`).
SPEAKER = re.compile(r"Speaker \d+")


def transcript(lines: list[Record], zone: tzinfo, markdown: bool = False) -> str:
    result = []
    for line in lines:
        stamp = at(line).astimezone(zone).strftime("%H:%M:%S")
        name = line["name"]
        label = f"**{name}:**" if markdown else f"{name}:"
        prefix = "📝 " if markdown and line["channel"] == "note" else ""
        text = " ".join(line["text"].split())
        result.append(f"[{stamp}] {prefix}{label} {text}{comment(line, markdown)}")
    return "\n".join(result)


def comment(line: Record, markdown: bool) -> str:
    """The utterance ID, its cluster, and what ASR heard if cleanup changed it.

    Hidden in rendered Markdown. `--` would end the comment, so it becomes `- -`."""
    if not markdown or line["channel"] == "note" or not line.get("input"):
        return ""
    extra = f" spk:{line['cluster']}" if line.get("cluster") else ""
    heard = " ".join((line.get("heard") or "").split()).replace("--", "- -")
    if heard:
        extra += f" heard: {heard}"
    return f" <!-- id:{line['input']}{extra} -->"


def metadata(
    boundary: Boundary,
    lines: list[Record],
    events: list[Record],
    host: str,
    zone: tzinfo,
    event: CalendarEvent | None = None,
    *,
    voices: Voices | None = None,
) -> InteractionDocument:
    names = {line["name"] for line in lines if line["channel"] != "note"}
    for meeting_event in events:
        if (
            key(meeting_event) == key(boundary.meeting)
            and boundary.start <= at(meeting_event) <= boundary.end
        ):
            names.update(meeting_event.get("names", []))
    # Labels, not people: unknown remote speech, the room of a recorder, the
    # unset owner name, and each unknown voice's `Speaker N`.
    names -= {OTHERS, ROOM, InteractionsConfig.model_fields["owner_name"].default}
    names = {name for name in names if not SPEAKER.fullmatch(name)}
    meeting = MeetingInfo.model_validate(boundary.meeting) if boundary.meeting else None
    return InteractionDocument(
        id=boundary.id,
        host=host,
        start=(boundary.meeting_start or boundary.start)
        .astimezone(zone)
        .isoformat(timespec="milliseconds"),
        end=boundary.end.astimezone(zone).isoformat(timespec="milliseconds"),
        timezone=str(zone),
        meeting=meeting,
        participants=sorted(names),
        calendar=block(event, zone),
        diarization=cluster_block(voices),
        title=title(boundary.meeting, event),
    )


def cluster_block(voices: Voices | None) -> dict[str, ClusterMatch] | None:
    """`c0 -> {label, name, score, source}` for the vault agent (ADR-0028)."""
    if voices is None or not voices.clusters:
        return None
    return {
        cluster: ClusterMatch(
            label=info.label,
            name=info.name,
            score=info.score,
            source=info.source,
        )
        for cluster, info in voices.clusters.items()
    }


def block(event: CalendarEvent | None, zone: tzinfo) -> CalendarMatch | None:
    """The calendar block: local times with the offset, as the other times."""
    if event is None:
        return None
    return CalendarMatch(
        source=event.source,
        title=event.title,
        start=clock.parse_iso(event.start)
        .astimezone(zone)
        .isoformat(timespec="milliseconds"),
        end=clock.parse_iso(event.end)
        .astimezone(zone)
        .isoformat(timespec="milliseconds"),
        attendees=list(event.attendees),
    )


def heading(title: str | None, start: datetime, zone: tzinfo) -> str:
    return title or f"Interaction {start.astimezone(zone):%H:%M}"


def render(
    meta: InteractionDocument, heading: str, lines: list[Record], zone: tzinfo
) -> str:
    document = meta.model_dump(mode="json")
    if document.get("diarization") is None:
        # With diarization off the document is byte-identical to v1.
        document.pop("diarization", None)
    return (
        "---\n"
        + yaml.safe_dump(document, allow_unicode=True, sort_keys=False)
        + f"---\n\n# {heading}\n\n## Transcript\n\n"
        + transcript(lines, zone, True)
        + "\n"
    )


def filename(start: datetime, host: str, title: str | None, zone: tzinfo) -> str:
    """`<local day>-<HHMM>-<host>[-<slug>].md`; a title with no ASCII letter
    or digit left gives no slug."""
    slug = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", slug.lower()).strip("-")[:40].rstrip("-")
    name = f"{start.astimezone(zone):%Y-%m-%d-%H%M}-{host}"
    return f"{name}-{slug}.md" if slug else f"{name}.md"
