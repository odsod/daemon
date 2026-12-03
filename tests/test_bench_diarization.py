"""The bench diarization sandbox: the records a vault reference needs.

A root test, so it may reach into both components: bench builds the sandbox
and diarization resolves a `people.yaml` reference inside it.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import numpy as np

from odsod_daemon.components.bench import sandbox, setups
from odsod_daemon.components.bench.contract import BenchCase
from odsod_daemon.components.diarization import models, people, voices
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.contract import Person, VoiceRef
from odsod_daemon.lib import clock, paths, streams

HOST = "test-host"
SETUP = {
    "name": "diarization",
    "kind": "diarization",
    "cases": ["interaction"],
    "diarization": {"settings": {}, "interactions": {}},
}


def add_diarization_record(state: Path, ident: str) -> None:
    streams.append(
        streams.day_path(state / "diarization", clock.utc_now().date()),
        {
            "ts": clock.iso(),
            "kind": "diarization",
            "input": ident,
            "outcome": "ok",
            "channel": "sys",
            "start": clock.iso(),
            "end": clock.iso(),
            "segments": [],
            "clusters": {
                "c0": {
                    "label": "Alice",
                    "name": "Alice",
                    "duration_s": 10.0,
                    "embedding_b64": voices.encode(np.array([1.0, 0.0])),
                }
            },
            "setup": "s",
            "embedding_setup": models.embedding_id(DiarizationConfig()),
        },
    )


def test_a_reference_from_another_interaction_names_a_voice(temp_root, monkeypatch):
    """The copied records resolve a print; the case's own reference does not."""
    for name in ("state", "run", "config"):
        (temp_root / name).mkdir(parents=True, exist_ok=True)
    (temp_root / "config/config.json").write_text(
        json.dumps(
            {
                "common": {
                    "host": HOST,
                    "inference": {
                        "whisper_url": "http://localhost:8178/v1/audio/transcriptions",
                        "llama_url": "http://localhost:8179/v1/chat/completions",
                    },
                },
                "interactions": {"owner_name": "Owner"},
                "diarization": {"enabled": True},
                "bench": {"setups": []},
            }
        )
    )
    roots = paths.roots()
    now = clock.utc_now()
    case = BenchCase(
        id="int-abc",
        kind="interaction",
        host=HOST,
        start=clock.iso(now - timedelta(hours=2)),
        end=clock.iso(now - timedelta(hours=2) + timedelta(seconds=20)),
        source_id="abc",
        created=clock.iso(),
    )
    add_diarization_record(roots.state, "another-interaction")
    add_diarization_record(roots.state, "abc")
    satellite = roots.state / "hosts/laptop"
    satellite.mkdir(parents=True)
    add_diarization_record(satellite, "laptop-interaction")
    (roots.config / "people.yaml").write_text(
        "- name: Alice\n  voices:\n"
        f"    - host: {HOST}\n      interaction: another-interaction\n"
        "      cluster: c0\n"
        "- name: Bob\n  voices:\n"
        "    - host: laptop\n      interaction: laptop-interaction\n"
        "      cluster: c0\n"
        "- name: Carol\n  voices:\n"
        f"    - host: {HOST}\n      interaction: abc\n      cluster: c0\n"
    )

    base = temp_root / "sandbox"
    for name in ("state", "run", "config"):
        (base / name).mkdir(parents=True)
    sandbox._write_diarization_config(
        base, roots, setups.Setup.model_validate(SETUP), case
    )

    own = streams.read_day(next((base / "state/diarization").glob("*.jsonl")))
    assert [record["input"] for record in own] == ["another-interaction"]
    other = streams.read_day(
        next((base / "state/hosts/laptop/diarization").glob("*.jsonl"))
    )
    assert [record["input"] for record in other] == ["laptop-interaction"]

    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(base))
    prints, references = voices.voiceprints(
        DiarizationConfig(),
        people.current(),
        host=HOST,
        interaction=case.source_id,
    )
    assert prints["Alice"].source == "vault"
    assert "Bob" in prints
    assert "Carol" not in prints
    # The case's own reference names nothing: it was left out.
    assert references == {}


