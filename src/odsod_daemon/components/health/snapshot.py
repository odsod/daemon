"""Read each health source once into an evaluation snapshot."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from odsod_daemon.components.calendar.contract import (
    STATE_SEPARATOR,
    CalendarConfig,
)
from odsod_daemon.components.health import units
from odsod_daemon.components.health.backlog import BacklogTracker
from odsod_daemon.components.health.config import ControlConfig
from odsod_daemon.components.health.contract import (
    Backlog,
    Reason,
    RecorderState,
    Severity,
)
from odsod_daemon.components.install.contract import InstallRecord, PreviousCommit
from odsod_daemon.components.servers.contract import Inference
from odsod_daemon.lib import audio, clock, config, documents, paths, streams, systemd

SEVERITY: dict[str, Severity] = {
    "capture-stalled": "error",
    "keys-socket-missing": "error",
    "mic-muted": "mark",
    "mic-silent": "mark",
    "inference-unreachable": "warning",
    "parakeet-unavailable": "warning",
    "target-missing": "warning",
    "no-speaking-indicator": "warning",
    "calendar-unavailable": "warning",
    "interactions-waiting": "warning",
    "loop-stalled": "warning",
    "mute-failed": "warning",
    "stale-mutes-cleared": "warning",
    "sync-behind": "warning",
    "recorder-mount": "error",
    "recorder-file": "warning",
    "recorder-clock": "warning",
    "recorder-disk": "error",
    "diarization-unavailable": "warning",
}


@dataclass
class Snapshot:
    now: datetime
    graphical: bool = True
    # This host runs the inference servers (config section inference).
    inference: bool = False
    # This host has the keys system unit (`install --system`).
    keys: bool = False
    units: dict[str, systemd.UnitState | None] = field(default_factory=dict)
    faults: list[Reason] = field(default_factory=list)
    newest_audio: dict[str, str | None] = field(default_factory=dict)
    # The last wake from suspend that the reading process saw.
    resumed: str | None = None
    backlog: Backlog = field(default_factory=lambda: Backlog(count=0, seconds=0))
    oldest_end: str | None = None
    status: dict[str, Any] = field(default_factory=dict)
    paused_since: str | None = None
    # None on a base: it has no sync (ADR-0024).
    sync_paused_since: str | None = None
    satellite: bool = False
    base: str | None = None
    last_sync: str | None = None
    install: InstallRecord | None = None
    previous: PreviousCommit | None = None
    # Each configured calendar source and its state, in config order.
    calendar: dict[str, str] = field(default_factory=dict)
    # Each recorder host root's last import and waiting audio.
    recorders: dict[str, RecorderState] = field(default_factory=dict)


def optional(path):
    try:
        return documents.read_json(path)
    except FileNotFoundError:
        return None


async def gather(
    roots: paths.Roots,
    source: systemd.UnitStateSource,
    *,
    now: datetime | None = None,
    tracker: BacklogTracker | None = None,
    settings: ControlConfig | None = None,
) -> Snapshot:
    now = now or clock.utc_now()
    settings = settings or config.section("control", ControlConfig, roots=roots)
    # ADR-0024: a satellite runs no calendar and segments nothing.
    try:
        common = config.load_common(roots)
    except config.ConfigError, ValueError:
        common = None
    satellite = common is not None and common.role == "satellite"
    # Like install: a host with no config file runs no server.
    inference = (
        roots.config_file.exists()
        and config.section("inference", Inference, roots=roots).enabled
    )
    result = Snapshot(now=now, inference=inference, satellite=satellite)
    result.calendar = calendar_states(roots, satellite=satellite)
    graphical = await source.get("graphical-session.target")
    result.graphical = graphical is not None and graphical.active_state == "active"
    paused = optional(roots.run / "paused")
    if paused is not None:
        result.paused_since = paused["since"]
    keys = await source.get(units.unit("keys"), scope="system")
    result.keys = keys is not None and keys.load_state != "not-found"
    for service in units.NAMES:
        shipped = units.shipped(service, inference=inference, keys=result.keys)
        if service == "keys":
            state = keys if shipped else None
        else:
            state = await source.get(units.unit(service)) if shipped else None
        result.units[service] = state
        if service == "calendar":
            # The timer can be active while the oneshot service failed.
            result.units["calendar-service"] = await source.get(units.CALENDAR_SERVICE)
        if state is None or state.active_state != "active":
            continue
        # ADR-0024: pipeline and speech also run per satellite host root.
        sources = [("", roots.run / "health" / f"{service}.json")]
        if service in ("pipeline", "speech"):
            hosts = roots.state / paths.HOSTS
            sources += [
                (f"{host}: ", hosts / host / "run/health" / f"{service}.json")
                for host in paths.satellites(state=roots.state)
            ]
        try:
            for prefix, path in sources:
                health = optional(path)
                for fault in health["faults"] if health is not None else []:
                    result.faults.append(
                        Reason(
                            **{k: fault[k] for k in ("code", "since", "fix")},
                            key=fault.get("key"),
                            message=prefix + fault["message"],
                            service=service,
                            severity=SEVERITY[fault["code"]],
                        )
                    )
                    if fault["code"] == "calendar-unavailable":
                        # The fault message ends with the source state.
                        key = fault.get("key")
                        if key is not None and key in result.calendar:
                            result.calendar[key] = fault["message"].rsplit(
                                STATE_SEPARATOR, 1
                            )[-1]
        except OSError, ValueError, KeyError, TypeError:
            result.faults.append(
                Reason(
                    code="health-unreadable",
                    severity="warning",
                    service=service,
                    since=clock.iso(now),
                    message=f"Health file of {service} is unreadable.",
                )
            )
        else:
            if service == "calendar":
                # The sources stay `unknown` until the calendar health is read.
                result.calendar = {
                    name: "ok" if state == "unknown" else state
                    for name, state in result.calendar.items()
                }
    session = result.units.get("session")
    if session is not None and session.active_state == "active":
        try:
            status = optional(roots.run / "status.json")
            if (
                status is not None
                and status["mode"] in ("idle", "dictating")
                and status["keys"]
                in ("connected", "paused", "no-inference", "no-socket")
            ):
                result.status = status
        except OSError, ValueError, KeyError, TypeError:
            pass
    starts = {}
    for channel in audio.CHANNELS:
        end = None
        for hour in (audio.hour_start(now) - timedelta(hours=1), audio.hour_start(now)):
            file = audio.hour_file(roots.state, channel, hour)
            try:
                size = file.stat().st_size
            except FileNotFoundError:
                continue
            covered = hour + timedelta(seconds=audio.seconds_for(size))
            end = max(end, covered) if end else covered
            starts.setdefault(channel, clock.iso(hour))
        result.newest_audio[channel] = clock.iso(end) if end else None
    capture = result.units.get("capture")
    if capture is not None and capture.active_state == "active":
        starts = {
            channel: max(start, timestamp(capture), key=clock.parse_iso)
            for channel, start in starts.items()
        }
    if tracker is None:
        loaded = common or config.load_common(roots)
        tracker = BacklogTracker(roots.state, loaded.retention_days)
        tracker.rebuild(now)
    if common is not None and satellite:
        result.base = common.base
        flag = optional(roots.state / "sync-paused")
        if flag is not None:
            result.sync_paused_since = flag["since"]
        try:
            status = optional(roots.run / "sync.json")
            result.last_sync = status["last_ok"] if status else None
        except OSError, ValueError, KeyError, TypeError:
            pass
    result.backlog = tracker.report(
        now,
        {} if satellite else result.newest_audio,
        settings.backlog_warning_s,
        starts,
    )
    result.oldest_end = tracker.oldest_end
    current = optional(roots.state / "install/current")
    previous = optional(roots.state / "install/previous-commit")
    result.install = InstallRecord.model_validate(current) if current else None
    result.previous = PreviousCommit.model_validate(previous) if previous else None
    result.recorders = recorder_states(
        roots, now, common.retention_days if common is not None else 14
    )
    return result


def recorder_states(
    roots: paths.Roots, now: datetime, retention_days: int
) -> dict[str, RecorderState]:
    """Each recorder host root's last import and waiting utterances (ADR-0026)."""
    found: dict[str, RecorderState] = {}
    for host in paths.satellites(state=roots.state):
        state = roots.state / paths.HOSTS / host
        directory = state / "events/recorder"
        if not directory.is_dir():
            continue
        stamps = [
            record["ts"]
            for path in sorted(directory.glob("*.jsonl"))
            for record in streams.read_day(path)
            if record.get("kind") == "imported" and isinstance(record.get("ts"), str)
        ]
        tracker = BacklogTracker(state, retention_days)
        tracker.rebuild(now)
        waiting = tracker.report(now, {}, 0)
        found[host] = RecorderState(
            last_import=max(stamps, key=clock.parse_iso) if stamps else None,
            waiting=waiting.count,
            seconds=waiting.seconds,
        )
    return found


def timestamp(state: systemd.UnitState | None) -> str:
    seconds = state.state_change_timestamp / 1_000_000 if state else 0
    return clock.iso(datetime.fromtimestamp(seconds, UTC))


def calendar_states(roots: paths.Roots, *, satellite: bool) -> dict[str, str]:
    """The configured calendar sources: `unknown` until the pipeline is read.

    A satellite runs no calendar (ADR-0025), and a bad section never stops
    status or the tray: both give no line at all.
    """
    if satellite or not roots.config_file.exists():
        return {}
    try:
        sources = config.section("calendar", CalendarConfig, roots=roots).sources
    except config.ConfigError, ValueError:
        return {}
    return {source.name: "unknown" for source in sources}
