"""The interaction case, the `diarization` setup kind and its measures."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from odsod_daemon.components.bench import (
    cases,
    report,
    runner,
    sandbox,
    score,
    setups,
)
from odsod_daemon.components.bench.contract import BenchResult, ResultLine
from odsod_daemon.components.bench.tests.conftest import (
    add_interaction,
    config,
    write_audio,
)
from odsod_daemon.components.interactions.contract import browser_seconds
from odsod_daemon.lib import clock, documents, paths, streams

DATA_AUDIO = Path(__file__).parents[5] / "tests/testdata/audio"

BENCH = {
    "cases": {
        "ambient_per_language": 0,
        "dictation": 0,
        "interactions": 1,
        "min_s": 2,
        "max_s": 30,
        "max_per_hour": 1,
        "seed": 3,
    }
}
OWNER = {"owner_name": "Owner", "speaker_precedence": "signals_first"}
DOCUMENT = """---
type: interaction
id: abc
---

# Sync

## Transcript

[10:00:00] **Alice:** Hej på dig <!-- id:line-1 spk:c0 -->
[10:00:10] **Speaker 1:** Och hej <!-- id:line-2 spk:c1 -->
[10:00:20] 📝 **Note:** kolla siffrorna
"""
LINES = [
    {"id": "line-1", "start": 0, "end": 10, "name": "Alice", "text": "Hej på dig"},
    {"id": "line-2", "start": 10, "end": 20, "name": "Speaker 1", "text": "Och hej"},
]
SETUP = {
    "name": "diarization",
    "kind": "diarization",
    "cases": ["interaction"],
    "diarization": {
        "settings": {"cluster_threshold": 1.1},
        "interactions": {"speaker_precedence": "voiceprint_first"},
    },
}


def add_interaction_case(
    root: Path,
    *,
    recorder: bool = False,
    with_lines: bool = True,
    meeting: bool = False,
) -> str:
    """An interaction with audio, a document and (optionally) text records."""
    config(root, {"bench": BENCH, "interactions": OWNER})
    start = clock.utc_now() - timedelta(hours=2)
    if meeting:
        signals = root / "state/events/signals"
        for record in (
            {
                "ts": clock.iso(start - timedelta(seconds=30)),
                "at": clock.iso(start - timedelta(seconds=30)),
                "kind": "meeting-start",
                "platform": "meet",
                "code": "abc",
                "title": "Sync",
            },
            {
                "ts": clock.iso(start),
                "at": clock.iso(start),
                "kind": "speaking",
                "platform": "meet",
                "code": "abc",
                "names": ["Alice"],
            },
        ):
            streams.append(streams.day_path(signals, start.date()), record)
    if recorder:
        (root / "state/events/recorder").mkdir(parents=True, exist_ok=True)
        write_audio(root, "mic", start=start)
    else:
        write_audio(root, "mic", start=start)
        write_audio(root, "sys", start=start)
    ident = "abc"
    end = start + timedelta(seconds=20)
    add_interaction(root, start, end, ident=ident, document="doc.md")
    (root / "state/documents/interactions/doc.md").write_text(DOCUMENT)
    if with_lines:
        for line in LINES:
            at = start + timedelta(seconds=line["start"])
            record = {
                "ts": clock.iso(at),
                "kind": "text",
                "input": line["id"],
                "outcome": "ok",
                "channel": "mic" if recorder else "sys",
                "start": clock.iso(at),
                "end": clock.iso(at + timedelta(seconds=10)),
                "text": line["text"],
            }
            streams.append(streams.day_path(root / "state/text", at.date()), record)
    return ident


def case(root: Path) -> cases.BenchCase:
    written = cases.top_up(
        paths.roots(), setups.CaseTargets.model_validate(BENCH["cases"]), seed=3
    )
    assert written == ["int-abc"]
    return next(
        item for item in cases.load_cases(paths.roots()) if item.id == "int-abc"
    )


def interaction_setup(**overrides) -> setups.Setup:
    value = {**SETUP, **overrides}
    return setups.Setup.model_validate(value)


# --- the case itself (unit 7: recorder roots, lines, signals, draft truth) ---


def test_a_recorder_case_keeps_only_its_mic_channel(bench_root):
    config(bench_root, {"bench": BENCH, "interactions": OWNER})
    add_interaction_case(bench_root, recorder=True)

    stored = case(bench_root)

    directory = cases.case_dir(paths.roots(), stored.id)
    assert (directory / "mic.wav").exists()
    assert not (directory / "sys.wav").exists()
    assert sandbox.diarized_channel(directory) == "mic"


def test_a_desktop_case_keeps_both_channels_and_diarizes_sys(bench_root):
    config(bench_root, {"bench": BENCH, "interactions": OWNER})
    add_interaction_case(bench_root)

    stored = case(bench_root)

    directory = cases.case_dir(paths.roots(), stored.id)
    assert (directory / "mic.wav").exists() and (directory / "sys.wav").exists()
    assert sandbox.diarized_channel(directory) == "sys"


def test_an_interaction_case_comes_from_a_recorder_host_root(bench_root):
    """A recorder root is a satellite host root with `events/recorder`."""
    import wave

    config(bench_root, {"bench": BENCH, "interactions": OWNER})
    satellite = bench_root / "state/hosts/rec-vt"
    (satellite / "events/recorder").mkdir(parents=True)
    start = clock.utc_now().replace(microsecond=0) - timedelta(hours=2)
    assert start.microsecond == 0
    with wave.open(str(DATA_AUDIO / "sv-udhr-article1.wav")) as handle:
        pcm = handle.readframes(handle.getnframes())
    # A host root holds audio/, events/, text/ itself.
    sandbox.write_pcm(satellite, "mic", start, pcm)
    end = start + timedelta(seconds=len(pcm) / 32000)
    ident = sandbox.interaction_id(start)
    streams.append(
        streams.day_path(satellite / "interactions", start.date()),
        {
            "ts": clock.iso(end),
            "kind": "interaction",
            "id": ident,
            "start": clock.iso(start),
            "end": clock.iso(end),
            "outcome": "ok",
            "document": "doc.md",
        },
    )
    (satellite / "documents/interactions").mkdir(parents=True)
    (satellite / "documents/interactions/doc.md").write_text(DOCUMENT)
    for line in LINES:
        at = start + timedelta(seconds=line["start"])
        streams.append(
            streams.day_path(satellite / "text", at.date()),
            {
                "ts": clock.iso(at),
                "kind": "text",
                "input": line["id"],
                "outcome": "ok",
                "channel": "mic",
                "start": clock.iso(at),
                "end": clock.iso(at + timedelta(seconds=10)),
                "text": line["text"],
            },
        )

    written = cases.top_up(
        paths.roots(), setups.CaseTargets.model_validate(BENCH["cases"]), seed=3
    )

    assert written == [f"int-{ident}"]
    stored = next(
        item for item in cases.load_cases(paths.roots()) if item.id == written[0]
    )
    assert stored.host == "rec-vt"
    directory = cases.case_dir(paths.roots(), stored.id)
    assert (directory / "mic.wav").exists()
    assert not (directory / "sys.wav").exists()


def test_an_interaction_case_saves_lines_signals_and_the_draft_truth(bench_root):
    config(bench_root, {"bench": BENCH, "interactions": OWNER})
    add_interaction_case(bench_root)
    streams.append(
        streams.day_path(
            bench_root / "state/events/signals",
            (clock.utc_now() - timedelta(hours=2)).date(),
        ),
        {
            "ts": clock.iso(),
            "at": clock.iso(clock.utc_now() - timedelta(hours=2)),
            "kind": "speaking",
            "platform": "meet",
            "code": "abc",
            "names": ["Alice"],
        },
    )

    stored = case(bench_root)

    directory = cases.case_dir(paths.roots(), stored.id)
    lines = json.loads((directory / "lines.json").read_text())["lines"]
    assert [line["id"] for line in lines] == ["line-1", "line-2"]
    assert [line["name"] for line in lines] == ["Alice", "Speaker 1"]
    assert all(line["start"] and line["end"] for line in lines)
    signals = json.loads((directory / "signals.json").read_text())["signals"]
    assert [signal["kind"] for signal in signals] == ["speaking"]
    assert cases.reference_speakers(paths.roots(), stored) == {
        "line-1": "Alice",
        "line-2": "Speaker 1",
    }


def test_the_signals_of_a_meeting_before_the_case_all_come_along(bench_root):
    """Each kind keeps its own last record; `speaking` must not hide the start."""
    config(bench_root, {"bench": BENCH, "interactions": OWNER})
    start = clock.utc_now().replace(microsecond=0) - timedelta(hours=2)
    signals = bench_root / "state/events/signals"
    for kind, names in (
        ("meeting-start", None),
        ("speaking", ["Alice"]),
        ("participants", None),
    ):
        moment = start - timedelta(seconds=60)
        record: dict[str, Any] = {
            "ts": clock.iso(moment),
            "at": clock.iso(moment),
            "kind": kind,
            "platform": "meet",
            "code": "abc",
        }
        if names is not None:
            record["names"] = names
        streams.append(streams.day_path(signals, moment.date()), record)

    candidate = cases.Candidate(
        kind="interaction",
        source_id="abc",
        start=start,
        end=start + timedelta(seconds=20),
        channel=None,
        language=None,
        text="doc.md",
        raw=False,
        live=cases.Live(),
        ts=clock.iso(),
    )
    found = cases.interaction_signals(paths.roots(), candidate)
    assert [record["kind"] for record in found] == [
        "meeting-start",
        "speaking",
        "participants",
    ]


def test_a_meeting_that_closed_before_the_case_holds_nothing(bench_root):
    """A meeting-end before the start drops that meeting's earlier records."""
    config(bench_root, {"bench": BENCH, "interactions": OWNER})
    start = clock.utc_now().replace(microsecond=0) - timedelta(hours=2)
    signals = bench_root / "state/events/signals"
    for kind, seconds in (
        ("meeting-start", -180),
        ("speaking", -150),
        ("meeting-end", -120),
        ("speaking", -90),
    ):
        moment = start + timedelta(seconds=seconds)
        record: dict[str, Any] = {
            "ts": clock.iso(moment),
            "at": clock.iso(moment),
            "kind": kind,
            "platform": "meet",
            "code": "abc",
        }
        if kind == "speaking":
            record["names"] = ["Alice"]
        streams.append(streams.day_path(signals, moment.date()), record)

    candidate = cases.Candidate(
        kind="interaction",
        source_id="abc",
        start=start,
        end=start + timedelta(seconds=20),
        channel=None,
        language=None,
        text="doc.md",
        raw=False,
        live=cases.Live(),
        ts=clock.iso(),
    )
    found = cases.interaction_signals(paths.roots(), candidate)
    # The closed meeting's start is gone; the speaking after its end stays.
    assert [record["kind"] for record in found] == ["speaking"]
    assert found[0]["at"] == clock.iso(start - timedelta(seconds=90))


