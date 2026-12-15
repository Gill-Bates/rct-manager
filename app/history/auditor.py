#!/usr/bin/env python3
#
# app/history/auditor.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Compares the ledger with the TSDB; it never talks to the inverter, so it has no gateway reference."""

import logging
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from app.history.coverage import CoverageState, IntervalStore
from app.history.discovery import SeriesState, SeriesStore
from app.history.fingerprint import TargetProbe, TargetStore
from app.history.ledger import LedgerDb
from app.history.retention import RetentionPolicy
from app.history.verifier import CoverageVerifier, TsdbUnavailable

log = logging.getLogger(__name__)

AUDIT_WINDOW = timedelta(days=31)


class AuditReason(StrEnum):
    TARGET_CHANGED = "target_changed"
    RESTORE_SUSPECTED = "restore_suspected"
    RECORDS_LOST = "records_lost"


@dataclass(frozen=True, slots=True)
class AuditFinding:
    reason: AuditReason
    device_id: str
    identity: str
    object_id: int = 0  # 0 for a finding about the whole target


class AuditCounters:
    """``rct_history_audit_findings_total{device,reason}``; the metric reads ``items()``."""

    def __init__(self) -> None:
        self._counts: Counter[tuple[str, str]] = Counter()

    def record(self, finding: AuditFinding) -> None:
        self._counts[(finding.device_id, finding.reason.value)] += 1

    def items(self) -> dict[tuple[str, str], int]:
        return dict(self._counts)


