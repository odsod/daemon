"""The time-ordered replay: each case teaches the next one its names."""

from __future__ import annotations

import json
from datetime import timedelta

import yaml
from typer.testing import CliRunner

from odsod_daemon.components.bench import cases, replay, sandbox, setups
from odsod_daemon.components.bench.cli import app
from odsod_daemon.components.bench.contract import BenchCase, ResultLine
from odsod_daemon.components.bench.tests.conftest import DATA, config
from odsod_daemon.lib import clock, documents, paths, streams

BENCH = {
    "cases": {
        "ambient_per_language": 0,
        "dictation": 0,
        "interactions": 2,
        "min_s": 2,
        "max_s": 30,
        "max_per_hour": 1,
        "seed": 3,
    }
}
SETUP = {
    "name": "diarization",
    "kind": "diarization",
    "cases": ["interaction"],
    "diarization": {
        "settings": {},
        "interactions": {"speaker_precedence": "signals_first"},
    },
}
CASE = BenchCase(
    id="int-a",
    kind="interaction",
    host="h",
    start="2026-12-03T09:00:00Z",
    end="2026-12-03T09:00:20Z",
    source_id="a",
    created="2026-12-03T09:00:00Z",
)


def stored_case(
    roots: paths.Roots,
    *,
    ident: str,
    source_id: str,
    start,
    seconds: float = 12,
    truth: str = "Alice",
) -> BenchCase:
    """One case directory: the lines, the truth and a second of real audio."""
    case = BenchCase(
        id=ident,
        kind="interaction",
        host="test-host",
        start=clock.iso(start),
        end=clock.iso(start + timedelta(seconds=seconds)),
        source_id=source_id,
        created=clock.iso(),
    )
    directory = cases.case_dir(roots, ident)
    directory.mkdir(parents=True)
    documents.write_json(directory / "case.json", case.model_dump(mode="json"))
    documents.write_json(
        directory / "lines.json",
        {
            "lines": [
                {
                    "id": f"{ident}-1",
                    "start": case.start,
                    "end": case.end,
                    "channel": "sys",
                    "name": truth,
                    "text": "Hej",
                }
            ]
        },
    )
    (directory / "reference.md").write_text("# Decisions\n")
    (directory / "reference_speakers.yaml").write_text(f"{ident}-1: {truth}\n")
    (directory / "sys.wav").write_bytes((DATA / "sv-udhr-article1.wav").read_bytes())
    return case


def make_call(seen: dict):
    """A fake child that names the line from the sandbox's own people file."""

    def call(args, base, *, timeout_s=None, label=None, cache=None):
        if args[:2] == ["diarize", "run"]:
            streams.append(
                streams.day_path(base / "state/diarization", clock.utc_now().date()),
                {
                    "ts": clock.iso(),
                    "kind": "diarization",
                    "input": args[args.index("--id") + 1],
                    "outcome": "ok",
                    "channel": args[args.index("--channel") + 1],
                    "start": args[args.index("--start") + 1],
                    "end": args[args.index("--end") + 1],
                    "segments": [],
                    "clusters": {},
                    "setup": "s",
                    "ms": 2500,
                },
            )
            return None
        path = base / "config/people.yaml"
        entries = (yaml.safe_load(path.read_text()) if path.exists() else None) or []
        seen["people"].append([person["name"] for person in entries])
        name = entries[0]["name"] if entries else "Speaker 1"
        lines = sorted(
            (
                record
                for day in (base / "state/text").glob("*.jsonl")
                for record in streams.read_day(day)
            ),
            key=lambda record: record["start"],
        )
        body = "".join(
            f"[10:00:00] **{name}:** Hej <!-- id:{line['input']} spk:c0 -->\n"
            for line in lines
        )
        documents.write(
            base / "state/documents/interactions/doc.md",
            "---\ntype: interaction\n---\n\n# T\n\n## Transcript\n\n" + body,
        )
        return None

    return call


def test_only_a_long_clear_cluster_is_learned():
    truth = {"l1": "Alice", "l2": "Alice"}
    clear = sandbox.RunResult(
        case=CASE,
        outcome="ok",
        lines=[
            ResultLine(id="l1", seconds=6.0, name="Speaker 1", cluster="c0"),
            ResultLine(id="l2", seconds=6.0, name="Speaker 1", cluster="c0"),
        ],
    )
    assert replay.learned(CASE, clear, truth) == [
        replay.Learned(host="h", source_id="a", cluster="c0", name="Alice")
    ]

    def with_lines(*lines: ResultLine) -> sandbox.RunResult:
        return sandbox.RunResult(case=CASE, outcome="ok", lines=list(lines))

    short = with_lines(ResultLine(id="l1", seconds=9.0, name="S", cluster="c0"))
    assert replay.learned(CASE, short, truth) == []

    mixed = with_lines(
        ResultLine(id="l1", seconds=12.0, name="S", cluster="c0"),
        ResultLine(id="l2", seconds=8.0, name="S", cluster="c0"),
    )
    assert replay.learned(CASE, mixed, {"l1": "Alice", "l2": "Bob"}) == []

    loose = with_lines(ResultLine(id="l1", seconds=12.0, name="S", cluster=None))
    assert replay.learned(CASE, loose, {"l1": "Alice"}) == []