def test_a_meeting_that_ends_after_the_range_still_closes_it(bench_root):
    """The first signal after the case is the one that ends its state."""
    config(bench_root, {"bench": BENCH, "interactions": OWNER})
    start = clock.utc_now().replace(microsecond=0) - timedelta(hours=2)
    signals = bench_root / "state/events/signals"
    for record in (
        {
            "ts": clock.iso(start - timedelta(seconds=30)),
            "at": clock.iso(start - timedelta(seconds=30)),
            "kind": "meeting-start",
            "platform": "meet",
            "code": "abc",
        },
        {
            "ts": clock.iso(start + timedelta(seconds=120)),
            "at": clock.iso(start + timedelta(seconds=120)),
            "kind": "meeting-end",
            "platform": "meet",
            "code": "abc",
        },
    ):
        streams.append(streams.day_path(signals, start.date()), record)
    candidate = cases.Candidate(
        kind="interaction",
        source_id="abc",
        start=start,
        end=start + timedelta(seconds=20),
        channel=None,
        language=None,
        text="doc.md",
        raw=False,
        live=cases.Live(),
        ts=clock.iso(),
    )
    found = cases.interaction_signals(paths.roots(), candidate)
    assert [record["kind"] for record in found] == ["meeting-start", "meeting-end"]


def test_parse_document_reads_ids_clusters_and_names():
    lines = cases.parse_document(DOCUMENT)
    assert [(line.id, line.name, line.cluster) for line in lines] == [
        ("line-1", "Alice", "c0"),
        ("line-2", "Speaker 1", "c1"),
    ]
    assert lines[0].text == "Hej på dig"


