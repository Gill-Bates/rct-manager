#!/usr/bin/env python3
#
# app/observability/inbound_status.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#
"""Read-only projection of the inbound gateway state for the admin API and the metrics exporter."""
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from app.config import TransportMode
from app.history.gates import FEATURE_GATES, GateId, GateReport, GateState
from app.transport.inbound import AcceptResult
from app.transport.send_policy import FrameClass, ProfileComponent

if TYPE_CHECKING:
    from app.config import DeviceEntry, Settings
    from app.export.events import EventStats
    from app.transport.endpoint import TransportEndpoint
    from app.transport.inbound import InboundListener, SessionRegistry


class HistoryStatusSource(Protocol):
    """Filled by the history slices; until then the report carries empty lists."""

    def audit_findings(self) -> list[dict[str, Any]]: ...

    def history_summary(self) -> list[dict[str, Any]]: ...

    def retention_extension(self) -> dict[str, Any] | None: ...


@dataclass(frozen=True, slots=True)
class InboundDeviceMetrics:
    device_id: str
    last_frame_unix: float | None
    epoch: int
    unknown_objects: int
    send_refused: int


@dataclass(frozen=True, slots=True)
class HistoryDeviceMetrics:
    """Per device values of the history metrics; keys are Logger_Family, status and fixed enums."""

    device_id: str
    series: Mapping[tuple[str, str], int]
    missing_records: Mapping[str, int]
    writes: Mapping[str, int]
    consistency_findings: int
    audit_findings: Mapping[str, int]
    collisions: int


class HistoryMetricsSource(Protocol):
    def history_metrics(self) -> list[HistoryDeviceMetrics]: ...


