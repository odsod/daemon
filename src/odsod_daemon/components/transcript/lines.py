"""Pure conversion of speech and event records to transcript lines."""

from zoneinfo import ZoneInfo

from odsod_daemon.components.transcript.contract import (
    EventLine,
    GapLine,
    LineRecord,
    MeetingLine,
    SpeechLine,
    iso_local,
)
from odsod_daemon.lib import clock


def untranscribed(record: dict, zone: ZoneInfo, reason: str | None = None) -> GapLine:
    start, end = (
        clock.parse_iso(record[key]).astimezone(zone) for key in ("start", "end")
    )
    why = reason or record["outcome"]
    return GapLine(
        id=f"untx:{record.get('input', record.get('id'))}",
        start=iso_local(start),
        end=iso_local(end),
        text=f"untranscribed {start:%H:%M:%S}\u2013{end:%H:%M:%S} ({why})",
        gap="untranscribed",
        cause=why,
        channels=[record["channel"]],
    )


def from_record(record: dict, zone: ZoneInfo) -> LineRecord | None:
    kind = record["kind"]
    if kind == "text":
        if record["outcome"] in ("failed", "expired"):
            return untranscribed(record, zone)
        if record["outcome"] != "ok" or not (record.get("text") or "").strip():
            return None
        return SpeechLine(
            id=record["input"],
            start=iso_local(clock.parse_iso(record["start"]).astimezone(zone)),
            end=iso_local(clock.parse_iso(record["end"]).astimezone(zone)),
            text=record["text"],
            tag=record["channel"],
            lang=record.get("language"),
            heard=record.get("heard"),
        )
    at = iso_local(clock.parse_iso(record.get("at", record["ts"])).astimezone(zone))
    if kind in ("note", "pin"):
        return EventLine(
            id=f"{kind}:{record['ts']}",
            start=at,
            text=record["text"],
            tag="nfo" if kind == "note" else "pin",
        )
    if kind in ("meeting-start", "meeting-end"):
        source = f"{record['platform']} {record['code']}"
        text = (
            f"started: {record['title']} ({source})"
            if kind == "meeting-start"
            else f"ended: {source}"
        )
        return MeetingLine(
            id=f"mtg:{kind}:{record['ts']}",
            start=at,
            text=text,
            event="start" if kind == "meeting-start" else "end",
            platform=record["platform"],
            code=record["code"],
            title=record["title"] if kind == "meeting-start" else None,
        )
    return None