# --- leave-one-out ---


def test_leave_one_out_drops_the_cases_own_references_and_samples(bench_root):
    from odsod_daemon.components.diarization.contract import Person, VoiceRef

    stored = upsert_case(bench_root)
    entries = [
        Person(
            name="Alice",
            voices=[
                VoiceRef(host=stored.host, interaction=stored.source_id, cluster="c0"),
                VoiceRef(host=stored.host, interaction="other", cluster="c1"),
            ],
        )
    ]
    kept = sandbox.people_without_case(entries, stored)
    assert [voice.interaction for voice in kept[0].voices] == ["other"]

    samples = [
        {"start": stored.start, "end": stored.end, "name": "Alice"},
        {
            "start": clock.iso(clock.utc_now() - timedelta(days=9)),
            "end": clock.iso(
                clock.utc_now() - timedelta(days=9) + timedelta(seconds=10)
            ),
            "name": "Bob",
        },
    ]
    kept = sandbox.voices_without_case(samples, stored)
    assert [sample["name"] for sample in kept] == ["Bob"]


def test_the_setup_models_reach_the_sandbox_config(bench_root):
    stored = upsert_case(bench_root)
    setup = interaction_setup(
        diarization={
            "embedding_model": "campplus",
            "segmentation_model": "pyannote-segmentation-3.0",
            "settings": {},
            "interactions": {},
        }
    )
    base = bench_root / "sandbox"
    for name in ("state", "run", "config"):
        (base / name).mkdir(parents=True)
    sandbox._write_diarization_config(base, paths.roots(), setup, stored)

    conf = json.loads((base / "config/config.json").read_text())
    assert conf["diarization"]["embedding_model"] == "campplus"
    assert conf["diarization"]["segmentation_model"] == "pyannote-segmentation-3.0"
    manifest = setups.manifest(setup, paths.roots())
    assert manifest.model.name == "campplus"


def test_the_sandbox_writes_the_host_references_minus_the_case(bench_root):
    roots = paths.roots()
    stored = upsert_case(bench_root)
    (bench_root / "config/people.yaml").write_text(
        "- name: Alice\n  voices:\n"
        f"    - host: {stored.host}\n      interaction: {stored.source_id}\n"
        "      cluster: c0\n"
    )
    now = clock.utc_now()
    streams.append(
        streams.day_path(bench_root / "state/voices", now.date()),
        {
            "ts": clock.iso(),
            "kind": "sample",
            "name": "Alice",
            "source": "owner",
            "host": stored.host,
            "start": stored.start,
            "end": stored.end,
            "duration_s": 20.0,
            "setup": "x",
            "embedding_b64": "AAAA",
        },
    )
    base = bench_root / "sandbox"
    for name in ("state", "run", "config"):
        (base / name).mkdir(parents=True)
    sandbox._write_diarization_config(base, roots, interaction_setup(), stored)

    people = (base / "config/people.yaml").read_text()
    assert "voices: []" in people
    assert not list((base / "state/voices").glob("*.jsonl"))
    conf = json.loads((base / "config/config.json").read_text())
    assert conf["diarization"]["cluster_threshold"] == 1.1
    assert conf["diarization"]["enabled"] is True
    assert conf["interactions"]["speaker_precedence"] == "voiceprint_first"
    assert conf["common"]["host"] == stored.host


# --- the diarization run ---


def fake_call(
    calls: list[list[str]],
    *,
    fail: str | None = None,
    before=None,
    after=None,
    caches: list | None = None,
    people: list | None = None,
):
    """A fake child: ``before`` sees the sandbox at `diarize run`, ``after``
    at `interactions --once`."""

    def call(args, base, *, timeout_s=None, label=None, cache=None):
        calls.append(list(args))
        if caches is not None:
            caches.append(cache)
        if args[:2] == ["diarize", "run"] and before is not None:
            before(base)
        if args[:2] == ["diarize", "run"]:
            if fail is not None:
                return fail
            ident = args[args.index("--id") + 1]
            channel = args[args.index("--channel") + 1]
            streams.append(
                streams.day_path(base / "state/diarization", clock.utc_now().date()),
                {
                    "ts": clock.iso(),
                    "kind": "diarization",
                    "input": ident,
                    "outcome": "ok",
                    "channel": channel,
                    "start": args[args.index("--start") + 1],
                    "end": args[args.index("--end") + 1],
                    "segments": [],
                    "clusters": {},
                    "setup": "s",
                    "ms": 2500,
                },
            )
            return None
        if after is not None:
            after(base)
        if people is not None:
            path = base / "config/people.yaml"
            people.append(path.read_text() if path.exists() else "")
        documents.write(
            base / "state/documents/interactions/doc.md",
            "---\ntype: interaction\n---\n\n# T\n\n## Transcript\n\n"
            "[10:00:00] **Alice:** Hej <!-- id:line-1 spk:c0 -->\n"
            "[10:00:10] **Speaker 1:** Och hej <!-- id:line-2 spk:c1 -->\n",
        )
        return None

    return call


def test_the_rtf_uses_the_audio_range(bench_root, monkeypatch):
    """`diarize run` reads the whole range, not just the speaking time."""
    stored = upsert_case(bench_root)
    # Five seconds of speech inside the twenty seconds of the case.
    (cases.case_dir(paths.roots(), stored.id) / "lines.json").write_text(
        json.dumps(
            {
                "lines": [
                    {
                        "id": "line-1",
                        "start": stored.start,
                        "end": clock.iso(
                            clock.parse_iso(stored.start) + timedelta(seconds=5)
                        ),
                        "channel": "sys",
                        "name": "Alice",
                        "text": "Hej",
                    }
                ]
            }
        )
    )
    setup = interaction_setup()
    monkeypatch.setattr(sandbox, "call", fake_call([]))

    result = sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert result.outcome == "ok"
    assert result.seconds == 20.0  # the case range, not 5 s of speech