class InboundMetricsSource(Protocol):
    """What the Prometheus exporter reads; labels stay device id or a fixed enumeration."""

    def listener_up(self) -> bool: ...

    def sessions(self) -> int: ...

    def session_results(self) -> Mapping[str, int]: ...

    def device_metrics(self) -> list[InboundDeviceMetrics]: ...

    def sends_to_inverter(self) -> bool: ...


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class InboundStatus:
    """Builds the ``GET /admin/api/inbound`` payload and the inbound metric values."""

    def __init__(
        self,
        *,
        settings: Callable[[], "Settings"],
        device_endpoints: Callable[[], Iterable[tuple["DeviceEntry", "TransportEndpoint"]]],
        registrations: Callable[[str], int],
        unknown_objects: Callable[[str], int],
        registry: Callable[[], "SessionRegistry | None"],
        listener: Callable[[], "InboundListener | None"],
        events: Callable[[], "EventStats | None"],
        capture_enabled: Callable[[], bool],
    ) -> None:
        self._settings = settings
        self._device_endpoints = device_endpoints
        self._registrations = registrations
        self._unknown_objects = unknown_objects
        self._registry = registry
        self._listener = listener
        self._events = events
        self._capture_enabled = capture_enabled
        self._idle_high_water = 0
        self.history: HistoryStatusSource | None = None

    def _pairs(self) -> list[tuple["DeviceEntry", "TransportEndpoint"]]:
        return list(self._device_endpoints())

    def _policies(self) -> list[Any]:
        return [endpoint.send_policy for _, endpoint in self._pairs()]

    def sends_to_inverter(self) -> bool:
        return any(policy.sends_to_inverter for policy in self._policies())

    def send_profile(self) -> dict[str, Any]:
        """Active profile and allowed frame classes, never labelled passive when it sends."""
        policies = self._policies()
        components: set[ProfileComponent] = set()
        classes: set[FrameClass] = set()
        for policy in policies:
            components |= set(policy.profile)
            classes |= set(policy.allowed_classes())
        if not policies:
            components = {ProfileComponent.RECEIVE_ONLY}
        settings = self._settings()
        sends = bool(components - {ProfileComponent.RECEIVE_ONLY})
        probe_available = self._capture_enabled()
        return {
            "profile": sorted(c.value for c in components),
            "allowed_frame_classes": sorted(c.value for c in classes),
            "sends_to_inverter": sends,
            "pas_period_write": settings.inbound_pas_period_write,
            "diagnostic_probe_available": probe_available,
            "description": (
                "receive only: no byte is sent to the inverter"
                if not sends
                else "active: this profile sends frames to the inverter"
            ),
        }

    def listener_state(self) -> dict[str, Any]:
        listener = self._listener()
        settings = self._settings()
        if listener is None:
            return {
                "listening": False,
                "bind_address": str(settings.inbound_bind_address),
                "port": settings.inbound_port,
            }
        address, port = listener.bind
        return {"listening": listener.listening, "bind_address": address, "port": port}

    def gates(self, reports: Mapping[GateId, GateReport]) -> dict[str, Any]:
        return {
            "gates": {
                gate.value: {
                    "state": report.state.value,
                    "found_at": _iso(report.found_at),
                    "operator": report.operator,
                    "capture_ref": report.capture_ref,
                    "firmware": report.firmware,
                }
                for gate, report in sorted(reports.items())
            },
            "features": {
                feature: (
                    "verified"
                    if all(reports[g].state is GateState.GO for g in needed if g in reports)
                    and all(g in reports for g in needed)
                    else "unverified"
                )
                for feature, needed in FEATURE_GATES.items()
            },
        }

    def devices(self) -> list[dict[str, Any]]:
        registry = self._registry()
        sessions = {s.endpoint_id: s for s in registry.sessions()} if registry else {}
        rows: list[dict[str, Any]] = []
        for entry, endpoint in self._pairs():
            session = sessions.get(endpoint.endpoint_id)
            counters = endpoint.counters
            rows.append(
                {
                    "device_id": entry.device_id,
                    "connected": session is not None,
                    "peer": session.peer if session else None,
                    "connected_since": _iso(session.connected_at) if session else None,
                    "epoch": endpoint.connection_epoch,
                    "frames_valid": counters.frames_valid,
                    "frames_crc_failed": counters.crc_errors,
                    "frames_framing_failed": counters.framing_errors,
                    "discarded_bytes": counters.discarded_bytes,
                    "last_telemetry": _iso(counters.last_frame_at),
                    "periodic_registrations": self._registrations(entry.device_id),
                    "unknown_objects": self._unknown_objects(entry.device_id),
                    "send_refused": endpoint.counters_for(entry.key).send_refused,
                }
            )
        return rows

    def event_export(self) -> dict[str, Any]:
        settings = self._settings()
        events = self._events()
        if events is None:
            return {"enabled": False}
        return {
            "enabled": settings.event_export_active,
            "spool_enabled": settings.event_spool_active,
            "queue_length": events.queue_length,
            "dropped": dict(sorted(events.dropped.items())),
            "pushes_ok": events.pushes_ok,
            "pushes_error": events.pushes_error,
            "exported": events.exported,
            "spooled": events.spooled,
            "pending_in_memory": events.pending_in_memory,
            "spool_limit": events.spool_limit,
            "spool_fill_percent": events.spool_fill_percent,
            "export_failing": events.export_failing,
            "export_failures": events.export_failures,
            "spool_failing": events.spool_failing,
        }

    def report(self, gate_reports: Mapping[GateId, GateReport] | None) -> dict[str, Any]:
        settings = self._settings()
        registry = self._registry()
        history = self.history
        gates = self.gates(gate_reports) if gate_reports is not None else None
        inbound = settings.transport_mode is TransportMode.INBOUND
        return {
            "transport_mode": settings.transport_mode.value,
            "tsdb_configured": settings.tsdb_configured,
            "tsdb_required_reason": (
                None
                if settings.tsdb_configured
                else "The gateway needs a TSDB setting (DB_TYPE and its connection parameters)."
            ),
            "send_profile": self.send_profile() if inbound else None,
            "listener": self.listener_state(),
            "sessions": {
                "active": registry.active_sessions() if registry else 0,
                "limit": registry.session_limit if registry else 0,
            },
            "gates": gates["gates"] if gates else None,
            "features": gates["features"] if gates else None,
            "audit_findings": history.audit_findings() if history else [],
            "devices": self.devices() if inbound else [],
            "event_export": self.event_export(),
            "history": history.history_summary() if history else [],
            "retention_extension": history.retention_extension() if history else None,
        }

    # InboundMetricsSource
    def listener_up(self) -> bool:
        listener = self._listener()
        return listener is not None and listener.listening

    def sessions(self) -> int:
        registry = self._registry()
        return registry.active_sessions() if registry else 0

    def session_results(self) -> Mapping[str, int]:
        registry = self._registry()
        counts = {result.value: 0 for result in AcceptResult}
        if registry is not None:
            for result, count in registry.counters.items():
                counts[result.value] = count
            # idle_timeout is derived from the endpoints, so keep the counter monotonic
            self._idle_high_water = max(self._idle_high_water, registry.idle_timeouts())
        counts[AcceptResult.IDLE_TIMEOUT.value] = self._idle_high_water
        return counts

    def device_metrics(self) -> list[InboundDeviceMetrics]:
        return [
            InboundDeviceMetrics(
                entry.device_id,
                endpoint.counters.last_frame_at.timestamp()
                if endpoint.counters.last_frame_at is not None
                else None,
                endpoint.connection_epoch,
                self._unknown_objects(entry.device_id),
                endpoint.counters_for(entry.key).send_refused,
            )
            for entry, endpoint in self._pairs()
        ]

