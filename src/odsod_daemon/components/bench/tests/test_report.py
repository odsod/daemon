import json
import shutil
from datetime import timedelta
from pathlib import Path

from typer.testing import CliRunner

from odsod_daemon.components.bench import cases, report, setups
from odsod_daemon.components.bench.cli import app
from odsod_daemon.components.bench.contract import (
    BenchCase,
    BenchResult,
    ModelRef,
    Outcome,
    ResultLine,
    SetupManifest,
)
from odsod_daemon.components.bench.tests.conftest import (
    add_asr,
    add_text,
    add_utterance,
    config,
    write_audio,
)
from odsod_daemon.lib import audio, clock, documents, paths

BENCH = {
    "cases": {
        "ambient_per_language": 5,
        "dictation": 5,
        "interactions": 0,
        "min_s": 2,
        "max_s": 30,
        "max_per_hour": 2,
        "seed": 3,
    }
}


def make_cases(root: Path) -> list[str]:
    base = audio.hour_start(clock.utc_now())
    for hour, channel in ((1, "mic"), (2, "mic"), (3, "dic")):
        source = "mic" if channel == "dic" else channel
        start, end = write_audio(root, source, start=base - timedelta(hours=hour))
        ident = f"{channel}-{clock.iso(start)}-{hour}"
        record = add_utterance(root, ident=ident, channel=channel, start=start, end=end)
        add_text(root, record, language="en" if channel == "dic" else "sv")
        add_asr(root, record)
    return cases.top_up(
        paths.roots(),
        setups.CaseTargets.model_validate(BENCH["cases"]),
        seed=3,
    )


def add_result(
    roots: paths.Roots,
    case,
    *,
    name: str = "large",
    fingerprint: str = "fp1",
    outcome: Outcome = "ok",
    output: str | None = None,
    latency_ms: int | None = 120,
) -> None:
    manifest = SetupManifest(
        name=name,
        kind="pipeline",
        model=ModelRef(name="ggml-large-v3"),
        commit="abc",
        fingerprint=fingerprint,
    )
    result = BenchResult(
        setup=manifest,
        outcome=outcome,
        output=output,
        latency_ms=latency_ms,
        error="boom" if outcome == "failed" else None,
        ts=clock.iso(),
    )
    documents.write_json(
        cases.case_dir(roots, case.id) / "results" / f"{fingerprint}.json",
        result.model_dump(mode="json", exclude_none=True),
    )


def setup_cases(bench_root: Path) -> tuple[paths.Roots, dict[str, str]]:
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    (bench_root / "config/glossary.yaml").write_text("- term: Ångström\n")
    written = make_cases(bench_root)
    stored = {case.kind: case for case in cases.load_cases(roots)}
    assert len(written) == 3
    for case in cases.load_cases(roots):
        shutil.rmtree(cases.case_dir(roots, case.id) / "results", ignore_errors=True)

    ambient = stored["ambient"]
    (cases.case_dir(roots, ambient.id) / "reference.txt").write_text(
        "hej på Ångström\n"
    )
    cases.accept(roots, [ambient.id], by="owner")
    add_result(roots, ambient, output="hej på Ångström")

    other = next(
        case
        for case in cases.load_cases(roots)
        if case.kind == "ambient" and case.id != ambient.id
    )
    add_result(roots, other, output="annat")

    dictation = stored["dictation"]
    cases.accept(roots, [dictation.id], by="owner")
    add_result(roots, dictation, outcome="failed", latency_ms=None)
    return roots, {"ambient": ambient.id, "other": other.id, "dict": dictation.id}


def test_rows_name_setup_count_score_and_criterion(bench_root):
    roots, _ids = setup_cases(bench_root)
    built = report.report(roots)
    assert built == report.report(roots)

    wer = [
        row
        for row in built.rows
        if row.measure == "wer" and row.group == "ambient mic sv"
    ]
    assert len(wer) == 1
    row = wer[0]
    assert row.setup == "large" and row.fingerprint == "fp1"
    assert row.accepted == 1 and row.draft == 1 and row.failed == 0
    assert row.score == 0.0 and row.target == 15 and row.unit == "%"
    assert row.criterion == "live-transcript AC-3, AC-4"

    glossary = [
        row
        for row in built.rows
        if row.measure == "glossary" and row.group == "ambient"
    ]
    assert glossary and glossary[0].score == 100.0

    failed = [
        row
        for row in built.rows
        if row.measure == "wer" and row.group == "dictation en"
    ]
    assert failed and failed[0].failed == 1 and failed[0].accepted == 0
    assert failed[0].score is None

    latency = [row for row in built.rows if row.measure == "latency"]
    assert latency and latency[0].failed == 1 and latency[0].score is None
    assert latency[0].criterion == "dictation AC-3"


