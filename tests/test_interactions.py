"""Interaction documents through file contracts and the CLI."""

import json
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from typer.testing import CliRunner

from odsod_daemon.cli import app
from odsod_daemon.components.calendar.contract import CalendarEvent
from odsod_daemon.components.cleanup.contract import TextRecord
from odsod_daemon.components.interactions.contract import (
    FinishedInteraction,
    InteractionRecord,
    parse_front_matter,
)
from odsod_daemon.components.note.contract import Note
from odsod_daemon.components.segmentation.contract import (
    AmbientUtterance,
    Channel,
    Covered,
)
from odsod_daemon.components.signals.contract import (
    MeetingEnd,
    MeetingStart,
    Participants,
    Speaking,
)
from odsod_daemon.components.transcript.contract import FinishedTranscript
from odsod_daemon.lib import clock, paths, power, streams
from odsod_daemon.services.runner import load_component, run_component


def seed(
    root: Path,
    *,
    configure: bool = True,
    meeting_title: str = "Weekly sync",
    calendar_title: str | None = None,
    state: Path | None = None,
    meeting: bool = True,
    spacing: int = 20,
):
    now = clock.utc_now()
    state_root = state or root / "state"
    start = now - timedelta(minutes=15)

    def stamp(seconds=0):
        return clock.iso(start + timedelta(seconds=seconds))

    day = start.date()

    def write(source, record):
        streams.append(
            streams.day_path(state_root / source, day),
            record.model_dump(mode="json"),
        )

    if configure:
        (root / "config/config.json").write_text(
            json.dumps(
                {
                    "common": {
                        "host": "test-host",
                        "inference": {
                            # Nothing listens here: interactions call no LLM.
                            "llama_url": "http://127.0.0.1:9/v1/chat/completions",
                            "whisper_url": "http://localhost:8178",
                        },
                    },
                    "interactions": {
                        "owner_name": "Oscar",
                        "owner_aliases": ["Oscar Tile"],
                    },
                }
            )
        )
    call: dict[str, Any] = dict(platform="meet", code="abc-defg-hij")
    if meeting:
        write(
            "events/signals",
            MeetingStart(ts=stamp(-1), at=stamp(-1), title=meeting_title, **call),
        )
        write(
            "events/signals",
            Participants(ts=stamp(), names=["Oscar", "Alice", "Bob"], **call),
        )
        write(
            "events/signals",
            Speaking(ts=stamp(), at=stamp(), names=["Oscar Tile", "Alice"], **call),
        )
        write("events/signals", Speaking(ts=stamp(30), at=stamp(30), names=[], **call))
        write(
            "events/signals",
            Speaking(ts=stamp(40), at=stamp(40), names=["Bob"], **call),
        )
    for i, (channel, text) in enumerate(
        [
            ("mic", "Vi behöver flytta databasen till Postgres."),
            ("sys", "Partitionerna orsakar luckor."),
            ("mic", "Jag kontrollerar mätvärdena."),
            ("sys", "Jag skriver planen i morgon."),
            ("sys", "Vi testar först på fredag."),
        ]
    ):
        u = AmbientUtterance(
            ts=stamp(i * spacing),
            id=f"{i}-{channel}",
            channel=cast(Channel, channel),
            start=stamp(i * spacing),
            end=stamp(i * spacing + 8),
        )
        write("utterances/ambient", u)
        write(
            "text",
            TextRecord(
                ts=u.ts,
                input=u.id,
                outcome="ok",
                channel=channel,
                start=u.start,
                end=u.end,
                text=text,
            ),
        )
    write("events/user", Note(ts=stamp(25), text="check the CDC lag numbers"))
    # Dictation is complete for the gate, but must never enter a document.
    dic = dict(
        ts=stamp(15),
        kind="utterance",
        id="dictation-private",
        channel="dic",
        start=stamp(15),
        end=stamp(18),
    )
    streams.append(streams.day_path(state_root / "utterances/dictation", day), dic)
    write(
        "text",
        TextRecord(
            ts=stamp(18),
            input=dic["id"],
            outcome="ok",
            channel="dic",
            start=dic["start"],
            end=dic["end"],
            text="PRIVATE DICTATION",
        ),
    )
    if calendar_title is not None:
        write(
            "events/calendar",
            CalendarEvent(
                ts=stamp(-2),
                source="work",
                uid="planning@example.com",
                occurrence=stamp(-120),
                start=stamp(-120),
                end=stamp(900),
                title=calendar_title,
                attendees=["Alice Example", "Bob Example"],
                conference="abc-defg-hij" if meeting else None,
            ),
        )
    if meeting:
        write("events/signals", MeetingEnd(ts=stamp(90), at=stamp(90), **call))
    for channel in ("mic", "sys"):
        write(
            "coverage", Covered(ts=clock.iso(now), channel=channel, end=clock.iso(now))
        )
    # The transcript worker runs in parallel. Its contract is a fixture here.
    transcript = state_root / "documents/transcripts/fixture.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        '{"kind":"header","type":"transcript","version":2,"host":"test-host",'
        '"date":"2026-11-23","timezone":"Europe/Stockholm"}\n'
    )
    write(
        "finished/transcripts",
        FinishedTranscript(
            ts=clock.iso(now), document=transcript.name, day=day.isoformat()
        ),
    )
    return stamp


