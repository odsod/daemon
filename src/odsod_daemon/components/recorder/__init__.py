"""Place recordings from a portable recorder into its host root.

SUBSYSTEM: recorder
Reads: events/recorder, common config, the recording stream on stdin.
Writes: audio/mic, events/capture, events/recorder, run/place.lock.
ADR: docs/adr/0026-portable-recorder.md
"""

from odsod_daemon.components.recorder.config import RecorderConfig as CONFIG_MODEL

SUBSYSTEM = "recorder"

__all__ = ["CONFIG_MODEL"]