def test_two_fingerprints_never_share_a_row(bench_root):
    roots, ids = setup_cases(bench_root)
    case = next(c for c in cases.load_cases(roots) if c.id == ids["ambient"])
    add_result(
        roots,
        case,
        name="large-v2",
        fingerprint="fp2",
        output="hej på Ångström",
    )
    built = report.report(roots)
    fingerprints = {
        row.fingerprint
        for row in built.rows
        if row.measure == "wer" and row.group == "ambient mic sv"
    }
    assert fingerprints == {"fp1", "fp2"}
    assert (
        len(
            [
                row
                for row in built.rows
                if row.measure == "wer" and row.group == "ambient mic sv"
            ]
        )
        == 2
    )
    filtered = report.report(roots, setup="large-v2")
    assert filtered.rows and all(row.setup == "large-v2" for row in filtered.rows)


def test_live_latency_is_text_ready(bench_root):
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    base = audio.hour_start(clock.utc_now())
    start, end = write_audio(bench_root, "mic", start=base - timedelta(hours=1))
    record = add_utterance(
        bench_root,
        ident=f"dic-{clock.iso(start)}",
        channel="dic",
        start=start,
        end=end,
        directory="utterances/dictation",
    )
    add_text(bench_root, record, language="en")
    add_asr(bench_root, record)
    written = cases.top_up(
        roots,
        setups.CaseTargets.model_validate(BENCH["cases"]),
        seed=3,
    )
    case = cases.load_cases(roots)[0]
    cases.accept(roots, written, by="owner")
    built = report.report(roots)
    latency = [row for row in built.rows if row.measure == "latency"]
    assert latency and latency[0].setup == "live"
    assert latency[0].label == "text-ready, partial"
    live = json.loads((cases.case_dir(roots, case.id) / "live.json").read_text())
    assert latency[0].score == live["ready_ms"]
    assert latency[0].detail["p95"] == live["ready_ms"]


def ambient_clip(root: Path, channel: str, *, hours_ago: int, text: str) -> str:
    base = audio.hour_start(clock.utc_now()) - timedelta(hours=hours_ago)
    start, end = write_audio(root, channel, start=base)
    ident = f"{channel}-{clock.iso(start)}"
    record = add_utterance(root, ident=ident, channel=channel, start=start, end=end)
    add_text(root, record, text=text)
    add_asr(root, record)
    return ident


def test_phantom_and_lost_rows_for_each_ambient_channel(bench_root):
    """PRD live-transcript AC-19: phantom and lost rows for mic and sys."""
    config(bench_root, {"bench": BENCH})
    roots = paths.roots()
    ids = {}
    for channel, hour in (("mic", 1), ("sys", 2)):
        for offset, (text, note) in enumerate(
            (("Ett test.", "silent"), ("", "lost"), ("Riktig text.", "ok"))
        ):
            ids[(channel, note)] = ambient_clip(
                bench_root, channel, hours_ago=hour + offset, text=text
            )
    cases.top_up(
        roots,
        setups.CaseTargets.model_validate(
            {**BENCH["cases"], "ambient_per_language": 3}
        ),
        seed=3,
    )
    stored = {case.id: case for case in cases.load_cases(roots)}
    assert len(stored) == 6
    for channel in ("mic", "sys"):
        references = {
            "silent": "",
            "lost": "Det här är riktig text.\n",
            "ok": "Det här är riktig text.\n",
        }
        for note, value in references.items():
            ident = ids[(channel, note)]
            (cases.case_dir(roots, ident) / "reference.txt").write_text(value)
        cases.accept(roots, [ids[(channel, note)] for note in references], by="owner")
    add_result(roots, stored[ids[("mic", "silent")]], output="Tack för att du tittade.")
    add_result(roots, stored[ids[("mic", "lost")]], output="")
    add_result(roots, stored[ids[("mic", "ok")]], output="Det här är riktig text.")
    add_result(roots, stored[ids[("sys", "silent")]], output="and so on.")
    add_result(roots, stored[ids[("sys", "lost")]], output="")
    add_result(roots, stored[ids[("sys", "ok")]], output="Det här är riktig text.")

    built = report.report(roots)
    phantom = [row for row in built.rows if row.measure == "phantom"]
    assert phantom and all(row.target == 3 and row.unit == "%" for row in phantom)
    assert all(row.criterion == "live-transcript AC-19" for row in phantom)
    lost = [row for row in built.rows if row.measure == "lost"]
    assert lost and all(row.target == 1 for row in lost)
    for channel in ("mic", "sys"):
        group = f"ambient {channel}"
        assert next(row.score for row in phantom if row.group == group) == 100.0
        assert next(row.score for row in lost if row.group == group) == 50.0


