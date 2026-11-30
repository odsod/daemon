"""The pipeline service: signals, transcript, interactions, publishing.

On the base, the host components also run per satellite host root. A
satellite runs only signals and sync (ADR-0024, ADR-0027).
"""

from __future__ import annotations

from odsod_daemon.components import (
    interactions,
    publish,
    signals,
    sync,
    transcript,
)
from odsod_daemon.services.runner import ServiceSpec

NAME = "pipeline"

COMPONENTS = [
    signals,
    transcript,
    interactions,
    publish,
]

PER_HOST = [transcript, interactions, publish]

SATELLITE = [signals, sync]

SERVICE = ServiceSpec(NAME, COMPONENTS, per_host=PER_HOST, satellite=SATELLITE)
