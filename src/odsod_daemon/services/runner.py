"""Run the components of one service in one process.

A service is composition only. Its components run in one ``asyncio.TaskGroup``.
``READY=1`` goes out when every component has started. ``WATCHDOG=1`` goes out
every half ``WATCHDOG_USEC``.

On the base, the ``per_host`` components also run once per satellite host
root. On a satellite, only the ``satellite`` components run (ADR-0024).
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from odsod_daemon.lib import clock, config, healthfile, paths, systemd

log = logging.getLogger(__name__)


class ComponentNotBuilt(RuntimeError):
    """The component has no ``run`` yet."""


HOST_SCAN_S = 60.0
LOOP_TICK_S = 1.0
LOOP_LOG_S = 0.25
LOOP_FAULT_S = 1.0
LOOP_SUM_S = 10.0
LOOP_WINDOW_S = 60.0
LOOP_CODE = "loop-stalled"


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    components: Sequence[ModuleType]
    # Of ``components``: the ones that also run per satellite host root.
    per_host: Sequence[ModuleType] = ()
    # The components on a satellite. None: the service is the same there.
    satellite: Sequence[ModuleType] | None = None

    def plan(self, role: str) -> tuple[list[ModuleType], list[ModuleType]]:
        """Return (components for this host, components per host root)."""
        if role == "satellite" and self.satellite is not None:
            return list(self.satellite), []
        if role == "satellite":
            return list(self.components), []
        return list(self.components), [m for m in self.components if m in self.per_host]


def role_of(spec: ServiceSpec) -> str:
    if not spec.per_host and spec.satellite is None:
        return "base"
    return config.load_common().role


@dataclass(frozen=True)
class PreparedComponent:
    runner: Callable[..., Awaitable[Any]]
    section: Any


def load_component(name: str) -> ModuleType:
    module_name = name.replace("-", "_")
    if not module_name or not module_name.replace("_", "").isalnum():
        raise ValueError(f"bad component name: {name!r}")
    return importlib.import_module(f"odsod_daemon.components.{module_name}")


def prepare_component(module: ModuleType) -> PreparedComponent:
    """Resolve a component's ``run`` and config section before it starts."""
    runner: Callable[..., Awaitable[Any]] | None = getattr(module, "run", None)
    if runner is None:
        raise ComponentNotBuilt(f"{module.__name__}: no run()")
    model = getattr(module, "CONFIG_MODEL", None)
    section: Any = None
    if model is not None:
        section = config.section(module.SUBSYSTEM, model)
    return PreparedComponent(runner=runner, section=section)


async def run_prepared(prepared: PreparedComponent, *, once: bool = False) -> None:
    await prepared.runner(prepared.section, once=once)


async def run_component(module: ModuleType, *, once: bool = False) -> None:
    """Load a component's config section and run it."""
    await run_prepared(prepare_component(module), once=once)


async def _mark_started(
    prepared: PreparedComponent, started: asyncio.Event, *, once: bool
) -> None:
    started.set()
    await run_prepared(prepared, once=once)


async def _watchdog(interval_s: float) -> None:
    while True:
        await clock.sleep(interval_s)
        systemd.sd_notify("WATCHDOG=1")


async def _loop_lag(name: str) -> None:
    """Warn when a service holds its event loop, and report it as a fault."""
    health_path = paths.roots().run / f"health/{name}.json"
    resume = clock.Resume()
    last_resume = resume.at
    lags: deque[tuple[float, float]] = deque()
    faulted = False
    reported = 0.0
    while True:
        began = clock.monotonic()
        await clock.sleep(LOOP_TICK_S)
        now = clock.monotonic()
        resumed = resume.poll()
        if resumed is not None and resumed != last_resume:
            # Suspend stops the monotonic clock: this tick is not a stall.
            last_resume = resumed
            continue
        lag = now - began - LOOP_TICK_S
        if lag >= LOOP_LOG_S:
            log.warning("event loop held %.2f s", lag)
        lags.append((now, lag))
        while lags and now - lags[0][0] >= LOOP_WINDOW_S:
            lags.popleft()
        stalled = any(value >= LOOP_FAULT_S for _, value in lags) or (
            sum(value for _, value in lags) >= LOOP_SUM_S
        )
        if stalled:
            longest = max(value for _, value in lags)
            if not faulted or longest > reported:
                health = healthfile.HealthFile(health_path, name)
                health.set(LOOP_CODE, f"event loop held {longest:.2f} s")
                health.rewrite()
                faulted, reported = True, longest
        elif faulted:
            health = healthfile.HealthFile(health_path, name)
            health.clear(LOOP_CODE)
            health.rewrite()
            faulted, reported = False, 0.0


def _void_health(name: str) -> None:
    health = paths.roots().run / f"health/{name}.json"
    if health.exists():
        # Faults of the previous run void at start; components set them again.
        healthfile.HealthFile(health, name).rewrite_empty()


def _start_host(
    group: asyncio.TaskGroup, name: str, host: str, prepared: list[PreparedComponent]
) -> None:
    # Tasks copy the context when they are created, so they keep the host root.
    with paths.host(host):
        _void_health(name)
        for item in prepared:
            group.create_task(run_prepared(item))


async def _scan_hosts(
    group: asyncio.TaskGroup,
    name: str,
    prepared: list[PreparedComponent],
    known: set[str],
) -> None:
    while True:
        await clock.sleep(HOST_SCAN_S)
        for host in paths.satellites():
            if host not in known:
                known.add(host)
                _start_host(group, name, host, prepared)


async def run_service(spec: ServiceSpec, *, once: bool = False) -> None:
    modules, per_host = spec.plan(role_of(spec))
    prepared = [prepare_component(module) for module in modules]
    hosted = [prepare_component(module) for module in per_host]
    hosts = paths.satellites() if hosted else []
    if once:
        for item in prepared:
            await run_prepared(item, once=True)
        for host in hosts:
            with paths.host(host):
                for item in hosted:
                    await run_prepared(item, once=True)
        return

    _void_health(spec.name)
    started = [asyncio.Event() for _ in prepared]
    owns_watchdog = any(getattr(module, "WATCHDOG_OWNER", False) for module in modules)
    # The monitor lives as long as the service, not as long as one component.
    lag = asyncio.create_task(_loop_lag(spec.name))
    try:
        async with asyncio.TaskGroup() as group:
            for item, event in zip(prepared, started, strict=True):
                group.create_task(_mark_started(item, event, once=False))
            await asyncio.gather(*(event.wait() for event in started))
            if hosted:
                for host in hosts:
                    _start_host(group, spec.name, host, hosted)
                group.create_task(_scan_hosts(group, spec.name, hosted, set(hosts)))
            systemd.sd_notify("READY=1")
            interval = systemd.watchdog_interval()
            if interval is not None and not owns_watchdog:
                group.create_task(_watchdog(interval))
    finally:
        lag.cancel()
        with suppress(asyncio.CancelledError):
            await lag