def test_drafts_score_in_their_own_rows(bench_root):
    """ADR-0019: `bench report --drafts` scores drafts in rows marked draft."""
    roots, ids = setup_cases(bench_root)
    draft = next(c for c in cases.load_cases(roots) if c.id == ids["other"])
    (cases.case_dir(roots, draft.id) / "reference.txt").write_text("")
    add_result(roots, draft, name="draft", fingerprint="fp3", output="and so on.")

    accepted_only = report.report(roots)
    assert all(row.state == "accepted" for row in accepted_only.rows)
    assert all(
        row.accepted == 0 for row in accepted_only.rows if row.fingerprint == "fp3"
    )

    with_drafts = report.report(roots, drafts=True)
    rows = [
        row
        for row in with_drafts.rows
        if row.fingerprint == "fp3"
        and row.measure == "phantom"
        and row.state == "draft"
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row.state == "draft" and row.draft == 1 and row.accepted == 0
    assert row.score == 100.0 and row.group == f"ambient {draft.channel}"
    assert report.render([row]).endswith(" draft")
    kept = [
        row
        for row in with_drafts.rows
        if row.fingerprint == "fp1"
        and row.measure == "phantom"
        and row.state == "accepted"
    ]
    assert len(kept) == 1 and kept[0].accepted == 1


def test_report_json_holds_every_text_field(bench_root):
    setup_cases(bench_root)
    runner = CliRunner()
    result = runner.invoke(app, ["report", "--json"])
    assert result.exit_code == 0, result.output
    document = json.loads(result.output)
    assert document["rows"]
    for row in document["rows"]:
        for key in (
            "measure",
            "group",
            "setup",
            "fingerprint",
            "criterion",
            "label",
            "unit",
        ):
            assert key in row
    text = runner.invoke(app, ["report"])
    assert text.exit_code == 0
    assert "live-transcript AC-3, AC-4" in text.output


def test_report_cases_limits_the_rows(bench_root):
    """`bench report --cases` scores only the named cases."""
    _roots, ids = setup_cases(bench_root)
    runner = CliRunner()

    result = runner.invoke(app, ["report", "--cases", ids["ambient"], "--json"])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)["rows"]
    wer = [
        row
        for row in rows
        if row["measure"] == "wer" and row["group"] == "ambient mic sv"
    ]
    assert len(wer) == 1 and wer[0]["accepted"] == 1 and wer[0]["draft"] == 0
    assert all(row["group"] != "dictation en" for row in rows)


# --- diarization rows: the mask and the setup's own known names ---


def add_interaction_result(
    root: Path,
    *,
    truth: dict[str, str],
    lines: list[ResultLine],
    case_id: str = "int-a",
    mask: str = "all",
    known: list[str] | None = None,
    meeting: bool = False,
    outcome: Outcome = "ok",
) -> paths.Roots:
    """One accepted interaction case with a diarization result."""
    roots = paths.roots()
    start = clock.utc_now() - timedelta(hours=2)
    case = BenchCase(
        id=case_id,
        kind="interaction",
        host="test-host",
        start=clock.iso(start),
        end=clock.iso(start + timedelta(seconds=20)),
        source_id=case_id.removeprefix("int-"),
        created=clock.iso(),
    )
    directory = cases.case_dir(roots, case.id)
    documents.write_json(directory / "case.json", case.model_dump(mode="json"))
    (directory / "reference.md").write_text("# Decisions\n")
    (directory / "reference_speakers.yaml").write_text(
        "".join(f"{line_id}: {name}\n" for line_id, name in truth.items())
    )
    if meeting:
        (directory / "signals.json").write_text(
            json.dumps(
                {
                    "signals": [
                        {"kind": "meeting-start", "platform": "meet", "code": "abc"}
                    ]
                }
            )
        )
    cases.accept(roots, [case.id], by="owner")
    manifest = SetupManifest(
        name="s2",
        kind="diarization",
        model=ModelRef(name="campplus"),
        fingerprint="fp-s2",
        settings={"mask": mask},
    )
    result = BenchResult(
        setup=manifest,
        outcome=outcome,
        error=None if outcome == "ok" else "boom",
        ts=clock.iso(),
        seconds=20.0,
        known=known,
        lines=lines,
    )
    documents.write_json(
        directory / "results" / f"{manifest.fingerprint}.json",
        result.model_dump(mode="json", exclude_none=True),
    )
    return roots


