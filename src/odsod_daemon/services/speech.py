"""The speech service: segmentation, transcription, cleanup, parakeet.

On the base, the host components also run per satellite host root. A
satellite runs only its dictation transcription and cleanup (ADR-0027).
"""

from __future__ import annotations

from odsod_daemon.components import cleanup, parakeet, segmentation, transcription
from odsod_daemon.services.runner import ServiceSpec

NAME = "speech"

COMPONENTS = [
    segmentation,
    transcription,
    cleanup,
    parakeet,
]

PER_HOST = [segmentation, transcription, cleanup]

SATELLITE = [transcription, cleanup]

SERVICE = ServiceSpec(NAME, COMPONENTS, per_host=PER_HOST, satellite=SATELLITE)
