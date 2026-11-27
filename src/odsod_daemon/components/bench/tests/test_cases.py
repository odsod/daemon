import json
import os
import subprocess
import wave
from datetime import timedelta
from pathlib import Path

from typer.testing import CliRunner

from odsod_daemon.components.bench import cases, runner, sandbox, setups
from odsod_daemon.components.bench.cli import app
from odsod_daemon.components.bench.contract import Live
from odsod_daemon.components.bench.tests.conftest import (
    DATA,
    add_asr,
    add_interaction,
    add_text,
    add_utterance,
    config,
    write_audio,
)
from odsod_daemon.lib import audio, clock, paths, streams

BENCH = {
    "cases": {
        "ambient_per_language": 2,
        "dictation": 2,
        "interactions": 1,
        "min_s": 2,
        "max_s": 30,
        "max_per_hour": 1,
        "seed": 7,
    }
}


def case_source(
    root: Path,
    *,
    channel: str = "mic",
    language: str = "sv",
    hours_ago: int = 1,
    name: str = "sv-udhr-article1",
    text: str = "Ett test om Ångström.",
):
    base = audio.hour_start(clock.utc_now()) - timedelta(hours=hours_ago)
    source = "mic" if channel == "dic" else channel
    start, end = write_audio(root, source, name, start=base)
    ident = f"{channel}-{clock.iso(start)}-{name}"
    record = add_utterance(root, ident=ident, channel=channel, start=start, end=end)
    add_text(root, record, text=text, language=language)
    add_asr(root, record)
    return start, end


def make_targets(**overrides) -> setups.CaseTargets:
    return setups.CaseTargets.model_validate({**BENCH["cases"], **overrides})


def source_clip(state: Path, *, text: str = "Ett test.", hours_ago: int = 2) -> str:
    """Write an ambient clip, its utterance and its text record in a state root."""
    base = audio.hour_start(clock.utc_now()) - timedelta(hours=hours_ago)
    with wave.open(str(DATA / "sv-udhr-article1.wav")) as handle:
        pcm = handle.readframes(handle.getnframes())
    path = audio.hour_file(state, "mic", base)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pcm)
    end = base + timedelta(seconds=len(pcm) / audio.BYTES_PER_SECOND)
    ident = f"mic-{clock.iso(base)}-{hours_ago}"
    record = {
        "ts": clock.iso(end),
        "kind": "utterance",
        "id": ident,
        "channel": "mic",
        "start": clock.iso(base),
        "end": clock.iso(end),
    }
    streams.append(streams.day_path(state / "utterances/ambient", base.date()), record)
    streams.append(
        streams.day_path(state / "text", base.date()),
        {
            **record,
            "kind": "text",
            "input": ident,
            "outcome": "ok" if text else "empty",
            "text": text,
            "language": "sv",
            "raw": False,
            "setup": "asr-setup",
            "ms": 100,
        },
    )
    return ident


def test_cases_from_a_file_write_the_chosen_sources(bench_root, tmp_path):
    """ADR-0019: a chosen source gives a case; a given reference replaces the
    draft and `""` means no speech."""
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    speech = source_clip(bench_root / "state", hours_ago=2)
    silent = source_clip(bench_root / "state", text="", hours_ago=3)
    remote = source_clip(bench_root / "state/hosts/box", text="Fjärrtext.", hours_ago=4)
    listing = tmp_path / "ids.jsonl"
    listing.write_text(
        "\n".join(
            json.dumps(line)
            for line in (
                {"source_id": speech, "reference": "Rätt text.\n"},
                {"source_id": silent, "reference": ""},
                {"source_id": remote, "host": "box"},
                {"source_id": speech},
            )
        )
    )

    runner = CliRunner()
    result = runner.invoke(app, ["cases", "--from", str(listing), "--json"])
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert document["written"] == [speech, silent, remote]
    assert document["skipped"] == [{"source_id": speech, "reason": "already-a-case"}]
    for case_id, expected in (
        (speech, "Rätt text.\n"),
        (silent, ""),
        (remote, "Fjärrtext."),
    ):
        directory = cases.case_dir(roots, case_id)
        assert (directory / "reference.txt").read_text() == expected
        review = json.loads((directory / "review.json").read_text())
        assert review["state"] == "draft"
    assert (cases.case_dir(roots, silent) / "audio.wav").exists()
    assert (cases.case_dir(roots, remote) / "audio.wav").exists()


