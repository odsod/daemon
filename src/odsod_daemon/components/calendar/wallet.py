"""Read a source's iCal URL from the Secret Service. Never unlock or prompt.

An item is stored by hand under two attributes:

    secret-tool store --label="odsod-daemon calendar work" \\
        service odsod-daemon calendar work

The lookup is blocking, so the service calls it from a thread. It reads the
login collection directly: ``get_default_collection`` would create a missing
collection through an interactive prompt. It never calls ``unlock()``: a
locked wallet skips the source and opens no dialog (ADR-0025 "Secrets").
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import secretstorage

SERVICE = "odsod-daemon"

State = Literal["found", "locked", "missing"]


@dataclass(frozen=True)
class Secret:
    state: State
    url: str | None = None


def lookup(name: str, *, collection: Any | None = None) -> Secret:
    """Read the URL stored under ``service=odsod-daemon, calendar=<name>``.

    ``collection`` replaces the session bus collection, for tests. A wallet
    that does not answer counts as locked: the URL cannot be read either way.
    """
    if collection is not None:
        return _guarded(lambda: _read(collection, name))
    try:
        connection = secretstorage.dbus_init()
    except Exception:
        # No session bus, or no Secret Service behind it.
        return Secret("locked")
    try:
        return _guarded(lambda: _read(secretstorage.Collection(connection), name))
    finally:
        connection.close()


def _guarded(read: Callable[[], Secret]) -> Secret:
    try:
        return read()
    except secretstorage.ItemNotFoundException:
        return Secret("missing")
    except Exception:
        # A locked collection, a restarted secrets service, a D-Bus error.
        return Secret("locked")


def _read(collection: Any, name: str) -> Secret:
    if collection.is_locked():
        return Secret("locked")
    attributes = {"service": SERVICE, "calendar": name}
    for item in collection.search_items(attributes):
        try:
            value = item.get_secret().decode("utf-8").strip()
        except secretstorage.LockedException:
            return Secret("locked")
        if not value:
            return Secret("missing")
        return Secret("found", value)
    return Secret("missing")
