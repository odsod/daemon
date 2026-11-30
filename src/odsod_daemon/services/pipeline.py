"""The pipeline service: signals, recorder, transcript, interactions, publishing.

On the base, the host components also run per satellite host root. A
satellite runs only signals, sync and the recorder device side (ADR-0024,
ADR-0026, ADR-0027).
"""

from __future__ import annotations

from odsod_daemon.components import (
    interactions,
    publish,
    recorder,
    signals,
    sync,
    transcript,
)
from odsod_daemon.services.runner import ServiceSpec

NAME = "pipeline"

COMPONENTS = [
    signals,
    recorder,
    transcript,
    interactions,
    publish,
]

PER_HOST = [transcript, interactions, publish]

SATELLITE = [signals, sync, recorder]

SERVICE = ServiceSpec(NAME, COMPONENTS, per_host=PER_HOST, satellite=SATELLITE)
