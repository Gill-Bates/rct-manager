#!/usr/bin/env python3
#
# app/history/reporting.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Read-only history reporting: per series coverage, findings, retention extension scope and metrics."""

import json
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from gillbates_rct_history import Interval, LoggerFamily

from app.history.auditor import AuditReason
from app.history.consistency import FINDING_KIND as CONSISTENCY_KIND
from app.history.coverage import CoverageState, IntervalStore
from app.history.discovery import STATUSES, SeriesState, SeriesStore
from app.history.gates import GateId, GateState, GateStore
from app.history.ledger import LedgerDb
from app.history.planner import REASON_EXTENSION_PENDING, missing_ranges
from app.history.retention import PolicyStore
from app.observability.inbound_status import HistoryDeviceMetrics

if TYPE_CHECKING:
    from app.history.engine import HistorySyncEngine

# Findings the report lists; the target-level ones carry object id 0.
AUDIT_KINDS = (*(reason.value for reason in AuditReason), "identity_mismatch")
MAX_RANGES = 50
MAX_FINDINGS = 100
METRICS_TTL_SECONDS = 15.0
WRITE_RESULTS = ("ok", "error", "unverified")


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _seconds(items: Sequence[tuple[datetime, datetime]]) -> float:
    return sum((end - start).total_seconds() for start, end in items)


def _records(seconds: float, state: SeriesState) -> int:
    step = state.resolution_seconds
    return round(seconds / step) if step else 0


def _ranges(items: Sequence[tuple[datetime, datetime]]) -> dict[str, Any]:
    return {
        "ranges": [
            {"start": s.isoformat(), "end": e.isoformat()}
            for s, e in items[:MAX_RANGES]
        ],
        "ranges_truncated": len(items) > MAX_RANGES,
    }