def test_the_run_passes_the_setup_and_reads_the_document(bench_root, monkeypatch):
    stored = upsert_case(bench_root)
    setup = interaction_setup()
    manifest = setups.manifest(setup, paths.roots())
    calls: list[list[str]] = []
    monkeypatch.setattr(sandbox, "call", fake_call(calls))

    result = sandbox.run_diarization(setup, manifest, paths.roots(), stored)

    assert result.outcome == "ok"
    assert result.diarize_ms == 2500
    assert result.seconds == 20.0
    assert [
        (line.id, line.name, line.cluster, line.seconds) for line in result.lines
    ] == [
        ("line-1", "Alice", "c0", 10.0),
        ("line-2", "Speaker 1", "c1", 10.0),
    ]
    diarize = calls[0]
    assert diarize[:3] == ["diarize", "run", "--host"]
    assert diarize[diarize.index("--channel") + 1] == "sys"
    assert diarize[diarize.index("--owner") + 1] == "Owner"
    assert calls[1] == ["run", "interactions", "--once"]


def test_a_failed_child_gives_a_failed_result(bench_root, monkeypatch):
    stored = upsert_case(bench_root)
    setup = interaction_setup()
    monkeypatch.setattr(sandbox, "call", fake_call([], fail="diarization: no models"))

    result = sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert result.outcome == "failed"
    assert result.error == "diarization: no models"
    assert result.seconds == 20.0


def test_runner_writes_the_lines_and_the_run_time(bench_root, monkeypatch):
    stored = upsert_case(bench_root)
    setup = interaction_setup()
    monkeypatch.setattr(sandbox, "call", fake_call([]))

    summary = runner.run(paths.roots(), setup)

    assert summary.ok == 1
    written = json.loads(
        (
            cases.case_dir(paths.roots(), stored.id)
            / "results"
            / f"{summary.fingerprint}.json"
        ).read_text()
    )
    assert written["diarize_ms"] == 2500
    assert written["seconds"] == 20.0
    assert [line["name"] for line in written["lines"]] == ["Alice", "Speaker 1"]


# --- setups, measures and report rows ---


def test_the_three_precedence_setups_differ(bench_root):
    roots = paths.roots()
    presets = setups.precedence_setups()
    assert [setup.name for setup in presets] == [
        "diarization-signals_first",
        "diarization-voiceprint_first",
        "diarization-cluster_vote",
    ]
    fingerprints = {setups.manifest(setup, roots).fingerprint for setup in presets}
    assert len(fingerprints) == 3
    assert {
        setups.manifest(setup, roots).settings["interactions"]["speaker_precedence"]
        for setup in presets
    } == {"signals_first", "voiceprint_first", "cluster_vote"}


def test_a_diarization_setup_needs_its_section():
    with pytest.raises(ValueError, match="diarization section"):
        setups.Setup.model_validate(
            {"name": "x", "kind": "diarization", "cases": ["interaction"]}
        )
    with pytest.raises(ValueError, match="asr section"):
        setups.Setup.model_validate({"name": "x", "kind": "asr"})


def line(
    truth,
    produced,
    cluster: str | None = "c0",
    seconds=10.0,
    case="int-abc",
    meeting=False,
):
    return score.SpeakerLine(
        truth=truth,
        produced=produced,
        cluster=cluster,
        seconds=seconds,
        case=case,
        meeting=meeting,
    )


def test_the_speaker_measures():
    known = {"Alice", "Owner"}
    lines = [
        line("Alice", "Alice", "c0"),
        line("Bob", "Speaker 1", "c1"),
        line("Bob", "Speaker 1", "c1"),
        line("Carol", "Alice", "c0"),
    ]
    # Outside a meeting only the known voice counts (AC-22); inside one the
    # browser names every speaker, so all four count (AC-4).
    assert score.speaker_accuracy(lines, known) == pytest.approx(1.0)
    in_meeting = [replace(item, meeting=True) for item in lines]
    assert score.speaker_accuracy(in_meeting, known) == pytest.approx(0.25)
    # c0 holds Alice and one wrong Carol line; c1 holds Bob twice, so each
    # cluster takes its majority name and both are right.
    assert score.cluster_accuracy(lines, known) == pytest.approx(1.0)
    # Carol is unknown and got a known person's name.
    assert score.voiceprint_far(lines, known) == pytest.approx(1 / 3)
    assert score.diarize_rtf([(2500, 20.0), (1500, 20.0)]) == pytest.approx(0.1)
    assert score.speaker_accuracy([], known) is None
    assert score.cluster_accuracy([line("Alice", "Alice")], known) is None
    assert score.diarize_rtf([]) is None


def test_over_splitting_one_voice_does_not_score_100():
    """One unknown speaker cut into ten clusters keeps one cluster right."""
    known = {"Alice"}
    lines = [
        line("Bob", f"Speaker {index + 1}", f"c{index}", seconds=1.0)
        for index in range(10)
    ]
    assert score.cluster_accuracy(lines, known) == pytest.approx(0.1)
    # A line without a cluster is wrong, not a cluster of its own.
    loose = [line("Bob", "Others", None, seconds=1.0)]
    assert score.cluster_accuracy(loose, known) == pytest.approx(0.0)


def test_under_splitting_keeps_one_speaker():
    """One cluster and two unknown speakers must not raise (AC-22)."""
    known = {"Alice"}
    lines = [
        line("Bob", "Speaker 1", "c0", seconds=10.0),
        line("Carol", "Speaker 1", "c0", seconds=10.0),
    ]
    # One cluster can carry only one of the two voices.
    assert score.cluster_accuracy(lines, known) == pytest.approx(0.5)
    assert score.speaker_accuracy(lines, known) is None


def test_the_assignment_pairs_clusters_one_to_one():
    known = {"Alice"}
    lines = [
        line("Bob", "Speaker 1", "c0", seconds=6.0),
        line("Bob", "Speaker 2", "c1", seconds=4.0),
        line("Carol", "Speaker 1", "c1", seconds=5.0),
        line("Carol", "Speaker 2", "c0", seconds=5.0),
    ]
    # c0 holds Bob 6 s and Carol 5 s; c1 the other way. Any mapping gets one
    # side right, never both, so the best is 11 of 20 seconds.
    assert score.cluster_accuracy(lines, known) == pytest.approx(0.55)


