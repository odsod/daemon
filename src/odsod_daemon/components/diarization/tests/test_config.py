"""Defaults of the diarization section (ADR-0028, model spike)."""

import pytest
from pydantic import ValidationError

from odsod_daemon.components.diarization.config import DiarizationConfig


@pytest.mark.parametrize(
    "field,expected",
    [
        ("enabled", False),
        ("threads", 4),
        ("segmentation_model", "pyannote-segmentation-3.0"),
        ("embedding_model", "campplus"),
        ("min_duration_on_s", 0.3),
        ("min_duration_off_s", 0.5),
        ("cluster_threshold", 0.8),
        ("cluster_merge_threshold", 0.6),
        ("max_chunk_s", 1800),
        ("chunk_link_threshold", 0.7),
        ("voiceprint_threshold", 0.8),
        ("voiceprint_margin", 0.05),
        ("min_sample_s", 1.5),
        ("use_signal_samples", False),
        ("max_attempts", 2),
    ],
)
def test_defaults(field, expected):
    assert getattr(DiarizationConfig(), field) == expected


def test_knobs_that_wait_for_the_bench_start_unset():
    config = DiarizationConfig()
    assert config.max_samples_per_speaker is None
    assert config.harvest_max_s is None
    assert config.timeout_s is None


def test_the_merge_pass_can_be_turned_off():
    assert (
        DiarizationConfig(cluster_merge_threshold=None).cluster_merge_threshold is None
    )
    with pytest.raises(ValidationError):
        DiarizationConfig(cluster_merge_threshold=1.5)


def test_the_voiceprint_gate_sits_between_like_voices_and_genuine_prints():
    """The calibration bench: a like voice up to 0.77, genuine from 0.85."""
    config = DiarizationConfig()
    assert 0.77 < config.voiceprint_threshold < 0.85
    assert config.voiceprint_margin < config.voiceprint_threshold
    assert 0 <= config.chunk_link_threshold <= 1


def test_an_owner_config_overrides_a_default():
    config = DiarizationConfig(
        enabled=True, threads=2, cluster_threshold=0.6, harvest_max_s=600
    )
    assert config.enabled is True
    assert config.threads == 2
    assert config.cluster_threshold == 0.6
    assert config.harvest_max_s == 600


@pytest.mark.parametrize(
    "field,value",
    [
        ("threads", 0),
        ("cluster_threshold", 0),
        ("voiceprint_threshold", 1.5),
        ("max_chunk_s", 0),
        ("min_sample_s", 0),
        ("max_attempts", 0),
    ],
)
def test_bad_values_are_rejected(field, value):
    with pytest.raises(ValidationError):
        DiarizationConfig(**{field: value})


def test_a_misspelled_key_is_an_error():
    with pytest.raises(ValidationError):
        DiarizationConfig.model_validate({"cluster_treshold": 0.6})