def test_the_people_file_groups_one_entry_per_name():
    found = [
        replay.Learned("h", "a", "c0", "Alice"),
        replay.Learned("h", "b", "c1", "Alice"),
        replay.Learned("h", "c", "c0", "Bob"),
    ]
    entries = replay.people(found)
    assert [person.name for person in entries] == ["Alice", "Bob"]
    assert [voice.interaction for voice in entries[0].voices] == ["a", "b"]


def test_a_replay_teaches_each_case_the_names_of_the_earlier_ones(
    bench_root, monkeypatch
):
    config(bench_root, {"bench": BENCH, "interactions": {"owner_name": "Owner"}})
    roots = paths.roots()
    start = clock.utc_now() - timedelta(hours=4)
    stored_case(roots, ident="int-a", source_id="a", start=start)
    stored_case(roots, ident="int-b", source_id="b", start=start + timedelta(hours=1))
    seen: dict = {"people": []}
    monkeypatch.setattr(sandbox, "call", make_call(seen))

    report = replay.run(roots, setups.Setup.model_validate(SETUP))

    assert [step.case for step in report.steps] == ["int-a", "int-b"]
    first, second = report.steps
    assert (first.named, first.correct, first.false_name) == (0.0, 0.0, 0.0)
    assert (second.named, second.correct, second.false_name) == (100.0, 100.0, 0.0)
    assert seen["people"] == [[], ["Alice"]]
    assert "named 100%" in replay.render(report)


def test_the_replay_command_prints_one_line_per_step(bench_root, monkeypatch):
    config(bench_root, {"bench": {**BENCH, "setups": [SETUP]}})
    roots = paths.roots()
    start = clock.utc_now() - timedelta(hours=4)
    stored_case(roots, ident="int-a", source_id="a", start=start)
    stored_case(roots, ident="int-b", source_id="b", start=start + timedelta(hours=1))
    monkeypatch.setattr(sandbox, "call", make_call({"people": []}))

    text = CliRunner().invoke(app, ["replay", "diarization"])

    assert text.exit_code == 0, text.output
    assert text.output.count("named 0%") == 1
    assert "correct 100% false-name 0%" in text.output
    as_json = CliRunner().invoke(app, ["replay", "diarization", "--json"])
    assert as_json.exit_code == 0, as_json.output
    document = yaml.safe_load(as_json.output)
    assert [step["case"] for step in document["steps"]] == ["int-a", "int-b"]


def test_a_step_names_only_real_names(bench_root):
    """`named` counts every real name, so it is `correct` plus `false_name`."""
    roots = paths.roots()
    start = clock.utc_now() - timedelta(hours=4)
    case = stored_case(roots, ident="int-a", source_id="a", start=start, seconds=12)
    (cases.case_dir(roots, case.id) / "lines.json").write_text(
        json.dumps(
            {
                "lines": [
                    {
                        "id": "l1",
                        "start": case.start,
                        "end": clock.iso(start + timedelta(seconds=6)),
                        "channel": "sys",
                        "name": "Alice",
                        "text": "Hej",
                    },
                    {
                        "id": "l2",
                        "start": clock.iso(start + timedelta(seconds=6)),
                        "end": case.end,
                        "channel": "sys",
                        "name": "Bob",
                        "text": "Hej",
                    },
                ]
            }
        )
    )
    truth = {"l1": "Alice", "l2": "Bob"}

    def run_step(*lines: ResultLine) -> replay.Step:
        return replay.step(
            roots,
            case,
            sandbox.RunResult(case=case, outcome="ok", lines=list(lines)),
            truth,
            {"owner"},
        )

    named = run_step(
        ResultLine(id="l1", seconds=6.0, name="Alice"),
        ResultLine(id="l2", seconds=6.0, name="Carol"),
    )
    assert (named.named, named.correct, named.false_name) == (100.0, 50.0, 50.0)
    assert named.named == named.correct + named.false_name

    placeholders = run_step(
        ResultLine(id="l1", seconds=6.0, name="Speaker 1"),
        ResultLine(id="l2", seconds=6.0, name="Owner"),
    )
    assert (placeholders.named, placeholders.correct, placeholders.false_name) == (
        0.0,
        0.0,
        0.0,
    )

    misspelt = run_step(
        ResultLine(id="l1", seconds=6.0, name="Others"),
        ResultLine(id="l2", seconds=6.0, name="Room"),
    )
    assert (misspelt.named, misspelt.correct, misspelt.false_name) == (0.0, 0.0, 0.0)


def test_a_replay_uses_only_its_own_records(bench_root, monkeypatch):
    """A set `records_from` is ignored, and the live cache stays untouched."""
    source = {
        "name": "s1",
        "kind": "diarization",
        "cases": ["interaction"],
        "diarization": {"settings": {}, "interactions": {}},
    }
    config(
        bench_root,
        {
            "bench": {**BENCH, "setups": [SETUP, source]},
            "interactions": {"owner_name": "Owner"},
        },
    )
    roots = paths.roots()
    start = clock.utc_now() - timedelta(hours=4)
    stored_case(roots, ident="int-a", source_id="a", start=start)
    stored_case(roots, ident="int-b", source_id="b", start=start + timedelta(hours=1))
    monkeypatch.setattr(sandbox, "call", make_call({"people": []}))
    setup = setups.Setup.model_validate(
        {
            **SETUP,
            "diarization": {**SETUP["diarization"], "records_from": "s1"},
        }
    )

    report = replay.run(roots, setup)

    first, second = report.steps
    assert first.named == 0.0
    assert (second.named, second.correct, second.false_name) == (100.0, 100.0, 0.0)
    assert not (roots.state / "bench/.cache/records").exists()