def test_the_report_holds_the_four_speaker_rows(bench_root):
    roots = paths.roots()
    stored = upsert_case(bench_root)
    (bench_root / "config/people.yaml").write_text("- name: Alice\n")
    # In a meeting every speaker carries a true name (AC-4).
    (cases.case_dir(roots, stored.id) / "signals.json").write_text(
        json.dumps(
            {"signals": [{"kind": "meeting-start", "platform": "meet", "code": "abc"}]}
        )
    )
    (cases.case_dir(roots, stored.id) / "reference_speakers.yaml").write_text(
        "line-1: Alice\nline-2: Bob\n"
    )
    cases.accept(roots, [stored.id], by="owner")
    manifest = setups.manifest(interaction_setup(), roots)
    result = BenchResult(
        setup=manifest,
        outcome="ok",
        ts=clock.iso(),
        seconds=20.0,
        diarize_ms=2000,
        lines=[
            ResultLine(id="line-1", seconds=10.0, name="Alice", cluster="c0"),
            ResultLine(id="line-2", seconds=10.0, name="Speaker 1", cluster="c1"),
        ],
    )
    documents.write_json(
        cases.case_dir(roots, stored.id) / "results" / f"{manifest.fingerprint}.json",
        result.model_dump(mode="json", exclude_none=True),
    )

    rows = {row.measure: row for row in report.rows(roots)}

    assert rows["speaker_accuracy"].score == 50.0
    assert rows["speaker_accuracy"].target == 90
    assert rows["cluster_accuracy"].score == 100.0
    assert rows["voiceprint_far"].score == 0.0
    assert rows["diarize_rtf"].score == pytest.approx(0.1)
    assert rows["diarize_rtf"].unit == "rtf"
    assert all(row.accepted == 1 and row.failed == 0 for row in rows.values())


def test_editing_the_speaker_truth_reverts_an_accepted_case(bench_root):
    roots = paths.roots()
    stored = upsert_case(bench_root)
    cases.accept(roots, [stored.id], by="owner")
    assert cases.is_accepted(roots, stored)

    (cases.case_dir(roots, stored.id) / "reference_speakers.yaml").write_text(
        "line-1: Alice\nline-2: Bob\n"
    )
    assert not cases.is_accepted(roots, stored)
    assert cases.reference_sha256(roots, stored) == cases.reference_sha256(
        roots, stored
    )


def upsert_case(
    root: Path, *, recorder: bool = False, meeting: bool = False
) -> cases.BenchCase:
    """Write the interaction case without running top-up again."""
    known = [item for item in cases.load_cases(paths.roots()) if item.id == "int-abc"]
    if known:
        return known[0]
    add_interaction_case(root, recorder=recorder, meeting=meeting)
    return case(root)


# --- points 2 and 3: the sandbox mirrors a recorder root and its lines ---


def test_the_sandbox_marks_a_recorder_root_and_keeps_the_line_channels(
    bench_root, monkeypatch
):
    stored = upsert_case(bench_root, recorder=True)
    (cases.case_dir(paths.roots(), stored.id) / "lines.json").write_text(
        json.dumps(
            {
                "lines": [
                    {
                        "id": "line-1",
                        "start": stored.start,
                        "end": clock.iso(
                            clock.parse_iso(stored.start) + timedelta(seconds=10)
                        ),
                        "channel": "mic",
                        "name": "Alice",
                        "text": "Hej",
                    }
                ]
            }
        )
    )
    seen: dict[str, object] = {}

    def after(base):
        seen["recorder"] = (base / "state/events/recorder").is_dir()
        seen["channels"] = {
            record["channel"]
            for path in (base / "state/text").glob("*.jsonl")
            for record in streams.read_day(path)
        }

    monkeypatch.setattr(sandbox, "call", fake_call([], after=after))
    setup = interaction_setup()

    result = sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert result.outcome == "ok"
    assert seen["recorder"] is True
    assert seen["channels"] == {"mic"}


def test_a_desktop_case_keeps_mic_and_sys_lines_and_writes_its_signals(
    bench_root, monkeypatch
):
    stored = upsert_case(bench_root, meeting=True)
    origin = clock.parse_iso(stored.start)
    (cases.case_dir(paths.roots(), stored.id) / "lines.json").write_text(
        json.dumps(
            {
                "lines": [
                    {
                        "id": "line-1",
                        "start": stored.start,
                        "end": clock.iso(origin + timedelta(seconds=10)),
                        "channel": "sys",
                        "name": "Alice",
                        "text": "Hej",
                    },
                    {
                        "id": "line-2",
                        "start": clock.iso(origin + timedelta(seconds=10)),
                        "end": clock.iso(origin + timedelta(seconds=20)),
                        "channel": "mic",
                        "name": "Owner",
                        "text": "Hej själv",
                    },
                ]
            }
        )
    )
    seen: dict[str, Any] = {}

    def after(base):
        seen["recorder"] = (base / "state/events/recorder").is_dir()
        seen["channels"] = {
            record["channel"]
            for path in (base / "state/text").glob("*.jsonl")
            for record in streams.read_day(path)
        }
        signals = [
            record
            for path in (base / "state/events/signals").glob("*.jsonl")
            for record in streams.read_day(path)
        ]
        seen["signals"] = [signal["kind"] for signal in signals]
        seen["at"] = [signal.get("at") for signal in signals]

    monkeypatch.setattr(sandbox, "call", fake_call([], after=after))
    setup = interaction_setup()

    sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert seen["recorder"] is False
    assert seen["channels"] == {"mic", "sys"}
    assert sorted(seen["signals"]) == ["meeting-start", "speaking"]
    # The signals moved to the synthetic time of the case, gaps intact.
    moments = sorted(clock.parse_iso(value) for value in seen["at"] if value)
    assert len(moments) == 2
    assert moments[1] - moments[0] == timedelta(seconds=30)
    assert moments[0].date() == clock.utc_now().date() - timedelta(days=1)


def test_the_child_never_sees_the_cases_own_speech(bench_root, monkeypatch):
    """Point 3: no self-harvest, even with `use_signal_samples`."""
    stored = upsert_case(bench_root, meeting=True)
    seen: dict[str, object] = {}

    def before(base):
        seen["text"] = list((base / "state/text").glob("*.jsonl"))
        seen["signals"] = list((base / "state/events/signals").glob("*.jsonl"))
        seen["voices"] = list((base / "state/voices").glob("*.jsonl"))

    monkeypatch.setattr(sandbox, "call", fake_call([], before=before))
    setup = interaction_setup(
        diarization={
            "settings": {"use_signal_samples": True},
            "interactions": {},
        }
    )

    result = sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert result.outcome == "ok"
    assert seen == {"text": [], "signals": [], "voices": []}