def test_the_filtered_people_file_keeps_the_other_references(temp_root):
    case = BenchCase(
        id="int-abc",
        kind="interaction",
        host=HOST,
        start=clock.iso(clock.utc_now() - timedelta(hours=2)),
        end=clock.iso(clock.utc_now() - timedelta(hours=2) + timedelta(seconds=20)),
        source_id="abc",
        created=clock.iso(),
    )
    entries = [
        Person(
            name="Alice",
            voices=[
                VoiceRef(host=HOST, interaction="abc", cluster="c0"),
                VoiceRef(host=HOST, interaction="other", cluster="c1"),
            ],
        )
    ]
    kept = sandbox.people_without_case(entries, case)
    assert [voice.interaction for voice in kept[0].voices] == ["other"]


def test_a_fresh_setup_reads_the_records_of_its_records_from(temp_root, monkeypatch):
    """Stage 2 references what Stage 1 clustered, on its first run."""
    for name in ("state", "run", "config"):
        (temp_root / name).mkdir(parents=True, exist_ok=True)
    roots = paths.roots()
    now = clock.utc_now()
    case = BenchCase(
        id="int-abc",
        kind="interaction",
        host=HOST,
        start=clock.iso(now - timedelta(hours=2)),
        end=clock.iso(now - timedelta(hours=2) + timedelta(seconds=20)),
        source_id="abc",
        created=clock.iso(),
    )
    source = setups.Setup.model_validate({**SETUP, "name": "s1"})
    (roots.config_file).write_text(
        json.dumps(
            {
                "common": {
                    "host": HOST,
                    "inference": {
                        "whisper_url": "http://localhost:8178/v1/audio/transcriptions",
                        "llama_url": "http://localhost:8179/v1/chat/completions",
                    },
                },
                "interactions": {"owner_name": "Owner"},
                "diarization": {"enabled": True},
                "bench": {"setups": [source.model_dump(mode="json")]},
            }
        )
    )
    other = case.model_copy(update={"id": "int-other", "source_id": "other"})
    sandbox.save_case_record(
        roots,
        setups.manifest(source, roots).fingerprint,
        other,
        {
            "outcome": "ok",
            "channel": "sys",
            "start": clock.iso(now),
            "end": clock.iso(now),
            "clusters": {
                "c0": {
                    "label": "Alice",
                    "duration_s": 10.0,
                    "embedding_b64": voices.encode(np.array([1.0, 0.0])),
                }
            },
            "embedding_setup": models.embedding_id(DiarizationConfig()),
        },
    )
    people_file = temp_root / "people.yaml"
    people_file.write_text(
        "- name: Alice\n  voices:\n"
        f"    - host: {HOST}\n      interaction: other\n      cluster: c0\n"
    )
    setup = setups.Setup.model_validate(
        {
            **SETUP,
            "diarization": {
                "settings": {},
                "interactions": {},
                "people_file": str(people_file),
                # The first run of a Stage 2 setup has no records of its own.
                "records_from": "s1",
            },
        }
    )

    base = temp_root / "sandbox"
    for name in ("state", "run", "config"):
        (base / name).mkdir(parents=True)
    sandbox._write_diarization_config(base, roots, setup, case)

    copied = streams.read_day(next((base / "state/diarization").glob("*.jsonl")))
    assert [record["input"] for record in copied] == ["other"]
    monkeypatch.setenv("ODSOD_DAEMON_ROOT", str(base))
    prints, references = voices.voiceprints(
        DiarizationConfig(),
        people.current(),
        host=HOST,
        interaction=case.source_id,
    )
    assert prints["Alice"].source == "vault"
    assert references == {}
