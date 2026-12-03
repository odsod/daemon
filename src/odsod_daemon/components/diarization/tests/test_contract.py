"""The records of ``diarization/`` and ``voices/`` and the people entries."""

from typing import Any

import pytest
from pydantic import ValidationError

from odsod_daemon.components.diarization.contract import (
    ClusterInfo,
    DiarizationRecord,
    Person,
    Segment,
    VoiceRef,
    VoiceSample,
)

STAMP = "2026-12-03T09:00:00.000Z"
BASE: dict[str, Any] = {
    "ts": STAMP,
    "input": "20261203T090000.000Z",
    "outcome": "ok",
    "channel": "mic",
    "start": STAMP,
    "end": "2026-12-03T09:30:00.000Z",
}


def record(**overrides: Any) -> DiarizationRecord:
    return DiarizationRecord.model_validate(BASE | overrides)


def test_record_has_its_defaults_and_keeps_extra_keys():
    value = record(vendor="sherpa-onnx")
    assert value.kind == "diarization"
    assert value.segments == [] and value.clusters == {}
    assert value.setup is None and value.ms is None and value.error is None
    assert value.model_extra == {"vendor": "sherpa-onnx"}


def test_record_carries_segments_and_clusters():
    value = record(
        segments=[Segment(start_s=0, end_s=12.5, cluster="c0")],
        clusters={
            "c0": ClusterInfo(
                label="Alice",
                name="Alice",
                score=0.62,
                source="owner",
                duration_s=12.5,
                embedding_b64="AAAA",
            )
        },
        ms=4200,
    )
    assert value.segments[0].cluster == "c0"
    assert value.clusters["c0"].name == "Alice"
    assert value.clusters["c0"].source == "owner"


def test_cluster_defaults_to_an_unnamed_label():
    cluster = ClusterInfo(label="Speaker 1", duration_s=3)
    assert cluster.name is None
    assert cluster.score is None and cluster.embedding_b64 is None


@pytest.mark.parametrize("source", ["vault", "owner", "signal"])
def test_a_cluster_name_records_its_source(source):
    cluster = ClusterInfo(label="Alice", name="Alice", source=source, duration_s=3)
    assert cluster.source == source
    with pytest.raises(ValidationError):
        ClusterInfo.model_validate(
            {"label": "Alice", "source": "auto", "duration_s": 3}
        )


@pytest.mark.parametrize("outcome", ["ok", "empty", "expired", "failed"])
def test_every_outcome_of_the_seam_loads(outcome):
    assert record(outcome=outcome).outcome == outcome


@pytest.mark.parametrize(
    "overrides",
    [
        {"outcome": "done"},
        {"channel": "dic"},
        {"segments": [{"start_s": 0, "end_s": 1}]},
    ],
)
def test_bad_values_are_rejected(overrides):
    with pytest.raises(ValidationError):
        record(**overrides)


def test_a_segment_keeps_what_an_engine_adds():
    segment = Segment.model_validate(
        {"start_s": 0, "end_s": 1, "cluster": "c0", "engine_id": 3}
    )
    assert segment.model_extra == {"engine_id": 3}


def test_voice_sample_needs_its_setup_and_embedding():
    sample = VoiceSample(
        ts=STAMP,
        name="Owner",
        source="owner",
        host="laptop",
        start=STAMP,
        end="2026-12-03T09:00:10.000Z",
        duration_s=10,
        setup="campplus",
        embedding_b64="AAAA",
        input="dic-1",
    )
    assert sample.kind == "sample" and sample.source == "owner"
    # The clip it came from is how harvest skips an input it already has.
    assert sample.input == "dic-1"
    with pytest.raises(ValidationError):
        VoiceSample.model_validate(
            {
                "ts": STAMP,
                "name": "Owner",
                "source": "owner",
                "host": "laptop",
                "start": STAMP,
                "end": STAMP,
                "duration_s": 10,
                "setup": "campplus",
            }
        )


def test_person_defaults_and_voice_references():
    person = Person.model_validate({"name": "Alice Example", "notes": "from the vault"})
    assert person.entity is None
    assert person.aliases == [] and person.voices == []
    assert person.model_extra == {"notes": "from the vault"}
    person = Person(
        name="Alice Example",
        voices=[VoiceRef(host="laptop", interaction="i1", cluster="c1")],
    )
    assert person.voices[0].cluster == "c1"
    with pytest.raises(ValidationError):
        Person.model_validate({"aliases": ["no name"]})