def test_a_meeting_source_drafts_only_confident_browser_names(bench_root):
    """`--from` takes a whole interaction; the draft leaves out the owner."""
    ident = add_interaction_case(bench_root, meeting=True)
    config(
        bench_root,
        {
            "bench": {"cases": {**BENCH["cases"], "max_interaction_min": 0.1}},
            "interactions": {**OWNER, "owner_aliases": ["Me"]},
        },
    )
    record = json.loads(
        next((bench_root / "state/interactions").glob("*.jsonl")).read_text()
    )
    start = clock.parse_iso(record["start"])
    signals = bench_root / "state/events/signals"
    streams.append(
        streams.day_path(signals, start.date()),
        {
            "ts": clock.iso(start + timedelta(seconds=10)),
            "at": clock.iso(start + timedelta(seconds=10)),
            "kind": "speaking",
            "platform": "meet",
            "code": "abc",
            "names": ["Me"],
        },
    )
    meeting = {"platform": "meet", "code": "abc", "kind": "meeting-start"}
    meeting["at"] = meeting["ts"] = clock.iso(start - timedelta(seconds=30))
    streams.append(
        streams.day_path(bench_root / "state/interactions", start.date()),
        {**record, "meeting": meeting},
    )

    written, skipped = cases.from_sources(
        paths.roots(), [cases.Source(source_id=ident, kind="interaction")]
    )

    assert (written, skipped) == ([f"int-{ident}"], [])
    stored = next(item for item in cases.load_cases(paths.roots()))
    assert stored.host == "test-host"
    assert cases.reference_speakers(paths.roots(), stored) == {"line-1": "Alice"}
    directory = cases.case_dir(paths.roots(), stored.id)
    coverage = json.loads((directory / "coverage.json").read_text())["lines"]
    assert [(item["id"], item["confident"]) for item in coverage] == [
        ("line-1", True),
        ("line-2", False),
    ]
    again = cases.from_sources(
        paths.roots(), [cases.Source(source_id=ident, kind="interaction")]
    )
    assert again == ([], [cases.Skip(ident, "already-a-case")])


# --- calibration hooks: masks, records, a setup's people and the cache ---


def diarization_setup(
    mask: str = "none",
    people_file: str | None = None,
    records_from: str | None = None,
):
    return setups.Setup.model_validate(
        {
            "name": "diarization",
            "kind": "diarization",
            "cases": ["interaction"],
            "diarization": {
                "mask": mask,
                "people_file": people_file,
                "records_from": records_from,
                "settings": {},
                "interactions": {},
            },
        }
    )


def sandbox_base(root: Path) -> Path:
    base = root / "sandbox"
    for name in ("state", "run", "config"):
        (base / name).mkdir(parents=True)
    return base


def test_each_fold_masks_its_own_half_of_the_reference_lines(bench_root):
    stored = upsert_case(bench_root)
    roots = paths.roots()
    assert sandbox.masked_lines(roots, stored, "none") == set()
    assert sandbox.masked_lines(roots, stored, "fold-1") == {"line-1"}
    assert sandbox.masked_lines(roots, stored, "fold-2") == {"line-2"}
    assert sandbox.masked_lines(roots, stored, "all") == {"line-1", "line-2"}


def test_a_fold_hides_one_lines_speaking_and_restores_the_prior_state(
    bench_root, monkeypatch
):
    stored = upsert_case(bench_root, meeting=True)
    seen: dict[str, Any] = {}

    def after(base):
        seen["speaking"] = [
            record["names"]
            for path in (base / "state/events/signals").glob("*.jsonl")
            for record in streams.read_day(path)
            if record["kind"] == "speaking"
        ]

    monkeypatch.setattr(sandbox, "call", fake_call([], after=after))
    setup = diarization_setup(mask="fold-1")

    result = sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert result.outcome == "ok"
    # Alice's own event is dropped inside the padded span; the clear starts it
    # and her state comes back after it.
    assert seen["speaking"] == [[], ["Alice"]]
    assert [line.masked for line in result.lines] == [True, False]


def test_mask_all_drops_every_speaking_signal(bench_root, monkeypatch):
    stored = upsert_case(bench_root, meeting=True)
    seen: dict[str, Any] = {}

    def after(base):
        seen["kinds"] = [
            record["kind"]
            for path in (base / "state/events/signals").glob("*.jsonl")
            for record in streams.read_day(path)
        ]

    monkeypatch.setattr(sandbox, "call", fake_call([], after=after))
    setup = diarization_setup(mask="all")

    sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert seen["kinds"] == ["meeting-start"]


def test_the_mask_reaches_the_fingerprint(bench_root):
    roots = paths.roots()
    plain = setups.manifest(diarization_setup(mask="none"), roots)
    masked = setups.manifest(diarization_setup(mask="fold-2"), roots)
    assert plain.fingerprint != masked.fingerprint
    assert masked.settings["mask"] == "fold-2"


def test_the_diarize_child_reads_the_analysis_cache(bench_root, monkeypatch):
    stored = upsert_case(bench_root)
    setup = interaction_setup()
    caches: list = []
    monkeypatch.setattr(sandbox, "call", fake_call([], caches=caches))

    sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert caches == [sandbox.diarize_cache(paths.roots()), None]
    assert caches[0] == paths.roots().state / "bench/.cache/diarize"


def test_the_run_saves_the_case_record_under_its_source_id(bench_root, monkeypatch):
    roots = paths.roots()
    stored = upsert_case(bench_root)
    setup = interaction_setup()
    manifest = setups.manifest(setup, roots)
    monkeypatch.setattr(sandbox, "call", fake_call([]))

    sandbox.run_diarization(setup, manifest, roots, stored)

    path = sandbox.records_directory(roots, setup) / f"{stored.id}.json"
    saved = json.loads(path.read_text())
    assert saved["input"] == stored.source_id == "abc"
    assert saved["outcome"] == "ok"


def test_a_setup_people_file_stands_in_for_the_hosts(bench_root):
    roots = paths.roots()
    stored = upsert_case(bench_root)
    (bench_root / "config/people.yaml").write_text("- name: Host Person\n")
    people = bench_root / "setup-people.yaml"
    people.write_text("- name: Alice\n")
    base = sandbox_base(bench_root)

    sandbox._write_diarization_config(
        base,
        roots,
        diarization_setup(people_file=str(people), records_from="s1"),
        stored,
    )

    written = yaml.safe_load((base / "config/people.yaml").read_text())
    assert [person["name"] for person in written] == ["Alice"]