def read(root, source):
    return [
        r
        for path in (root / "state" / source).glob("*.jsonl")
        for r in streams.read_day(path)
    ]


def test_interactions_document(temp_root, monkeypatch):
    """PRD interactions AC-3, AC-11, AC-13, AC-16; no LLM and no mains power
    needed (owner decision, 2026-11-25)."""
    monkeypatch.setenv("HOME", str(temp_root / "home"))
    monkeypatch.setenv("TZ", "Europe/Stockholm")
    monkeypatch.setattr(power, "on_mains", lambda: False)
    stamp = seed(temp_root)
    result = CliRunner().invoke(app, ["run", "interactions", "--once"])
    assert result.exit_code == 0, result.output
    docs = list((temp_root / "state/documents/interactions").glob("*.md"))
    assert len(docs) == 1
    first = clock.parse_iso(stamp()).astimezone(ZoneInfo("Europe/Stockholm"))
    assert docs[0].name == f"{first:%Y-%m-%d-%H%M}-test-host-weekly-sync.md"
    content = docs[0].read_text()
    meta = parse_front_matter(content)
    assert meta.host == "test-host"
    assert meta.meeting and meta.meeting.code == "abc-defg-hij"
    assert meta.timezone == "Europe/Stockholm"
    assert meta.start.endswith("+01:00")
    assert meta.participants == ["Alice", "Bob", "Oscar", "Oscar Tile"]
    assert meta.title == "Weekly sync"
    assert "\n# Weekly sync\n\n## Transcript\n" in content
    assert "## Summary" not in content
    assert "**Alice:** Partitionerna orsakar luckor." in content
    assert "**Bob:** Jag skriver planen i morgon." in content
    assert "**Oscar:** Vi behöver flytta databasen" in content
    assert "📝 **Note:** check the CDC lag numbers" in content
    assert "PRIVATE DICTATION" not in content
    record = InteractionRecord.model_validate(read(temp_root, "interactions")[0])
    finished = FinishedInteraction.model_validate(
        read(temp_root, "finished/interactions")[0]
    )
    assert record.outcome == "ok" and record.lines == 5
    assert finished.document == docs[0].name == record.document
    assert finished.id == meta.id == record.id
    # A second drain must not change the document or add records.
    result = CliRunner().invoke(app, ["run", "interactions", "--once"])
    assert result.exit_code == 0, result.output
    assert len(read(temp_root, "interactions")) == 1
    assert len(read(temp_root, "finished/interactions")) == 1
    assert docs[0].read_text() == content
    assert (temp_root / "state/documents/transcripts/fixture.jsonl").read_text() == (
        '{"kind":"header","type":"transcript","version":2,"host":"test-host",'
        '"date":"2026-11-23","timezone":"Europe/Stockholm"}\n'
    )


