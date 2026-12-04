"""The I/O shell: outcomes, record shape, references and harvest."""

from __future__ import annotations

import json
import logging
import os
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest

from odsod_daemon.components.diarization import (
    engine,
    models,
    pipeline,
    voices,
)
from odsod_daemon.components.diarization.config import DiarizationConfig
from odsod_daemon.components.diarization.contract import DiarizationRecord
from odsod_daemon.components.diarization.tests.helpers import (
    HOST,
    START,
    FakeDiarizer,
    dictation,
    line,
    meeting_end,
    speaking,
    stamp,
    tone,
    write_audio,
    write_people,
    write_record,
)
from odsod_daemon.lib import clock, paths, streams

INTERACTION = "20261203T090000.000Z"
SETUP = models.setup_id(DiarizationConfig())
EMBEDDING = models.embedding_id(DiarizationConfig())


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
    found = voices.read_records(root / "state/diarization")
    return [DiarizationRecord.model_validate(record) for record in found]


def seed_diarization(root: Path, **overrides) -> None:
    """One record of an earlier run, for the reference and source tests."""
    record = {
        "ts": stamp(),
        "kind": "diarization",
        "input": "earlier-interaction",
        "outcome": "ok",
        "channel": "sys",
        "start": stamp(),
        "end": stamp(30),
        "segments": [],
        "clusters": {
            "c0": {
                "label": "Alice Example",
                "duration_s": 12.0,
                "embedding_b64": voices.encode(np.array([0.0, 1.0])),
            }
        },
        "setup": SETUP,
        "embedding_setup": EMBEDDING,
    }
    record.update(overrides)
    write_record(root, "diarization", record, START)


def test_expired_without_any_audio(root):
    record = run(root, FakeDiarizer(), seconds=10)
    assert record.outcome == "expired"
    assert record.segments == [] and record.clusters == {}
    assert record.input == INTERACTION and record.channel == "mic"
    assert record.setup == SETUP and record.embedding_setup == EMBEDDING
    assert isinstance(record.ms, int)
    assert [r.outcome for r in records(root)] == ["expired"]


def test_empty_for_silence(root):
    write_audio(root, "mic", START, np.zeros(10 * 16000, dtype="<i2"))
    record = run(root, FakeDiarizer(), seconds=10)
    assert record.outcome == "empty"
    assert record.segments == [] and record.clusters == {}


def test_a_range_across_an_hour_start_reads_the_later_hour(root):
    """09:50 to 10:10 is one hour of reach but two hour files."""
    start = START.replace(hour=10, minute=0)
    write_audio(root, "mic", start, np.zeros(600 * 16000, dtype="<i2"))
    record = pipeline.run(
        DiarizationConfig(),
        host=HOST,
        interaction=INTERACTION,
        channel="mic",
        start=start - timedelta(minutes=10),
        end=start + timedelta(minutes=10),
        diarizer=FakeDiarizer(),
    )
    assert record.outcome == "empty"