def test_a_missing_setup_people_file_is_refused(bench_root):
    stored = upsert_case(bench_root)
    setup = diarization_setup(
        people_file=str(bench_root / "missing.yaml"), records_from="s1"
    )

    with pytest.raises(ValueError, match=r"people\.yaml not found"):
        sandbox._write_diarization_config(
            sandbox_base(bench_root), paths.roots(), setup, stored
        )


def test_a_people_file_reads_the_records_of_its_records_from(bench_root):
    roots = paths.roots()
    stored = upsert_case(bench_root)
    source = setups.Setup.model_validate(
        {
            "name": "s1",
            "kind": "diarization",
            "cases": ["interaction"],
            "diarization": {"settings": {}, "interactions": {}},
        }
    )
    config(bench_root, {"bench": {"setups": [source.model_dump(mode="json")]}})
    people = bench_root / "setup-people.yaml"
    people.write_text(
        "- name: Alice\n  voices:\n"
        f"    - host: {stored.host}\n      interaction: abc\n      cluster: c0\n"
        f"    - host: {stored.host}\n      interaction: other\n      cluster: c1\n"
    )
    setup = diarization_setup(people_file=str(people), records_from="s1")
    directory = sandbox.records_source(roots, setup)
    assert directory == sandbox.records_directory(roots, source)
    other = stored.model_copy(update={"id": "int-other", "source_id": "other"})
    sandbox.save_case_record(directory, stored, {"outcome": "ok"})
    sandbox.save_case_record(
        directory, other, {"outcome": "ok", "clusters": {"c1": {}}}
    )

    sandbox._write_diarization_config(sandbox_base(bench_root), roots, setup, stored)

    copied = [
        record
        for path in (bench_root / "sandbox/state/diarization").glob("*.jsonl")
        for record in streams.read_day(path)
    ]
    assert [record["input"] for record in copied] == ["other"]


def test_a_people_file_needs_records_from():
    with pytest.raises(ValueError, match="needs records_from"):
        diarization_setup(people_file="/tmp/people.yaml")
    assert diarization_setup(people_file="/tmp/people.yaml", records_from="s1")


def test_an_unknown_records_from_is_refused(bench_root):
    config(bench_root, {"bench": {"setups": []}})
    stored = upsert_case(bench_root)
    people = bench_root / "setup-people.yaml"
    people.write_text(
        "- name: Alice\n  voices:\n"
        f"    - host: {stored.host}\n      interaction: other\n      cluster: c0\n"
    )
    setup = diarization_setup(people_file=str(people), records_from="nope")

    with pytest.raises(ValueError, match="unknown setup"):
        sandbox._write_diarization_config(
            sandbox_base(bench_root), paths.roots(), setup, stored
        )


def test_records_from_reaches_the_fingerprint(bench_root):
    roots = paths.roots()
    first = setups.manifest(
        diarization_setup(people_file="/tmp/p.yaml", records_from="s1"), roots
    )
    second = setups.manifest(
        diarization_setup(people_file="/tmp/p.yaml", records_from="s2"), roots
    )
    assert first.fingerprint != second.fingerprint
    assert first.settings["records_from"] == "s1"


def test_masked_lines_score_in_their_own_rows(bench_root):
    roots = paths.roots()
    stored = upsert_case(bench_root)
    (bench_root / "config/people.yaml").write_text("- name: Alice\n")
    directory = cases.case_dir(roots, stored.id)
    (directory / "signals.json").write_text(
        json.dumps(
            {"signals": [{"kind": "meeting-start", "platform": "meet", "code": "abc"}]}
        )
    )
    (directory / "reference_speakers.yaml").write_text("line-1: Alice\nline-2: Bob\n")
    cases.accept(roots, [stored.id], by="owner")
    manifest = setups.manifest(diarization_setup(mask="fold-1"), roots)
    result = BenchResult(
        setup=manifest,
        outcome="ok",
        ts=clock.iso(),
        seconds=20.0,
        diarize_ms=2000,
        lines=[
            ResultLine(id="line-1", seconds=10.0, name="Alice", cluster="c0"),
            ResultLine(
                id="line-2", seconds=10.0, name="Alice", cluster="c1", masked=True
            ),
        ],
    )
    documents.write_json(
        directory / "results" / f"{manifest.fingerprint}.json",
        result.model_dump(mode="json", exclude_none=True),
    )

    built = report.rows(roots)
    rows = {(row.measure, row.lines): row for row in built}

    assert rows[("speaker_accuracy", "unmasked")].score == 100.0
    assert rows[("cluster_accuracy", "unmasked")].score is None
    assert rows[("voiceprint_far", "masked")].score == 100.0
    assert rows[("cluster_accuracy", "masked")].score == 100.0
    assert next(row for row in built if row.measure == "diarize_rtf").lines is None
    assert "lines masked" in report.render([rows[("voiceprint_far", "masked")]])


def test_masking_covers_the_padded_window_of_a_line():
    """`browser_seconds` pads a line, so the mask pads its span the same way."""
    start = clock.parse_iso("2026-12-03T09:00:00.000Z")
    meeting = {
        "kind": "meeting-start",
        "platform": "meet",
        "code": "abc",
        "at": clock.iso(start - timedelta(seconds=5)),
    }

    def speaking(seconds: float, *names: str) -> dict[str, Any]:
        return {
            "kind": "speaking",
            "platform": "meet",
            "code": "abc",
            "at": clock.iso(start + timedelta(seconds=seconds)),
            "names": list(names),
        }

    first = {
        "id": "line-1",
        "start": clock.iso(start),
        "end": clock.iso(start + timedelta(seconds=10)),
    }
    second = {
        "id": "line-2",
        "start": first["end"],
        "end": clock.iso(start + timedelta(seconds=20)),
    }
    signals = [
        meeting,
        speaking(0, "Alice"),
        speaking(4, "Bob"),
        speaking(10, "Bob"),
    ]
    peek = cases.InteractionsPeek(speaker_pad_s=0.5)
    span = (clock.parse_iso(first["start"]), clock.parse_iso(first["end"]))

    masked = sandbox.mask_signals(signals, [span], 0.5)

    assert browser_seconds(first, meeting, masked, peek) == {}
    assert browser_seconds(second, meeting, masked, peek) == {
        "Bob": pytest.approx(10.0)
    }


