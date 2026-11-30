"""The ``recorder`` config section (ADR-0026).

The model lives in ``contract.py`` because install reads the serials.
"""

from odsod_daemon.components.recorder.contract import Device, RecorderConfig

__all__ = ["Device", "RecorderConfig"]
