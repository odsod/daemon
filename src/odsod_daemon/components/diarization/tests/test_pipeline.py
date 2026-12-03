"""The I/O shell: outcomes, record shape, references, harvest and caps."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest

from odsod_daemon.components.diarization import models, pipeline
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.contract import DiarizationRecord
from odsod_daemon.components.diarization.tests.helpers import (
    HOST,
    START,
    FakeDiarizer,
    dictation,
    line,
    speaking,
    stamp,
    tone,
    write_audio,
    write_record,
)
from odsod_daemon.lib import clock, streams

INTERACTION = "20261203T090000.000Z"
SETUP = models.setup_id(DiarizationConfig())


def run(root: Path, diarizer, settings=None, seconds: float = 30.0, channel="mic"):
    settings = settings or DiarizationConfig()
    return pipeline.run(
        settings,
        host=HOST,
        interaction=INTERACTION,
        channel=channel,
        start=START,
        end=START + timedelta(seconds=seconds),
        diarizer=diarizer,
    )


def records(root: Path) -> list[DiarizationRecord]:
    found = pipeline.read_records(root / "state/diarization")
    return [DiarizationRecord.model_validate(record) for record in found]


def test_expired_without_any_audio(root):
    record = run(root, FakeDiarizer(), seconds=10)
    assert record.outcome == "expired"
    assert record.segments == [] and record.clusters == {}
    assert record.input == INTERACTION and record.channel == "mic"
    assert record.setup == SETUP and isinstance(record.ms, int)
    assert [r.outcome for r in records(root)] == ["expired"]


def test_empty_for_silence(root):
    write_audio(root, "mic", START, np.zeros(10 * 16000, dtype="<i2"))
    record = run(root, FakeDiarizer(), seconds=10)
    assert record.outcome == "empty"
    assert record.segments == [] and record.clusters == {}


def test_ok_record_carries_segments_clusters_and_centroids(root):
    write_audio(root, "mic", START, tone(30))
    fake = FakeDiarizer(
        plans=[[(0.0, 10.0, 0), (10.0, 20.0, 1), (20.0, 30.0, 0)]],
        vectors=[[1.0, 0.0], [0.0, 1.0]],
    )
    record = run(root, fake)

    assert record.outcome == "ok"
    assert fake.chunks == [30 * 16000]
    assert [(s.start_s, s.end_s, s.cluster) for s in record.segments] == [
        (0.0, 10.0, "c0"),
        (10.0, 20.0, "c1"),
        (20.0, 30.0, "c0"),
    ]
    assert list(record.clusters) == ["c0", "c1"]
    first, second = record.clusters["c0"], record.clusters["c1"]
    assert first.label == "Speaker 1" and second.label == "Speaker 2"
    assert first.name is None and first.source is None
    assert first.duration_s == 20.0 and second.duration_s == 10.0
    vector = pipeline.decode(first.embedding_b64 or "")
    assert np.allclose(vector, [1.0, 0.0])

    stored = records(root)
    assert [r.input for r in stored] == [INTERACTION]
    assert stored[0].model_dump() == record.model_dump()


def test_two_chunks_link_one_voice(root):
    write_audio(root, "mic", START, tone(20))
    fake = FakeDiarizer(
        plans=[[(0.0, 10.0, 0)], [(0.0, 10.0, 0)]],
        vectors=[[1.0, 0.0], [0.99, 0.1]],
    )
    record = run(root, fake, DiarizationConfig(max_chunk_s=10), seconds=20)

    assert len(fake.chunks) == 2
    assert list(record.clusters) == ["c0"]
    assert record.clusters["c0"].duration_s == 20.0
    assert [s.cluster for s in record.segments] == ["c0", "c0"]
    assert record.segments[1].start_s == 10.0


def test_a_people_reference_names_a_cluster_from_another_host(root):
    """A laptop centroid names the same voice on this host's recording."""
    other = root / "state/hosts/laptop"
    other.mkdir(parents=True)
    write_record(
        root,
        "hosts/laptop/diarization",
        {
            "ts": stamp(),
            "kind": "diarization",
            "input": "laptop-interaction",
            "outcome": "ok",
            "channel": "sys",
            "start": stamp(),
            "end": stamp(30),
            "segments": [],
            "clusters": {
                "c1": {
                    "label": "Alice Example",
                    "duration_s": 12.0,
                    "embedding_b64": pipeline.encode(np.array([0.0, 1.0])),
                }
            },
            "setup": SETUP,
        },
        START,
    )
    (root / "config/people.yaml").write_text(
        "- name: Alice Example\n"
        "  voices:\n"
        "    - host: laptop\n"
        "      interaction: laptop-interaction\n"
        "      cluster: c1\n"
    )
    write_audio(root, "mic", START, tone(30))
    fake = FakeDiarizer(
        plans=[[(0.0, 15.0, 0), (15.0, 30.0, 1)]],
        vectors=[[1.0, 0.0], [0.05, 1.0]],
    )
    record = run(root, fake)

    assert record.clusters["c0"].label == "Speaker 1"
    named = record.clusters["c1"]
    assert named.label == "Alice Example" and named.name == "Alice Example"
    assert named.source == "vault"
    assert named.score == pytest.approx(0.99875, abs=1e-4)