def test_masking_merges_spans_and_a_meeting_end_clears_the_restore():
    start = clock.parse_iso("2026-12-03T09:00:00.000Z")

    def event(kind: str, seconds: float, *names: str) -> dict[str, Any]:
        return {
            "kind": kind,
            "platform": "meet",
            "code": "abc",
            "at": clock.iso(start + timedelta(seconds=seconds)),
            "names": list(names),
        }

    signals = [
        event("meeting-start", -5),
        event("speaking", 1, "Alice"),
        event("meeting-end", 3),
    ]
    spans = [
        (start, start + timedelta(seconds=2)),
        (start + timedelta(seconds=3), start + timedelta(seconds=4)),
    ]

    masked = sandbox.mask_signals(signals, spans, 0.5)

    speaking = [record for record in masked if record["kind"] == "speaking"]
    # The two spans merge, Alice's event is dropped, and the meeting's end
    # leaves nothing to restore.
    assert [record["names"] for record in speaking] == [[]]


def test_the_record_key_ignores_the_matching_knobs(bench_root):
    roots = paths.roots()

    def setup(settings: dict, interactions: dict | None = None, mask: str = "none"):
        return setups.Setup.model_validate(
            {
                "name": "s",
                "kind": "diarization",
                "cases": ["interaction"],
                "diarization": {
                    "mask": mask,
                    "settings": settings,
                    "interactions": interactions or {},
                },
            }
        )

    stage1 = setup({"cluster_threshold": 1.1})
    stage2 = setup(
        {"cluster_threshold": 1.1, "voiceprint_threshold": 0.7},
        {"speaker_precedence": "cluster_vote"},
        mask="fold-1",
    )
    assert sandbox.clustering_id(roots, stage1) == sandbox.clustering_id(roots, stage2)
    retuned = setup({"cluster_threshold": 0.9})
    assert sandbox.clustering_id(roots, retuned) != sandbox.clustering_id(roots, stage1)


def records_setup(bench_root: Path, people: str) -> tuple[setups.Setup, Path]:
    """A configured clustering setup and a later one that reads its records."""
    source = setups.Setup.model_validate(
        {
            "name": "s1",
            "kind": "diarization",
            "cases": ["interaction"],
            "diarization": {"settings": {}, "interactions": {}},
        }
    )
    config(bench_root, {"bench": {"setups": [source.model_dump(mode="json")]}})
    path = bench_root / "setup-people.yaml"
    path.write_text(people)
    setup = diarization_setup(people_file=str(path), records_from="s1")
    return setup, sandbox.records_source(paths.roots(), setup)


def test_a_people_file_without_records_dir_fails_the_case(bench_root):
    stored = upsert_case(bench_root)
    setup, _directory = records_setup(
        bench_root,
        "- name: Alice\n  voices:\n    - host: test-host\n"
        "      interaction: other\n      cluster: c0\n",
    )

    result = sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert result.outcome == "failed"
    assert "no saved records" in (result.error or "")


def test_a_missing_referenced_record_fails_the_case(bench_root):
    stored = upsert_case(bench_root)
    setup, directory = records_setup(
        bench_root,
        "- name: Alice\n  voices:\n    - host: test-host\n"
        "      interaction: other\n      cluster: c0\n",
    )
    other = stored.model_copy(update={"id": "int-other", "source_id": "somebody"})
    sandbox.save_case_record(directory, other, {"outcome": "ok"})

    result = sandbox.run_diarization(
        setup, setups.manifest(setup, paths.roots()), paths.roots(), stored
    )

    assert result.outcome == "failed"
    assert "no record for test-host/other" in (result.error or "")


def test_a_people_file_setup_copies_no_live_voices(bench_root):
    roots = paths.roots()
    stored = upsert_case(bench_root)
    before = clock.parse_iso(stored.start) - timedelta(days=3)
    streams.append(
        streams.day_path(bench_root / "state/voices", before.date()),
        {
            "ts": clock.iso(),
            "kind": "sample",
            "name": "Alice",
            "source": "signal",
            "host": stored.host,
            "start": clock.iso(before),
            "end": clock.iso(before + timedelta(seconds=10)),
            "duration_s": 10.0,
            "setup": "x",
            "embedding_b64": "AAAA",
        },
    )
    setup, _directory = records_setup(bench_root, "- name: Alice\n")

    sandbox._write_diarization_config(sandbox_base(bench_root), roots, setup, stored)

    assert not list((bench_root / "sandbox/state/voices").glob("*.jsonl"))


def test_the_runner_stores_the_enrolled_names(bench_root, monkeypatch):
    stored = upsert_case(bench_root)
    setup, _directory = records_setup(bench_root, "- name: Alice\n")
    monkeypatch.setattr(sandbox, "call", fake_call([]))

    summary = runner.run(paths.roots(), setup)

    assert summary.ok == 1
    written = json.loads(
        (
            cases.case_dir(paths.roots(), stored.id)
            / "results"
            / f"{summary.fingerprint}.json"
        ).read_text()
    )
    assert written["known"] == ["Alice"]


def test_a_meeting_end_soon_after_the_case_comes_along(bench_root):
    """A `speaking` change before the meeting-end must not hide it."""
    config(bench_root, {"bench": BENCH, "interactions": OWNER})
    start = clock.utc_now().replace(microsecond=0) - timedelta(hours=2)
    end = start + timedelta(seconds=20)
    signals = bench_root / "state/events/signals"
    for kind, moment in (
        ("speaking", end + timedelta(seconds=1)),
        ("meeting-end", end + timedelta(seconds=3)),
        ("meeting-start", end + timedelta(seconds=60)),
    ):
        streams.append(
            streams.day_path(signals, moment.date()),
            {
                "ts": clock.iso(moment),
                "at": clock.iso(moment),
                "kind": kind,
                "platform": "meet",
                "code": "abc",
                "names": [],
            },
        )
    candidate = cases.Candidate(
        kind="interaction",
        source_id="abc",
        start=start,
        end=end,
        channel=None,
        language=None,
        text="doc.md",
        raw=False,
        live=cases.Live(),
        ts=clock.iso(),
    )

    found = cases.interaction_signals(paths.roots(), candidate)

    assert [record["kind"] for record in found] == ["speaking", "meeting-end"]