def test_cases_from_a_file_skip_a_case_without_audio(bench_root, tmp_path):
    config(bench_root, {"bench": BENCH})
    ident = source_clip(bench_root / "state", hours_ago=2)
    for path in (bench_root / "state/audio/mic").glob("*.pcm"):
        path.unlink()
    listing = tmp_path / "ids.jsonl"
    listing.write_text(json.dumps({"source_id": ident}) + "\n")

    result = CliRunner().invoke(app, ["cases", "--from", str(listing), "--json"])
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert document["written"] == []
    assert document["skipped"] == [{"source_id": ident, "reason": "audio-gone"}]


def test_cases_from_a_file_refuse_an_unknown_id(bench_root, tmp_path):
    config(bench_root, {"bench": BENCH})
    listing = tmp_path / "ids.jsonl"
    listing.write_text(json.dumps({"source_id": "nope"}) + "\n")
    result = CliRunner().invoke(app, ["cases", "--from", str(listing)])
    assert result.exit_code == 1
    assert "unknown source id: nope" in result.output


def test_an_empty_reference_is_a_case_to_run(bench_root):
    """ADR-0019: an empty reference.txt means no speech, not a missing one."""
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    ident = source_clip(bench_root / "state", hours_ago=2)
    cases.top_up(roots, make_targets(ambient_per_language=1), seed=7)
    (cases.case_dir(roots, ident) / "reference.txt").write_text("")

    class Accepts:
        def accepts(self, kind: str) -> bool:
            return True

        def run(self, cases: list, *, isolated: bool = False) -> list:
            return []

    selected = runner.select(roots, Accepts(), fingerprint="fp")
    assert [case.id for case in selected] == [ident]


def test_cases_fill_each_stratum_at_most_per_hour(bench_root):
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    for hour in (2, 3, 4):
        case_source(bench_root, channel="mic", hours_ago=hour)
        case_source(
            bench_root,
            channel="mic",
            hours_ago=hour,
            name="en-chinese-feet",
            language="en",
        )
    for hour in (2, 3):
        case_source(bench_root, channel="dic", hours_ago=hour, language="en")
    case_source(bench_root, channel="sys", hours_ago=2)
    start = clock.utc_now() - timedelta(hours=2)
    add_interaction(bench_root, start, start + timedelta(seconds=30))

    written = cases.top_up(roots, make_targets(), seed=7)
    stored = cases.load_cases(roots)
    assert len(written) == len(stored)
    keys = [(case.kind, case.channel, case.language) for case in stored]
    assert keys.count(("ambient", "mic", "sv")) == 2
    assert keys.count(("ambient", "mic", "en")) == 2
    assert keys.count(("dictation", "dic", "en")) == 2
    assert keys.count(("interaction", None, None)) == 1
    per_stratum: dict[tuple, list[str]] = {}
    for case in stored:
        key = (case.kind, case.channel, case.language)
        per_stratum.setdefault(key, []).append(
            clock.parse_iso(case.start).strftime("%Y%m%dT%H")
        )
    for hours in per_stratum.values():
        assert all(hours.count(hour) <= 1 for hour in set(hours))
    # A second run has nothing left to add.
    assert cases.top_up(roots, make_targets(), seed=7) == []


def test_case_directory_holds_everything(bench_root):
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    start, end = case_source(bench_root)
    (bench_root / "config/glossary.yaml").write_text("- term: Ångström\n")
    case_id = cases.top_up(roots, make_targets(), seed=7)[0]
    directory = cases.case_dir(roots, case_id)

    stored = json.loads((directory / "case.json").read_text())
    assert stored["id"] == case_id == f"mic-{clock.iso(start)}-sv-udhr-article1"
    assert stored["kind"] == "ambient" and stored["channel"] == "mic"
    assert stored["language"] == "sv" and stored["host"] == "test-host"
    assert stored["source_id"] == case_id
    assert (directory / "live.json").exists()
    assert (directory / "review.json").exists()
    assert (directory / "reference.txt").read_text() == "Ett test om Ångström."
    with wave.open(str(directory / "audio.wav")) as handle:
        assert handle.getframerate() == 16000 and handle.getnchannels() == 1
        assert handle.getnframes() == round((end - start).total_seconds() * 16000)
    review = json.loads((directory / "review.json").read_text())
    assert review["state"] == "draft" and review["drafted_by"] == "bench"

    live = json.loads((directory / "live.json").read_text())
    assert live["text"] == "Ett test om Ångström."
    assert live["asr"][0]["backend"] == "whisper"
    results = list((directory / "results").glob("live-*.json"))
    assert len(results) == 1
    result = json.loads(results[0].read_text())
    assert result["setup"]["name"] == "live"