async def test_interactions_ac19_ac20_calendar_titles_both_hosts(
    temp_root, monkeypatch
):
    """PRD interactions AC-19 and AC-20: one calendar stream in the base root
    titles the documents of the base and of a satellite host root.

    The base runs this component once per host root (ADR-0024), so the test
    does the same. The tab title "Microsoft Teams" is not a real title, so the
    calendar gives the title, the heading and the file name slug.
    """
    monkeypatch.setenv("HOME", str(temp_root / "home"))
    monkeypatch.setenv("TZ", "Europe/Stockholm")
    monkeypatch.setattr(power, "on_mains", lambda: False)
    seed(temp_root, meeting_title="Microsoft Teams", calendar_title="Planning")
    # ADR-0024: a satellite host root is state/hosts/<host>/ with the layout of
    # state/, so its documents land next to its own streams.
    satellite = temp_root / "state/hosts/laptop"
    seed(temp_root, configure=False, meeting_title="Microsoft Teams", state=satellite)
    # The satellite reads the base's calendar, not one of its own.
    assert not (satellite / "events/calendar").exists()

    component = load_component("interactions")
    await run_component(component, once=True)
    with paths.host("laptop"):
        await run_component(component, once=True)

    for state_root, host in ((temp_root / "state", "test-host"), (satellite, "laptop")):
        docs = list((state_root / "documents/interactions").glob("*.md"))
        assert len(docs) == 1
        content = docs[0].read_text()
        meta = parse_front_matter(content)
        assert meta.host == host
        assert docs[0].name.endswith(f"-{host}-planning.md")
        assert meta.title == "Planning"
        assert "\n# Planning\n\n## Transcript\n" in content
        assert meta.calendar is not None
        assert meta.calendar.source == "work"
        assert meta.calendar.title == "Planning"
        assert meta.calendar.attendees == ["Alice Example", "Bob Example"]
        assert meta.calendar.start.endswith("+01:00")
        assert meta.calendar.end.endswith("+01:00")


def test_interactions_ac21_a_missing_calendar_still_makes_the_document(
    temp_root, monkeypatch
):
    """PRD interactions AC-21: no calendar stream never stops a document."""
    monkeypatch.setenv("HOME", str(temp_root / "home"))
    monkeypatch.setenv("TZ", "Europe/Stockholm")
    seed(temp_root)
    assert not (temp_root / "state/events/calendar").exists()

    result = CliRunner().invoke(app, ["run", "interactions", "--once"])
    assert result.exit_code == 0, result.output
    docs = list((temp_root / "state/documents/interactions").glob("*.md"))
    assert len(docs) == 1
    meta = parse_front_matter(docs[0].read_text())
    assert meta.calendar is None
    assert meta.title == "Weekly sync"


async def test_interactions_ac19_in_person_talk_gets_the_calendar_title(
    temp_root, monkeypatch
):
    """PRD interactions AC-19: with no meeting at all, the overlap alone titles
    the documents of the base and of a satellite host root.

    The interaction runs 408 s, so the event must cover at least 300 s of it.
    """
    monkeypatch.setenv("HOME", str(temp_root / "home"))
    monkeypatch.setenv("TZ", "Europe/Stockholm")
    seed(temp_root, meeting=False, calendar_title="Planning", spacing=100)
    satellite = temp_root / "state/hosts/laptop"
    seed(
        temp_root,
        configure=False,
        meeting=False,
        state=satellite,
        spacing=100,
    )
    assert not (satellite / "events/calendar").exists()

    component = load_component("interactions")
    await run_component(component, once=True)
    with paths.host("laptop"):
        await run_component(component, once=True)

    for state_root, host in ((temp_root / "state", "test-host"), (satellite, "laptop")):
        docs = list((state_root / "documents/interactions").glob("*.md"))
        assert len(docs) == 1
        content = docs[0].read_text()
        meta = parse_front_matter(content)
        assert meta.host == host
        assert meta.meeting is None
        assert meta.title == "Planning"
        assert docs[0].name.endswith(f"-{host}-planning.md")
        assert "\n# Planning\n\n## Transcript\n" in content
        assert meta.calendar is not None
        assert meta.calendar.title == "Planning"
        assert meta.calendar.attendees == ["Alice Example", "Bob Example"]