def test_ok_record_carries_segments_clusters_and_centroids(root):
    write_audio(root, "mic", START, tone(30))
    fake = FakeDiarizer(
        plans=[[(0.0, 10.0, 0), (10.0, 20.0, 1), (20.0, 30.0, 0)]],
        vectors=[[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]],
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
    assert np.allclose(voices.decode(first.embedding_b64 or ""), [1.0, 0.0])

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


def test_a_cluster_embeds_each_turn_on_its_own(root):
    write_audio(root, "mic", START, tone(12))
    fake = FakeDiarizer(
        plans=[[(0.0, 6.0, 0), (6.0, 12.0, 0)]],
        vectors=[[1.0, 0.0], [0.0, 1.0]],
    )
    record = run(root, fake, seconds=12)

    # Two turns, two embeds, and the print is their mean.
    assert fake.embedded == [6 * 16000, 6 * 16000]
    assert np.allclose(
        voices.decode(record.clusters["c0"].embedding_b64 or ""),
        [2**-0.5, 2**-0.5],
        atol=1e-6,
    )


def test_a_short_turn_is_dropped_but_a_short_cluster_still_has_a_print(root):
    write_audio(root, "mic", START, tone(10))
    fake = FakeDiarizer(
        plans=[[(0.0, 1.0, 0), (1.0, 2.0, 0), (5.0, 5.0, 1)]],
        vectors=[[1.0, 0.0], [0.0, 1.0]],
    )
    record = run(root, fake, seconds=10)

    # The empty turn of cluster 1 is not a segment, and the two 1 s turns of
    # cluster 0 are below min_sample_s, so they stand in for the print.
    assert [(s.start_s, s.end_s, s.cluster) for s in record.segments] == [
        (0.0, 1.0, "c0"),
        (1.0, 2.0, "c0"),
    ]
    assert fake.embedded == [16000, 16000]


def test_turns_out_of_order_still_number_by_first_speech(root):
    write_audio(root, "mic", START, tone(20))
    fake = FakeDiarizer(
        plans=[[(10.0, 20.0, 1), (0.0, 10.0, 0)]],
        vectors=[[1.0, 0.0], [0.0, 1.0]],
    )
    record = run(root, fake, seconds=20)

    assert [(s.start_s, s.end_s, s.cluster) for s in record.segments] == [
        (0.0, 10.0, "c0"),
        (10.0, 20.0, "c1"),
    ]


def test_a_people_reference_names_a_cluster_from_another_host(root):
    """A laptop centroid names the same voice on this host's recording."""
    (root / "state/hosts/laptop").mkdir(parents=True)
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
            "clusters": {
                "c1": {
                    "label": "Alice Example",
                    "duration_s": 12.0,
                    "embedding_b64": voices.encode(np.array([0.0, 1.0])),
                }
            },
            "setup": SETUP,
            "embedding_setup": EMBEDDING,
        },
        START,
    )
    write_people(
        root,
        "Alice Example",
        interaction="laptop-interaction",
        cluster="c1",
        host="laptop",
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
    seed_diarization(root, input=INTERACTION, channel="mic")
    write_people(root, "Bob", interaction=INTERACTION)
    write_audio(root, "mic", START, tone(10))
    record = run(root, FakeDiarizer([[(-1.0, 10.0, 0)]], [[0.0, 1.0]]), seconds=10)

    named = record.clusters["c0"]
    assert named.name == "Bob" and named.source == "vault"
    assert named.score is None


def test_a_stale_reference_record_gives_way_to_a_fresh_one(root):
    """A re-run leaves an older record behind; the newest model's wins."""
    write_record(
        root,
        "diarization",
        {
            "ts": stamp(),
            "kind": "diarization",
            "input": "earlier-interaction",
            "outcome": "ok",
            "channel": "sys",
            "start": stamp(),
            "end": stamp(30),
            "clusters": {
                "c0": {
                    "label": "Alice",
                    "duration_s": 10.0,
                    "embedding_b64": voices.encode(np.array([1.0, 0.0])),
                }
            },
            "setup": "another-setup",
            "embedding_setup": "another-model",
        },
        START,
    )
    seed_diarization(root)
    write_people(root, "Alice Example")
    write_audio(root, "mic", START, tone(10))
    record = run(root, FakeDiarizer([[(-1.0, 10.0, 0)]], [[0.0, 1.0]]), seconds=10)

    named = record.clusters["c0"]
    assert named.name == "Alice Example"
    assert named.score == pytest.approx(1.0, abs=1e-3)


def test_a_reference_to_a_missing_cluster_says_so(root, caplog):
    """The current model's record simply has no centroid for that cluster."""
    seed_diarization(root, clusters={})
    write_people(root, "Alice Example")
    write_audio(root, "mic", START, tone(10))
    with caplog.at_level(logging.WARNING):
        record = run(root, FakeDiarizer([[(-1.0, 10.0, 0)]], [[0.0, 1.0]]), seconds=10)

    assert record.clusters["c0"].name is None
    assert "no centroid for cluster c0" in caplog.text
    assert "embedding model changed" not in caplog.text


def test_a_failed_diarization_record_is_not_a_reference(root):
    seed_diarization(root, outcome="failed")
    write_people(root, "Alice Example")
    write_audio(root, "mic", START, tone(10))
    record = run(root, FakeDiarizer([[(-1.0, 10.0, 0)]], [[0.0, 1.0]]), seconds=10)

    assert record.clusters["c0"].name is None


def test_retuning_the_cluster_threshold_keeps_samples_and_references(root):
    write_record(root, "text", dictation(0), START)
    write_audio(root, "mic", START, tone(10))
    voices.harvest_samples(
        FakeDiarizer(vectors=[[1.0, 0.0]]), DiarizationConfig(), owner="Oscar"
    )
    seed_diarization(root, input="earlier-interaction")
    write_people(root, "Alice Example")

    retuned = DiarizationConfig(cluster_threshold=0.7)
    assert models.embedding_id(retuned) == EMBEDDING
    assert models.setup_id(retuned) != SETUP

    write_audio(root, "mic", START + timedelta(seconds=30), tone(10))
    record = pipeline.run(
        retuned,
        host=HOST,
        interaction="next",
        channel="mic",
        start=START + timedelta(seconds=30),
        end=START + timedelta(seconds=40),
        diarizer=FakeDiarizer([[(0.0, 10.0, 0)]], [[0.02, 1.0]]),
    )
    assert record.clusters["c0"].name == "Alice Example"
    assert record.clusters["c0"].score == pytest.approx(1.0, abs=1e-2)


def test_another_embedding_model_skips_samples_and_references(
    root, monkeypatch: pytest.MonkeyPatch, caplog
):
    monkeypatch.setitem(
        models.EMBEDDING,
        "other",
        models.EMBEDDING["campplus"],
    )
    write_record(root, "text", dictation(0), START)
    write_audio(root, "mic", START, tone(10))
    voices.harvest_samples(
        FakeDiarizer(vectors=[[1.0, 0.0]]), DiarizationConfig(), owner="Oscar"
    )
    seed_diarization(root, input="earlier-interaction")
    write_people(root, "Alice Example")

    other = DiarizationConfig(embedding_model="other")
    assert models.embedding_id(other) != EMBEDDING

    write_audio(root, "mic", START + timedelta(seconds=30), tone(10))
    record = pipeline.run(
        other,
        host=HOST,
        interaction="next",
        channel="mic",
        start=START + timedelta(seconds=30),
        end=START + timedelta(seconds=40),
        diarizer=FakeDiarizer([[(0.0, 10.0, 0)]], [[1.0, 0.0]]),
    )
    assert record.clusters["c0"].name is None
    assert "embedding model changed" in caplog.text


def test_owner_samples_name_a_voice_without_a_people_file(root):
    write_record(root, "text", dictation(0), START)
    write_audio(root, "mic", START, tone(10))
    voices.harvest_samples(
        FakeDiarizer(vectors=[[1.0, 0.0]]), DiarizationConfig(), owner="Oscar"
    )

    write_audio(root, "mic", START + timedelta(seconds=30), tone(10))
    record = pipeline.run(
        DiarizationConfig(),
        host=HOST,
        interaction="next",
        channel="mic",
        start=START + timedelta(seconds=30),
        end=START + timedelta(seconds=40),
        diarizer=FakeDiarizer([[(0.0, 10.0, 0)]], [[1.0, 0.05]]),
    )
    assert record.clusters["c0"].name == "Oscar"
    assert record.clusters["c0"].source == "owner"


def test_models_are_read_from_the_base_root_on_a_satellite(
    root, monkeypatch: pytest.MonkeyPatch
):
    """A satellite host root has no models/ of its own (ADR-0024)."""
    directory = root / "state/models/diarization"
    directory.mkdir(parents=True)
    segmentation = models.SEGMENTATION["pyannote-segmentation-3.0"]
    embedding = models.EMBEDDING["campplus"]
    for path, model in (
        (
            models.segmentation_file(directory, "pyannote-segmentation-3.0"),
            segmentation,
        ),
        (models.embedding_file(directory, "campplus"), embedding),
    ):
        path.touch()
        os.truncate(path, model.size)

    satellite = root / "state/hosts/laptop"
    satellite.mkdir(parents=True)
    write_audio(root, "mic", START, tone(10), state=satellite)

    captured: dict[str, object] = {}

    class StubEngine:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def turns(self, samples: np.ndarray) -> list[engine.Turn]:
            return []

        def embed(self, samples: np.ndarray) -> np.ndarray:
            return np.ones(2, dtype=np.float32)

    monkeypatch.setattr(engine, "SherpaDiarizer", StubEngine)
    record = pipeline.run(
        DiarizationConfig(),
        host="laptop",
        interaction=INTERACTION,
        channel="mic",
        start=START,
        end=START + timedelta(seconds=10),
    )

    assert record.outcome == "ok"
    assert captured["segmentation"] == directory / "model.onnx"
    assert captured["embedding"] == directory / embedding.file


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
    voices.harvest_samples(fake, settings, owner="Oscar")

    written = voices.voice_samples()
    assert [sample.input for sample in written] == ["dic-0", "dic-1"]
    assert {sample.name for sample in written} == {"Oscar"}
    assert {sample.source for sample in written} == {"owner"}
    assert written[0].setup == EMBEDDING
    assert written[0].host == HOST
    assert written[0].duration_s == 10.0
    assert np.allclose(voices.decode(written[0].embedding_b64), [1.0, 0.0])

    # A later run takes the rest of the backlog, once each, then nothing.
    voices.harvest_samples(FakeDiarizer(), settings, owner="Oscar")
    taken = [sample.input for sample in voices.voice_samples()]
    assert taken == ["dic-0", "dic-1", "dic-2"]
    voices.harvest_samples(FakeDiarizer(), settings, owner="Oscar")
    assert [sample.input for sample in voices.voice_samples()] == taken


def test_harvest_caps_the_samples_of_one_speaker(root):
    for index in range(3):
        write_record(root, "text", dictation(index), START)
        write_audio(root, "mic", START + timedelta(seconds=index * 10), tone(10))
    settings = DiarizationConfig(max_samples_per_speaker=1)
    voices.harvest_samples(FakeDiarizer(), settings, owner="Oscar")

    assert [sample.input for sample in voices.voice_samples()] == ["dic-0"]


def test_a_speaker_at_the_cap_does_not_hold_the_budget(root):
    """The cap comes before the budget, so Bob still gets his clip."""
    for index in range(3):
        write_record(root, "text", dictation(index, seconds=20), START)
        write_audio(root, "mic", START + timedelta(seconds=index * 20), tone(20))
    write_record(
        root, "text", line(0, seconds=10, start=START + timedelta(seconds=120)), START
    )
    write_record(root, "events/signals", speaking(120.0, "Bob"), START)
    write_audio(root, "sys", START + timedelta(seconds=120), tone(10))

    settings = DiarizationConfig(max_samples_per_speaker=1, harvest_max_s=30)
    voices.harvest_samples(FakeDiarizer(), settings, owner="Oscar")

    assert [(s.name, s.input) for s in voices.voice_samples()] == [
        ("Oscar", "dic-0"),
        ("Bob", "line-0"),
    ]


def test_a_new_embedding_model_harvests_the_same_clip_again(root):
    write_record(root, "text", dictation(0), START)
    write_audio(root, "mic", START, tone(10))
    streams.append(
        streams.day_path(root / "state/voices", START.date()),
        {
            "ts": stamp(),
            "kind": "sample",
            "name": "Oscar",
            "source": "owner",
            "host": HOST,
            "start": stamp(),
            "end": stamp(10),
            "duration_s": 10.0,
            "setup": "another-model",
            "embedding_b64": voices.encode(np.array([1.0, 0.0])),
            "input": "dic-0",
        },
    )

    voices.harvest_samples(FakeDiarizer(), DiarizationConfig(), owner="Oscar")

    written = voices.voice_samples()
    assert [sample.setup for sample in written] == ["another-model", EMBEDDING]
    assert [sample.input for sample in written] == ["dic-0", "dic-0"]


def test_harvest_takes_a_line_where_one_other_person_speaks(root):
    write_record(root, "text", line(0), START)
    write_record(root, "events/signals", speaking(0.0, "Alice"), START)
    write_record(root, "text", line(1, start=START), START)
    write_record(root, "events/signals", speaking(6.0, "Oscar"), START)
    write_audio(root, "sys", START, tone(12))
    fake = FakeDiarizer(vectors=[[0.0, 1.0]])
    voices.harvest_samples(fake, DiarizationConfig(), owner="Oscar")

    written = voices.voice_samples()
    assert [(sample.name, sample.source, sample.input) for sample in written] == [
        ("Alice", "signal", "line-0")
    ]


def test_harvest_stops_at_a_meeting_end(root):
    """The last speaker of a closed meeting does not own the next line."""
    write_record(root, "text", line(0), START)
    write_record(root, "events/signals", speaking(0.0, "Alice"), START)
    write_record(root, "events/signals", meeting_end(3.0), START)
    write_audio(root, "sys", START, tone(12))
    voices.harvest_samples(FakeDiarizer(), DiarizationConfig(), owner="Oscar")

    assert voices.voice_samples() == []


def test_an_owner_alias_line_is_not_harvested(root):
    write_record(root, "text", line(0), START)
    write_record(root, "events/signals", speaking(0.0, "Oscar Tile"), START)
    write_audio(root, "sys", START, tone(6))
    voices.harvest_samples(
        FakeDiarizer(), DiarizationConfig(), owner="Oscar", aliases=("Oscar Tile",)
    )

    assert voices.voice_samples() == []


def test_a_sample_with_no_audio_is_skipped(root):
    write_record(root, "text", dictation(0), START)
    voices.harvest_samples(FakeDiarizer(), DiarizationConfig(), owner="Oscar")
    assert voices.voice_samples() == []


def test_an_unpinned_embedding_model_writes_a_failed_record(root):
    """A bad model key fails the run, not the process: no record is lost."""
    settings = DiarizationConfig(embedding_model="not-pinned")
    record = pipeline.run(
        settings,
        host=HOST,
        interaction=INTERACTION,
        channel="mic",
        start=START,
        end=START + timedelta(seconds=10),
    )
    assert record.outcome == "failed"
    assert record.error is not None and "not-pinned" in record.error
    # Neither fingerprint can be computed, so the record carries none.
    assert record.setup is None and record.embedding_setup is None
    assert [r.outcome for r in records(root)] == ["failed"]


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
    voices.harvest_samples(FakeDiarizer(), DiarizationConfig(), owner="Oscar")

    files = sorted((root / "state/voices").glob("*.jsonl"))
    assert [path.name for path in files] == [
        f"{clock.utc_now().date().isoformat()}.jsonl"
    ]
    for path in files:
        for raw in path.read_text().splitlines():
            assert json.loads(raw)["kind"] == "sample"
    assert streams.read_day(files[0])[1]["name"] == "Oscar"


def test_forget_removes_the_samples_of_one_name(root):
    for index in range(2):
        write_record(root, "text", dictation(index), START)
        write_audio(root, "mic", START + timedelta(seconds=index * 10), tone(10))
    voices.harvest_samples(FakeDiarizer(), DiarizationConfig(), owner="Oscar")

    assert voices.forget("Oscar") == 2
    assert voices.voice_samples() == []
    assert voices.forget("Oscar") == 0


def test_a_cached_analysis_skips_the_clustering(root, monkeypatch, tmp_path):
    """The owner bench saves one setup's clustering for the next setups."""
    monkeypatch.setenv(paths.DIARIZE_CACHE, str(tmp_path / "cache"))
    write_audio(root, "mic", START, tone(10))
    first = run(root, FakeDiarizer([[(0.0, 10.0, 0)]], [[1.0, 0.0]]), seconds=10)

    assert first.outcome == "ok" and first.ms is not None
    assert len(list((tmp_path / "cache" / SETUP).glob("*.json"))) == 1

    again = FakeDiarizer()
    second = run(root, again, seconds=10)

    assert again.chunks == []
    assert second.ms == first.ms
    assert [(s.start_s, s.end_s, s.cluster) for s in second.segments] == [
        (0.0, 10.0, "c0")
    ]
    print_ = voices.decode(second.clusters["c0"].embedding_b64 or "")
    assert np.allclose(print_, [1.0, 0.0])


def test_a_cached_analysis_is_named_again(root, monkeypatch, tmp_path):
    """Names still come from this run's people, voices and settings."""
    monkeypatch.setenv(paths.DIARIZE_CACHE, str(tmp_path / "cache"))
    write_audio(root, "mic", START, tone(10))
    run(root, FakeDiarizer([[(0.0, 10.0, 0)]], [[1.0, 0.0]]), seconds=10)
    seed_diarization(
        root,
        clusters={
            "c0": {
                "label": "Alice Example",
                "duration_s": 12.0,
                "embedding_b64": voices.encode(np.array([1.0, 0.0])),
            }
        },
    )
    write_people(root, "Alice Example")

    record = run(root, FakeDiarizer(), seconds=10)

    assert record.clusters["c0"].name == "Alice Example"
    assert record.clusters["c0"].source == "vault"


def test_other_audio_misses_the_analysis_cache(root, monkeypatch, tmp_path):
    monkeypatch.setenv(paths.DIARIZE_CACHE, str(tmp_path / "cache"))
    write_audio(root, "mic", START, tone(10))
    run(root, FakeDiarizer([[(0.0, 10.0, 0)]], [[1.0, 0.0]]), seconds=10)
    # Same length, other samples: the key is the audio, not the range.
    write_audio(root, "mic", START + timedelta(seconds=30), tone(10, level=4000))

    record = pipeline.run(
        DiarizationConfig(),
        host=HOST,
        interaction="next",
        channel="mic",
        start=START + timedelta(seconds=30),
        end=START + timedelta(seconds=40),
        diarizer=FakeDiarizer(),
    )

    assert record.outcome == "ok" and record.segments == []
    assert len(list((tmp_path / "cache" / SETUP).glob("*.json"))) == 2


def test_the_merge_pass_glues_an_over_split_voice(root):
    """sherpa splits one voice at 0.8; the merge pass puts it back (ADR-0028)."""
    write_audio(root, "mic", START, tone(20))
    fake = FakeDiarizer(
        plans=[[(0.0, 10.0, 0), (10.0, 20.0, 1)]],
        vectors=[[1.0, 0.0], [0.99, 0.1]],
    )

    record = run(root, fake, seconds=20)

    assert list(record.clusters) == ["c0"]
    assert record.clusters["c0"].duration_s == 20.0
    assert [s.cluster for s in record.segments] == ["c0", "c0"]


def test_no_merge_threshold_keeps_the_clusters_apart(root):
    write_audio(root, "mic", START, tone(20))
    fake = FakeDiarizer(
        plans=[[(0.0, 10.0, 0), (10.0, 20.0, 1)]],
        vectors=[[1.0, 0.0], [0.99, 0.1]],
    )

    record = run(
        root,
        fake,
        settings=DiarizationConfig(cluster_merge_threshold=None),
        seconds=20,
    )

    assert list(record.clusters) == ["c0", "c1"]
    assert [s.cluster for s in record.segments] == ["c0", "c1"]