def test_interaction_case_writes_both_channels(bench_root):
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    start = clock.utc_now() - timedelta(hours=2)
    write_audio(bench_root, "mic", start=start)
    write_audio(bench_root, "sys", start=start)
    add_interaction(bench_root, start, start + timedelta(seconds=20), ident="abc")
    written = cases.top_up(roots, make_targets(), seed=7)
    assert written == ["int-abc"]
    directory = cases.case_dir(roots, "int-abc")
    assert (directory / "mic.wav").exists() and (directory / "sys.wav").exists()
    assert (directory / "document.md").read_text() == "# Meeting\n"
    reference = (directory / "reference.md").read_text()
    assert "## Decided" in reference and "## Next" in reference


def test_list_accept_and_hash_mismatch(bench_root):
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    case_source(bench_root)
    case_id = cases.top_up(roots, make_targets(), seed=7)[0]
    runner = CliRunner()

    listed = runner.invoke(app, ["list", "--json"])
    assert listed.exit_code == 0, listed.output
    document = json.loads(listed.output)
    assert document["cases"][0]["id"] == case_id
    assert document["cases"][0]["state"] == "draft"
    assert document["cases"][0]["length_s"] > 2

    drafted = runner.invoke(app, ["accept", case_id, "--draft-by", "agent"])
    assert drafted.exit_code == 0, drafted.output
    assert cases.review(roots, cases.load_cases(roots)[0]).state == "draft"

    accepted = runner.invoke(app, ["accept", case_id, "--by", "owner"])
    assert accepted.exit_code == 0, accepted.output
    review = cases.review(roots, cases.load_cases(roots)[0])
    assert review.state == "accepted" and review.accepted_by == "owner"
    assert review.reference_sha256 == cases.reference_sha256(
        roots, cases.load_cases(roots)[0]
    )

    (cases.case_dir(roots, case_id) / "reference.txt").write_text("Ny text.\n")
    assert not cases.is_accepted(roots, cases.load_cases(roots)[0])

    filtered = runner.invoke(app, ["list", "--state", "accepted"])
    assert filtered.output.strip() == ""


def test_delete_removes_the_case(bench_root):
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    case_source(bench_root)
    case_id = cases.top_up(roots, make_targets(), seed=7)[0]
    runner = CliRunner()
    assert runner.invoke(app, ["delete", "nope"]).exit_code == 1
    deleted = runner.invoke(app, ["delete", case_id])
    assert deleted.exit_code == 0, deleted.output
    assert not cases.case_dir(roots, case_id).exists()
    assert cases.load_cases(roots) == []


def test_retention_keeps_case_audio(bench_root):
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    base = audio.hour_start(clock.utc_now()) - timedelta(days=30)
    start, end = write_audio(bench_root, "mic", start=base)
    candidate = cases.Candidate(
        kind="ambient",
        source_id=f"mic-{clock.iso(start)}",
        start=start,
        end=end,
        channel="mic",
        language="sv",
        text="Gammalt.",
        raw=False,
        live=Live(),
        ts=clock.iso(),
    )
    directory = cases.write_case(roots, candidate)
    assert (directory / "audio.wav").exists()

    completed = subprocess.run(
        [sandbox.console_script(), "retention"],
        env={**os.environ},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert not audio.hour_file(bench_root / "state", "mic", start).exists()
    assert (directory / "audio.wav").exists()


def test_pick_draws_at_random_with_the_seed(bench_root):
    base = audio.hour_start(clock.utc_now()) - timedelta(days=1)
    candidates = [
        cases.Candidate(
            kind="dictation",
            source_id=f"dic-{hour}",
            start=base + timedelta(hours=hour),
            end=base + timedelta(hours=hour, seconds=5),
            channel="dic",
            language="en",
            text="Test.",
            raw=False,
            live=Live(),
            ts=clock.iso(),
        )
        for hour in range(20)
    ]
    targets = make_targets(dictation=3)
    draws = {
        tuple(
            item.source_id
            for item in cases.pick(paths.roots(), candidates, targets, seed=seed)
        )
        for seed in range(5)
    }
    assert all(len(draw) == 3 for draw in draws)
    assert len(draws) > 1
    first = cases.pick(paths.roots(), candidates, targets, seed=0)
    assert cases.pick(paths.roots(), candidates, targets, seed=0) == first