def add_people_file(root: Path, text: str) -> str:
    path = root / "people.yaml"
    path.write_text(text)
    return str(path)


def test_voiceprint_far_scores_the_people_file_names(bench_root):
    """`voiceprint_far` counts a setup's own enrolled names as known."""
    config(bench_root, {"bench": {"setups": []}})
    add_interaction_result(
        bench_root,
        truth={"line-1": "Bob"},
        lines=[
            ResultLine(
                id="line-1", seconds=10.0, name="Alice", cluster="c0", masked=True
            )
        ],
        known=["Alice"],
    )

    rows = {(row.measure, row.lines): row for row in report.rows(paths.roots())}

    assert rows[("voiceprint_far", "masked")].score == 100.0
    assert rows[("cluster_accuracy", "masked")].score == 100.0
    # Bob is unknown and unnamed, so only a known voice would count here.
    assert rows[("speaker_accuracy", "masked")].score is None


def test_a_fold_scores_both_rows_and_a_failure_counts_on_both(bench_root):
    config(bench_root, {"bench": {"setups": []}})
    add_interaction_result(
        bench_root,
        truth={"line-1": "Alice"},
        lines=[
            ResultLine(
                id="line-1", seconds=10.0, name="Alice", cluster="c0", masked=True
            )
        ],
        mask="fold-1",
    )

    rows = {(row.measure, row.lines): row for row in report.rows(paths.roots())}

    assert set(rows) >= {
        ("speaker_accuracy", "unmasked"),
        ("speaker_accuracy", "masked"),
        ("cluster_accuracy", "masked"),
    }
    assert rows[("speaker_accuracy", "unmasked")].accepted == 1
    assert rows[("speaker_accuracy", "masked")].accepted == 1

    add_interaction_result(
        bench_root,
        case_id="int-b",
        outcome="failed",
        truth={"line-2": "Alice"},
        lines=[],
        mask="fold-1",
    )

    rows = {(row.measure, row.lines): row for row in report.rows(paths.roots())}
    # A case with no written line still fails on both rows of the fold.
    assert rows[("speaker_accuracy", "masked")].failed == 1
    assert rows[("speaker_accuracy", "unmasked")].failed == 1


def test_mask_all_gives_no_unmasked_row(bench_root):
    """A masked run writes owner and mic lines too, and they are no row."""
    config(bench_root, {"bench": {"setups": []}})
    add_interaction_result(
        bench_root,
        truth={"line-1": "Alice"},
        lines=[
            ResultLine(
                id="line-1", seconds=10.0, name="Alice", cluster="c0", masked=True
            ),
            ResultLine(id="line-2", seconds=5.0, name="Owner", cluster=None),
        ],
        mask="all",
    )

    states = {
        row.lines
        for row in report.rows(paths.roots())
        if row.measure in {"speaker_accuracy", "cluster_accuracy", "voiceprint_far"}
    }

    assert states == {"masked"}


def test_a_masked_line_does_not_count_as_a_meeting_line(bench_root):
    """Under a mask the browser names nothing, so an unknown voice stays unscored."""
    config(bench_root, {"bench": {"setups": []}})
    add_interaction_result(
        bench_root,
        truth={"line-1": "Bob"},
        lines=[
            ResultLine(id="line-1", seconds=10.0, name="Bob", cluster="c0", masked=True)
        ],
        known=["Alice"],
        meeting=True,
    )

    rows = {(row.measure, row.lines): row for row in report.rows(paths.roots())}

    assert rows[("speaker_accuracy", "masked")].score is None
