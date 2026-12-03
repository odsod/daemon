"""Split the voices of an interaction into clusters and name known people.

SUBSYSTEM: diarization
Reads: audio buffer, utterances/dictation, text, events/signals,
diarization/ (centroids across host roots), config/people.yaml,
diarization config.
Writes: diarization/, voices/, state/models/diarization/.
ADR: docs/adr/0028-diarization.md
"""

from odsod_daemon.components.diarization.config import (
    DiarizationConfig as CONFIG_MODEL,
)

SUBSYSTEM = "diarization"

__all__ = ["CONFIG_MODEL"]