def _text(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


class CoverageAuditor:
    """Target identity check and a rotating per-series window check, both against the TSDB only."""

    def __init__(
        self,
        ledger: LedgerDb,
        probe: TargetProbe,
        verifier: CoverageVerifier,
        *,
        window: timedelta = AUDIT_WINDOW,
    ) -> None:
        self._ledger = ledger
        self._probe = probe
        self._verifier = verifier
        self._window = window
        self._targets = TargetStore(ledger)
        self._series = SeriesStore(ledger)
        self._intervals = IntervalStore(ledger)
        self.counters = AuditCounters()

    def run(
        self, device_id: str, identity: str, policy: RetentionPolicy, now: datetime
    ) -> list[AuditFinding]:
        """One audit step; blocking. A TSDB that cannot be read leaves the ledger untouched."""
        findings = self._check_target(device_id, identity, now)
        if not policy.readable:
            return findings
        retained_from = policy.horizons.late if policy.horizons is not None else None
        for state in self._series.all(identity):
            if _auditable(state):
                findings += self._audit_window(device_id, state, retained_from, now)
        return findings

    def ensure_marker(self, now: datetime) -> bool:
        """Create the marker of a new target, renew it where retention could expire it."""
        fingerprint = self._probe.identify().text()
        stored = self._targets.load() or self._targets.create(fingerprint, now)
        marker = self._probe.marker(stored.ledger_id)
        stale = (
            marker is not None
            and self._probe.renews_marker
            and now - marker.written_at >= timedelta(days=1)
        )
        if marker is not None and marker.fingerprint == fingerprint and not stale:
            return False
        self._probe.write_marker(stored.ledger_id, fingerprint, now)
        return True

    def _check_target(self, device_id: str, identity: str, now: datetime) -> list[AuditFinding]:
        fingerprint = self._probe.identify().text()
        stored = self._targets.load()
        if stored is None:
            self._targets.create(fingerprint, now)
            return []
        marker = self._probe.marker(stored.ledger_id)
        if stored.fingerprint != fingerprint:
            reason = AuditReason.TARGET_CHANGED
        elif marker is None or marker.fingerprint != fingerprint:
            reason = AuditReason.RESTORE_SUSPECTED
        else:
            return []
        demoted = self._intervals.demote_present(reason.value, now)
        self._targets.save_fingerprint(fingerprint)
        log.warning("History target audit: %s, %d interval runs re-evaluated", reason.value, demoted)
        return [self._record(AuditFinding(reason, device_id, identity), {"demoted": demoted}, now)]

    def _audit_window(
        self,
        device_id: str,
        state: SeriesState,
        retained_from: datetime | None,
        now: datetime,
    ) -> list[AuditFinding]:
        identity, object_id = state.identity, state.object_id
        step = timedelta(seconds=max(1.0, state.resolution_seconds))
        series_end = state.earliest + ((state.latest - state.earliest) // step + 1) * step
        cursor = self._cursor(identity, object_id)
        high = cursor if cursor is not None and state.earliest < cursor <= series_end else series_end
        low = max(state.earliest, high - self._window)
        if retained_from is not None:
            low = max(low, retained_from)
        findings: list[AuditFinding] = []
        if low < high:
            try:
                stamps = sorted(
                    self._verifier.present_keys(identity, object_id, low, high),
                )
            except TsdbUnavailable as exc:
                log.warning("History audit of %s skipped: %s", state.metric, exc)
                return []
            times = [key[0] for key in stamps]
            lost = self._lost_cells(identity, object_id, state.earliest, step, low, high, times)
            if lost:
                demoted = self._intervals.demote_present(
                    AuditReason.RECORDS_LOST.value, now, identity=identity, object_id=object_id
                )
                findings.append(
                    self._record(
                        AuditFinding(AuditReason.RECORDS_LOST, device_id, identity, object_id),
                        {"metric": state.metric, "missing_cells": lost, "demoted": demoted},
                        now,
                    )
                )
        done = low <= state.earliest or (retained_from is not None and low <= retained_from)
        self._save_cursor(identity, object_id, None if done else low, now, full=done)
        return findings

    def _lost_cells(
        self,
        identity: str,
        object_id: int,
        anchor: datetime,
        step: timedelta,
        low: datetime,
        high: datetime,
        times: list[datetime],
    ) -> int:
        """PRESENT_NATIVE grid cells in ``[low, high)`` without a single record in the TSDB."""
        lost = 0
        for item in self._intervals.load(identity, object_id):
            if item.state is not CoverageState.PRESENT_NATIVE or item.end <= low or item.start >= high:
                continue
            start, end = max(item.start, low), min(item.end, high)
            first = (start - anchor) // step
            last = (end - timedelta(microseconds=1) - anchor) // step
            for index in range(first, last + 1):
                cell_start = anchor + index * step
                position = bisect_left(times, max(cell_start, low))
                if position >= len(times) or times[position] >= min(cell_start + step, high):
                    lost += 1
        return lost

    def _record(self, finding: AuditFinding, detail: dict[str, object], now: datetime) -> AuditFinding:
        self._series.add_finding(finding.reason.value, finding.identity, finding.object_id, detail, now)
        self.counters.record(finding)
        return finding

    def _cursor(self, identity: str, object_id: int) -> datetime | None:
        with self._ledger.connect() as db:
            row = db.execute(
                "SELECT cursor FROM target_audit WHERE identity = ? AND object_id = ?",
                (identity, object_id),
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row is not None and row[0] else None

    def _save_cursor(
        self, identity: str, object_id: int, cursor: datetime | None, now: datetime, *, full: bool
    ) -> None:
        with self._ledger.connect() as db:
            db.execute(
                "INSERT INTO target_audit (identity, object_id, full_at, incremental_at, cursor) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT (identity, object_id) DO UPDATE SET "
                "full_at = COALESCE(?, full_at), incremental_at = excluded.incremental_at, "
                "cursor = excluded.cursor",
                (
                    identity,
                    object_id,
                    _text(now) if full else None,
                    _text(now),
                    None if cursor is None else _text(cursor),
                    _text(now) if full else None,
                ),
            )


def _auditable(state: SeriesState) -> bool:
    return (
        state.status == "available"
        and state.earliest is not None
        and state.latest is not None
        and state.resolution_seconds is not None
    )
