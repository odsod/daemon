"""Interactions settings from ADR-0016."""

from typing import Literal

from pydantic import BaseModel, Field

from odsod_daemon.components.interactions.contract import SPEAKER_PAD_S

# ADR-0016 "Batch pass" step 6: how a `sys` line combines the browser's
# speaking signal with diarization. `cluster_vote` names a line the browser
# missed from its cluster's other lines (calibration bench, ADR-0028).
SpeakerPrecedence = Literal["signals_first", "voiceprint_first", "cluster_vote"]


class InteractionsConfig(BaseModel):
    # Unknown keys are ignored, so keys of the old LLM summary (`model`,
    # `chunk_chars`, …) in an owner's config.json still load.
    owner_name: str = "Owner"
    owner_aliases: list[str] = []
    silence_cutoff_s: float = Field(default=300, gt=0)
    meeting_cutoffs: dict[str, float] = {}
    skip_max_lines: int = Field(default=3, ge=0)
    speaker_pad_s: float = Field(default=SPEAKER_PAD_S, ge=0)
    echo_threshold: float = Field(default=0.6, ge=0, le=1)
    echo_tolerance_s: float = Field(default=2, ge=0)
    waiting_warn_h: float = Field(default=24, gt=0)
    # The share of the interaction a calendar event must cover (ADR-0025).
    calendar_min_overlap: float = Field(default=0.5, ge=0, le=1)
    calendar_min_s: float = Field(default=300, ge=0)
    calendar_max_event_h: float = Field(default=4, gt=0)
    speaker_precedence: SpeakerPrecedence = "cluster_vote"
