#!/usr/bin/env python3
#
# app/api/runtime.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Runtime state shared with the routers through ``app.state.runtime``; ports only, no adapter types."""

import asyncio
import re
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import Depends, Request
from gillbates_rct_protocol.catalog.base import MetricCatalog
from gillbates_watchdog import ServiceSupervisor

from app.api.models import DeviceReadiness
from app.core.clock import Clock
from app.core.config import DeviceEntry, Settings
from app.core.errors import DeviceApiError, UnknownDevice, UnknownMetric
from app.dispatch.base import BatteryDispatchPort
from app.dispatch.battery_facts import NoVerifiedCapacity, VerifiedCapacityPort
from app.energy.base import EnergyManagerPort
from app.energy.readings import EnergyReadingsPort
from app.gateway.base import DeviceGateway, DeviceState
from app.gateway.vendor import VendorDiagnostics
from app.observability.exporter import MetricsExporter
from app.observability.stats import ServiceCounters
from app.scheduling.shutdown import ShutdownCoordinator

# A device is ready when it answers; a degraded device still delivers values.
READY_STATES = frozenset({DeviceState.OK, DeviceState.DEGRADED})
_NAME_ECHO = re.compile(r"[^\x20-\x7e]")


@dataclass(slots=True)
class Runtime:
    settings: Settings
    clock: Clock
    catalog: MetricCatalog
    gateway: DeviceGateway
    # Replaced as a whole on reconfiguration and never mutated in place, so a reader on another
    # thread that took a reference iterates a stable snapshot.
    devices: dict[str, DeviceEntry]
    roles: dict[str, str]
    shutdown: ShutdownCoordinator | None = None
    exporter: MetricsExporter | None = None
    stats: ServiceCounters | None = None
    vendor: VendorDiagnostics | None = None
    tasks: list = field(default_factory=list)
    dispatch: BatteryDispatchPort | None = None
    # Typed against the narrow protocol in app/energy/base.py, not the concrete manager, so this
    # module keeps its ports-only rule and a router can be tested against a stub.
    energy: EnergyManagerPort | None = None
    # Cache-only sign-normalized readings, independent of dispatch/Energy-Manager state, so the
    # dashboard's energy_flow projection works even with write support disabled (design §4.2).
    energy_readings: EnergyReadingsPort | None = None
    # Evidence-backed usable battery capacity (cache/store only). The default never yields a value.
    battery_capacity: VerifiedCapacityPort = field(default_factory=NoVerifiedCapacity)
    # Register names through which battery dispatch commands the device; injected by the composition
    # root so routers need not import the vendor adapter that defines them.
    dispatch_control_registers: frozenset[str] = frozenset()
    export_task: asyncio.Task | None = None  # the running push-exporter task; an explicit handle (not list position)
    export_supervisor: ServiceSupervisor | None = None
    export_stopping: bool = False
    # Set when a device reconfiguration failed after the old graph was torn down: the live graph is
    # then partial, so readiness must not report the service as healthy.
    graph_failed: bool = False
    # Set when the startup dispatch-recovery sweep itself raised: the dispatch loops are then not
    # started, so readiness must report not-ready until a restart retries the sweep. A per-device
    # restore that merely stays pending is tracked by the controller's recovery_ready() instead.
    dispatch_recovery_failed: bool = False

    def shutting_down(self) -> bool:
        return self.shutdown is not None and self.shutdown.plan is not None

    def ensure_accepting(self) -> None:
        """Reject new device work once the shutdown began (Requirement 27.8)."""
        if self.shutting_down():
            raise DeviceApiError("not_ready")

    def device(self, device_id: str) -> DeviceEntry:
        entry = self.devices.get(device_id)
        if entry is None:
            raise UnknownDevice(device_id=device_id)
        return entry

    def metric(self, name: str) -> None:
        if not self.catalog.exists(name):
            raise UnknownMetric(name=name)

    def readiness(self) -> list[DeviceReadiness]:
        result = []
        for device_id in self.devices:
            status = self.gateway.device_status(device_id)
            result.append(DeviceReadiness(**{k: getattr(status, k) for k in DeviceReadiness.model_fields}))
        return result


def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]


def echo_name(value: str) -> str:
    """Printable, length-limited form of a client supplied name for error texts."""
    return _NAME_ECHO.sub("?", value)[:64]
