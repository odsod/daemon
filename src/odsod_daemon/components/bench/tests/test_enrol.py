"""Voice suggestions: clear browser-named clusters, checked against prints."""

from __future__ import annotations

import base64
import json
from datetime import timedelta
from pathlib import Path

import numpy as np
import yaml
from typer.testing import CliRunner

from odsod_daemon.components.bench import enrol
from odsod_daemon.components.bench.cli import app
from odsod_daemon.components.bench.tests.test_diarization import (
    add_interaction_case,
)
from odsod_daemon.lib import clock, paths, streams

ALICE = [1.0, 0.0, 0.0]
BOB = [0.0, 1.0, 0.0]


def add_record(root: Path, interaction: str, clusters: dict[str, list[float]]):
    vectors = {
        name: {
            "label": name,
            "duration_s": 10.0,
            "embedding_b64": base64.b64encode(
                np.asarray(vector, dtype=np.float32).tobytes()
            ).decode(),
        }
        for name, vector in clusters.items()
    }
    now = clock.utc_now()
    streams.append(
        streams.day_path(root / "state/diarization", now.date()),
        {
            "ts": clock.iso(now),
            "kind": "diarization",
            "input": interaction,
            "outcome": "ok",
            "channel": "sys",
            "start": clock.iso(now),
            "end": clock.iso(now),
            "clusters": vectors,
            "embedding_setup": "camplusplus",
        },
    )


def meeting(root: Path) -> None:
    """The browser names Alice on line 1 only; line 2 has no name."""
    add_interaction_case(root, meeting=True)
    path = next((root / "state/interactions").glob("*.jsonl"))
    record = json.loads(path.read_text())
    start = clock.parse_iso(record["start"])
    signals = root / "state/events/signals"
    stop = start + timedelta(seconds=10)
    streams.append(
        streams.day_path(signals, start.date()),
        {
            "ts": clock.iso(stop),
            "at": clock.iso(stop),
            "kind": "speaking",
            "platform": "meet",
            "code": "abc",
            "names": [],
        },
    )
    begun = {"platform": "meet", "code": "abc", "kind": "meeting-start"}
    begun["at"] = begun["ts"] = clock.iso(start - timedelta(seconds=30))
    streams.append(path, {**record, "meeting": begun})


def people(root: Path, entries: list[dict]) -> None:
    (root / "config/people.yaml").write_text(yaml.safe_dump(entries))


def ref(interaction: str, cluster: str = "c0") -> dict:
    return {"host": "test-host", "interaction": interaction, "cluster": cluster}


def test_a_clear_agreeing_cluster_is_added_and_an_odd_listed_one_dropped(
    bench_root,
):
    meeting(bench_root)
    add_record(bench_root, "abc", {"c0": ALICE, "c1": BOB})
    add_record(bench_root, "old1", {"c0": ALICE})
    add_record(bench_root, "old2", {"c0": ALICE})
    add_record(bench_root, "old3", {"c0": BOB})
    add_record(bench_root, "odd", {"c0": BOB})
    people(
        bench_root,
        [
            {"name": "Alice", "voices": [ref("old1"), ref("old2"), ref("odd")]},
            {"name": "Bob", "voices": [ref("old3")]},
        ],
    )

    found = {
        (voice.interaction, voice.cluster): voice
        for voice in enrol.suggest(paths.roots()).voices
    }

    assert {key: voice.verdict for key, voice in found.items()} == {
        ("abc", "c0"): "add",
        ("old1", "c0"): "keep",
        ("old2", "c0"): "keep",
        ("odd", "c0"): "drop",
        ("old3", "c0"): "keep",
    }
    added = found[("abc", "c0")]
    assert (added.reference_s, added.share) == (10.0, 1.0)
    assert added.next_name == "Bob"


def test_an_unlisted_name_suggests_nothing(bench_root):
    """Bob is not in people.yaml, so his browser name suggests nothing."""
    meeting(bench_root)
    add_record(bench_root, "abc", {"c0": ALICE})
    people(bench_root, [{"name": "Bob", "aliases": ["Robert"], "voices": []}])

    assert enrol.suggest(paths.roots()).voices == []


def test_a_lone_cluster_waits_for_a_second_voice(bench_root):
    """With nothing to check it against, a clear cluster is not added yet."""
    meeting(bench_root)
    add_record(bench_root, "abc", {"c0": ALICE})
    people(bench_root, [{"name": "Alice Example", "aliases": ["Alice"]}])

    (voice,) = enrol.suggest(paths.roots()).voices

    assert (voice.name, voice.verdict, voice.own) == ("Alice Example", "wait", None)


def test_the_voices_command_prints_the_yaml_to_add(bench_root):
    meeting(bench_root)
    add_record(bench_root, "abc", {"c0": ALICE})
    add_record(bench_root, "old1", {"c0": ALICE})
    people(bench_root, [{"name": "Alice", "voices": [ref("old1")]}])

    result = CliRunner().invoke(app, ["voices"])

    assert result.exit_code == 0, result.output
    assert "Alice: keep 1" in result.output
    assert "add     test-host abc c0: 10 s at 100%, own 1.00" in result.output
    added = yaml.safe_load(result.output.split("people.yaml:\n", 1)[1])
    assert added == {"Alice": [ref("abc")]}