class HistoryReporter:
    """Implements the history side of the inbound status report and the history metrics."""

    def __init__(
        self,
        ledger: LedgerDb,
        engine: HistorySyncEngine,
        devices: Callable[[], Sequence[str]],
        gates: Callable[[], GateStore | None],
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ledger = ledger
        self._engine = engine
        self._devices = devices
        self._gates = gates
        self._series = SeriesStore(ledger)
        self._intervals = IntervalStore(ledger)
        self._policies = PolicyStore(ledger)
        self._monotonic = monotonic
        self._cache: tuple[float, list[HistoryDeviceMetrics]] | None = None

    def _channel_unverified(self) -> bool:
        store = self._gates()
        return store is not None and store.get(GateId.G3).state is not GateState.GO

    def _finding_counts(self, kind: str, identity: str) -> dict[int, int]:
        with self._ledger.connect() as db:
            rows = db.execute(
                "SELECT object_id, COUNT(*) FROM findings WHERE kind = ? AND status = 'open' "
                "AND identity = ? GROUP BY object_id",
                (kind, identity),
            ).fetchall()
        return {int(row[0] or 0): int(row[1]) for row in rows}

    def _conflict_counts(self, identity: str) -> dict[int, int]:
        with self._ledger.connect() as db:
            rows = db.execute(
                "SELECT object_id, COUNT(*) FROM conflicts WHERE status = 'open' "
                "AND identity = ? GROUP BY object_id",
                (identity,),
            ).fetchall()
        return {int(row[0]): int(row[1]) for row in rows}

    def _series_rows(self, identity: str) -> list[dict[str, Any]]:
        consistency = self._finding_counts(CONSISTENCY_KIND, identity)
        collisions = self._conflict_counts(identity)
        rows: list[dict[str, Any]] = []
        for state in self._series.all(identity):
            intervals = self._intervals.load(identity, state.object_id)
            per_state: Counter[str] = Counter()
            for item in intervals:
                per_state[item.state.value] += (item.end - item.start).total_seconds()
            missing = missing_ranges(intervals)
            rows.append(
                {
                    "name": state.metric,
                    "object_id": f"0x{state.object_id:08X}",
                    "family": state.family,
                    "status": state.status,
                    "earliest": _iso(state.earliest),
                    "latest": _iso(state.latest),
                    "exhausted": state.exhausted,
                    "resolution_seconds": state.resolution_seconds,
                    "coverage_seconds": dict(sorted(per_state.items())),
                    "missing_records": _records(_seconds(missing), state),
                    "missing": _ranges(missing),
                    "unset_clock_records": state.unset_clock_records,
                    "collisions": collisions.get(state.object_id, 0),
                    "consistency_findings": consistency.get(state.object_id, 0),
                }
            )
        return rows

    def _device_view(self, device_id: str) -> dict[str, Any]:
        identities = self._series.identities(device_id)
        identity = identities[0] if identities else None
        status = self._engine.status(device_id)
        return {
            "device_id": device_id,
            "sync_status": status or "pending",
            "identity": identity,
            "identity_mismatch": status == "identity_mismatch",
            "channel_unverified": self._channel_unverified(),
            "series": self._series_rows(identity) if identity else [],
        }

    # HistoryStatusSource
    def history_summary(self) -> list[dict[str, Any]]:
        return [self._device_view(device_id) for device_id in self._devices()]

    def audit_findings(self) -> list[dict[str, Any]]:
        with self._ledger.connect() as db:
            owners = {
                row[0]: row[1]
                for row in db.execute(
                    "SELECT identity, device_id FROM identity_map"
                ).fetchall()
            }
            rows = []
            for kind in AUDIT_KINDS:
                rows += db.execute(
                    "SELECT id, kind, identity, object_id, detail, created_at FROM findings "
                    "WHERE status = 'open' AND kind = ? ORDER BY id DESC LIMIT ?",
                    (kind, MAX_FINDINGS),
                ).fetchall()
        rows.sort(key=lambda row: row[0], reverse=True)
        result: list[dict[str, Any]] = []
        for _, kind, identity, object_id, detail, created_at in rows[:MAX_FINDINGS]:
            document = json.loads(detail)
            result.append(
                {
                    "kind": kind,
                    "device_id": owners.get(identity) or document.get("device"),
                    "object_id": f"0x{int(object_id):08X}" if object_id else None,
                    "detail": document,
                    "created_at": created_at,
                }
            )
        return result

    def retention_extension(self) -> dict[str, Any] | None:
        """Scope of a retention extension that waits for the operator; None when nothing waits."""
        version = self._policies.pending_extension()
        if version is None:
            return None
        scope: list[dict[str, Any]] = []
        total = 0
        for device_id in self._devices():
            identities = self._series.identities(device_id)
            if not identities:
                continue
            for state in self._series.all(identities[0]):
                held = [
                    item
                    for item in self._intervals.load(identities[0], state.object_id)
                    if item.state is CoverageState.EXPIRED
                    and item.reason == REASON_EXTENSION_PENDING
                ]
                if not held:
                    continue
                spans = [(item.start, item.end) for item in held]
                recoverable = _seconds(_clip(held, state.earliest, state.latest, state))
                unrecoverable = _seconds(spans) - recoverable
                total += _records(recoverable, state)
                scope.append(
                    {
                        "device_id": device_id,
                        "name": state.metric,
                        "family": state.family,
                        **_ranges(spans),
                        "recoverable_records": _records(recoverable, state),
                        "unrecoverable_records": _records(unrecoverable, state),
                    }
                )
        return {"version": version, "recoverable_records": total, "series": scope}

    def approve_extension(self) -> dict[str, Any]:
        """Scope as it was shown, then the approval; ``approved`` False when nothing waited."""
        scope = self.retention_extension()
        approved = self._engine.approve_extension()
        self._cache = None
        return {"approved": approved, "scope": scope}

    # HistoryMetricsSource
    def history_metrics(self) -> list[HistoryDeviceMetrics]:
        now = self._monotonic()
        if self._cache is not None and now - self._cache[0] < METRICS_TTL_SECONDS:
            return self._cache[1]
        audit = self._engine.audit_counters
        audit_counts = audit.items() if audit is not None else {}
        writes = self._engine.write_counts()
        families = tuple(f.value for f in LoggerFamily)
        metrics: list[HistoryDeviceMetrics] = []
        for device_id in self._devices():
            identities = self._series.identities(device_id)
            rows = self._series_rows(identities[0]) if identities else []
            series = {(f, s): 0 for f in families for s in STATUSES}
            missing = dict.fromkeys(families, 0)
            for row in rows:
                series[(row["family"], row["status"])] += 1
                missing[row["family"]] += row["missing_records"]
            metrics.append(
                HistoryDeviceMetrics(
                    device_id,
                    series,
                    missing,
                    {r: writes.get((device_id, r), 0) for r in WRITE_RESULTS},
                    sum(row["consistency_findings"] for row in rows),
                    {
                        reason.value: audit_counts.get((device_id, reason.value), 0)
                        for reason in AuditReason
                    },
                    sum(row["collisions"] for row in rows),
                )
            )
        self._cache = (now, metrics)
        return metrics


def _clip(
    held: Sequence[Interval],
    earliest: datetime | None,
    latest: datetime | None,
    state: SeriesState,
) -> list[tuple[datetime, datetime]]:
    """Parts of the held intervals the source can still deliver."""
    if earliest is None or latest is None:
        return []
    end = latest + timedelta(seconds=state.resolution_seconds or 0)
    spans = [(max(i.start, earliest), min(i.end, end)) for i in held]
    return [(s, e) for s, e in spans if e > s]