def test_a_reference_to_this_interaction_overrides_the_score(root):
    write_record(
        root,
        "diarization",
        {
            "ts": stamp(),
            "kind": "diarization",
            "input": INTERACTION,
            "outcome": "ok",
            "channel": "mic",
            "start": stamp(),
            "end": stamp(30),
            "clusters": {
                "c0": {
                    "label": "Bob",
                    "duration_s": 30.0,
                    "embedding_b64": pipeline.encode(np.array([1.0, 0.0])),
                }
            },
            "setup": SETUP,
        },
        START,
    )
    (root / "config/people.yaml").write_text(
        f"- name: Bob\n  voices:\n    - host: {HOST}\n"
        f"      interaction: {INTERACTION}\n      cluster: c0\n"
    )
    write_audio(root, "mic", START, tone(10))
    record = run(root, FakeDiarizer([[(-1.0, 10.0, 0)]], [[0.0, 1.0]]), seconds=10)

    named = record.clusters["c0"]
    assert named.name == "Bob" and named.source == "vault"
    assert named.score is None


def test_a_reference_of_another_model_is_skipped(root):
    (root / "config/people.yaml").write_text(
        "- name: Alice\n  voices:\n"
        "    - host: test-host\n      interaction: old\n      cluster: c0\n"
    )
    write_record(
        root,
        "diarization",
        {
            "ts": stamp(),
            "kind": "diarization",
            "input": "old",
            "outcome": "ok",
            "channel": "mic",
            "start": stamp(),
            "end": stamp(10),
            "clusters": {
                "c0": {
                    "label": "Alice",
                    "duration_s": 10.0,
                    "embedding_b64": pipeline.encode(np.array([1.0, 0.0])),
                }
            },
            "setup": "another-model",
        },
        START,
    )
    write_audio(root, "mic", START, tone(10))
    record = run(root, FakeDiarizer([[(-1.0, 10.0, 0)]], [[1.0, 0.0]]), seconds=10)

    assert record.clusters["c0"].name is None


def test_harvest_writes_owner_samples_and_respects_the_budget(root):
    for index in range(3):
        write_record(root, "text", dictation(index), START)
        write_audio(
            root,
            "mic",
            START + timedelta(seconds=index * 10),
            tone(10),
        )
    fake = FakeDiarizer(vectors=[[1.0, 0.0]] * 3)
    settings = DiarizationConfig(harvest_max_s=25)
    pipeline.harvest_samples(fake, settings, SETUP, owner="Oscar")

    written = pipeline.voice_samples()
    assert [sample.input for sample in written] == ["dic-0", "dic-1"]
    assert {sample.name for sample in written} == {"Oscar"}
    assert {sample.source for sample in written} == {"owner"}
    assert written[0].setup == SETUP
    assert written[0].host == HOST
    assert written[0].duration_s == 10.0
    assert np.allclose(pipeline.decode(written[0].embedding_b64), [1.0, 0.0])

    # A later run takes the rest of the backlog, once each, then nothing.
    pipeline.harvest_samples(FakeDiarizer(), settings, SETUP, owner="Oscar")
    taken = [sample.input for sample in pipeline.voice_samples()]
    assert taken == ["dic-0", "dic-1", "dic-2"]
    pipeline.harvest_samples(FakeDiarizer(), settings, SETUP, owner="Oscar")
    assert [sample.input for sample in pipeline.voice_samples()] == taken


def test_harvest_caps_the_samples_of_one_speaker(root):
    for index in range(3):
        write_record(root, "text", dictation(index), START)
        write_audio(root, "mic", START + timedelta(seconds=index * 10), tone(10))
    settings = DiarizationConfig(max_samples_per_speaker=1)
    pipeline.harvest_samples(FakeDiarizer(), settings, SETUP, owner="Oscar")

    assert [sample.input for sample in pipeline.voice_samples()] == ["dic-0"]


def test_harvest_takes_a_line_where_one_other_person_speaks(root):
    write_record(root, "text", line(0), START)
    write_record(root, "events/signals", speaking(0.0, "Alice"), START)
    write_record(root, "text", line(1, start=START), START)
    write_record(root, "events/signals", speaking(6.0, "Oscar"), START)
    write_audio(root, "sys", START, tone(12))
    fake = FakeDiarizer(vectors=[[0.0, 1.0]])
    pipeline.harvest_samples(fake, DiarizationConfig(), SETUP, owner="Oscar")

    written = pipeline.voice_samples()
    assert [(sample.name, sample.source, sample.input) for sample in written] == [
        ("Alice", "signal", "line-0")
    ]


def test_a_sample_with_no_audio_is_skipped(root):
    write_record(root, "text", dictation(0), START)
    pipeline.harvest_samples(FakeDiarizer(), DiarizationConfig(), SETUP, owner="Oscar")
    assert pipeline.voice_samples() == []


def test_missing_models_write_a_failed_record(root):
    record = pipeline.run(
        DiarizationConfig(),
        host=HOST,
        interaction=INTERACTION,
        channel="mic",
        start=START,
        end=START + timedelta(seconds=10),
    )
    assert record.outcome == "failed"
    assert record.error is not None and "diarize setup" in record.error
    assert [r.outcome for r in records(root)] == ["failed"]


def test_a_bad_channel_is_refused(root):
    with pytest.raises(ValueError, match="bad channel"):
        pipeline.run(
            DiarizationConfig(),
            host=HOST,
            interaction=INTERACTION,
            channel="dic",
            start=START,
            end=START + timedelta(seconds=10),
            diarizer=FakeDiarizer(),
        )


def test_voices_are_stored_in_the_base_root_and_days_are_lines(root):
    for index in range(2):
        write_record(root, "text", dictation(index), START)
        write_audio(root, "mic", START + timedelta(seconds=index * 10), tone(10))
    pipeline.harvest_samples(FakeDiarizer(), DiarizationConfig(), SETUP, owner="Oscar")

    files = sorted((root / "state/voices").glob("*.jsonl"))
    assert [path.name for path in files] == [
        f"{clock.utc_now().date().isoformat()}.jsonl"
    ]
    for path in files:
        for raw in path.read_text().splitlines():
            assert json.loads(raw)["kind"] == "sample"
    assert streams.read_day(files[0])[1]["name"] == "Oscar"
