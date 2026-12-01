"""Expected unit names and commands for their scope."""

from odsod_daemon.components.install.contract import SERVICES
from odsod_daemon.components.servers.contract import SERVERS as SERVER_UNITS

SERVERS = tuple(server.name for server in SERVER_UNITS)
CALENDAR_SERVICE = "odsod-daemon-calendar.service"
NAMES = (
    "capture",
    "speech",
    "pipeline",
    "session",
    "tray",
    "calendar",
    "keys",
    *SERVERS,
)


def unit(service: str) -> str:
    kind = "timer" if service == "calendar" else "service"
    return f"odsod-daemon-{service}.{kind}"


def shipped(service: str, *, inference: bool, keys: bool = False) -> bool:
    """Installed on this host: a server only where inference is enabled.

    keys comes from `install --system`, so the caller says if its unit exists.
    """
    if service == "keys":
        return keys
    return inference if service in SERVERS else service in SERVICES


def expected(
    service: str,
    *,
    graphical: bool,
    paused: bool,
    inference: bool = False,
    satellite: bool = False,
    keys: bool = False,
) -> bool:
    if not shipped(service, inference=inference, keys=keys):
        return False
    if service == "calendar":
        return not satellite
    if service == "capture":
        return graphical and not paused
    if service in ("session", "tray"):
        return graphical
    return True


def fix(service: str) -> str:
    prefix = "sudo systemctl" if service == "keys" else "systemctl --user"
    target = unit(service) if service == "calendar" else f"odsod-daemon-{service}"
    return f"{prefix} restart {target}"
