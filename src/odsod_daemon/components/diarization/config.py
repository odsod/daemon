"""Diarization settings from ADR-0028.

The model keys name the pins of ``models.py``. The defaults come from the
model spike (``docs/investigation/2026-12-03-diarization-models.md``): CAM++
separates the labelled clip best and costs the least RAM and time, the
segmentation uses 0.3 s and 0.5 s. The calibration bench
(``docs/investigation/2026-12-04-diarization-calibration.md``) set the cluster
threshold 0.8 with a centroid merge at 0.6, and voiceprints at 0.8.

A knob of `None` waits for the owner bench (ADR-0028); the rest carry a
starting value the bench tunes. Retries default to 2, because a crash keeps
the interaction open and the process is cheap to run again.
"""

from pydantic import BaseModel, ConfigDict, Field

# Pins of components/diarization/models.py (ADR-0028).
SEGMENTATION_MODEL = "pyannote-segmentation-3.0"
EMBEDDING_MODEL = "campplus"


class DiarizationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Off until the owner enables it; documents are then byte-identical.
    enabled: bool = False
    threads: int = Field(default=4, ge=1)
    segmentation_model: str = SEGMENTATION_MODEL
    embedding_model: str = EMBEDDING_MODEL
    min_duration_on_s: float = Field(default=0.3, gt=0)
    min_duration_off_s: float = Field(default=0.5, ge=0)
    # sherpa over-splits at 0.8, and the merge pass glues its near copies back
    # (ADR-0028); `None` turns the pass off.
    cluster_threshold: float = Field(default=0.8, gt=0)
    cluster_merge_threshold: float | None = Field(default=0.6, ge=0, le=1)
    # A 3 h talk as float32 needs about 700 MB; 1800 s bounds RAM.
    max_chunk_s: float = Field(default=1800, gt=0)
    # Genuine prints score 0.85 to 0.94 and a like voice up to 0.77, so a
    # name needs 0.8; the margin barely matters at that gate (bench).
    chunk_link_threshold: float = Field(default=0.7, ge=0, le=1)
    voiceprint_threshold: float = Field(default=0.8, ge=0, le=1)
    voiceprint_margin: float = Field(default=0.05, ge=0, le=1)
    # Shorter clusters keep too little speech to embed well.
    min_sample_s: float = Field(default=1.5, gt=0)
    max_samples_per_speaker: int | None = Field(default=None, ge=1)
    harvest_max_s: float | None = Field(default=None, gt=0)
    # Browser speaking indicators are unproven; store them, do not match them.
    use_signal_samples: bool = False
    timeout_s: float | None = Field(default=None, gt=0)
    max_attempts: int = Field(default=2, ge=1)
