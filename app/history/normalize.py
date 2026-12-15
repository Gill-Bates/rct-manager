#!/usr/bin/env python3
#
# app/history/normalize.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#
"""Native logger records: stable keys, timestamp collisions, finalization and corrections."""

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from gillbates_rct_protocol.timeseries import TimeSeriesPoint

from app.gateway.rct_history import refinement_tolerance
from app.history.catalog import LoggerFamily, LoggerSeries
from app.history.discovery import UNSET_CLOCK_CUTOFF
from app.history.ledger import LedgerDb

SOURCE = "rct_logger"
COLLISION_REASON = "timestamp_collision"
# Fixed settle margins: minute values settle quickly, coarser periods are refined later.
SETTLE_MARGIN_MINUTES = timedelta(hours=1)
SETTLE_MARGIN_OTHER = timedelta(days=1)


class ValueKind(StrEnum):
    ENERGY_PERIOD_TOTAL = "energy_period_total"
    INSTANTANEOUS = "instantaneous"
    MEAN = "mean"
    COUNTER = "counter"
    UNKNOWN = "unknown"


class Interpretation(StrEnum):
    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    DST_AMBIGUOUS = "dst_ambiguous"


class LocalTime(StrEnum):
    OK = "ok"
    AMBIGUOUS = "ambiguous"  # repeated by a clock set back
    MISSING = "missing"  # skipped by a clock set forward


class WriteDecision(StrEnum):
    WRITE = "write"
    SKIP = "skip"
    CONFLICT = "conflict"


# Versioned evidence table; a metric without proof stays unknown. Extend with hardware findings.
VALUE_KIND_TABLE_VERSION = 1
_VALUE_KINDS = {"logger_day_eload_log_ts": ValueKind.ENERGY_PERIOD_TOTAL}


def value_kind_of(metric: str) -> ValueKind:
    return _VALUE_KINDS.get(metric, ValueKind.UNKNOWN)


def settle_margin(family: LoggerFamily) -> timedelta:
    return SETTLE_MARGIN_MINUTES if family is LoggerFamily.MINUTES else SETTLE_MARGIN_OTHER


def local_state(naive: datetime, zone: ZoneInfo) -> LocalTime:
    """Whether wall-clock fields exist once, twice or not at all in ``zone`` (PEP 495)."""
    local = naive.replace(tzinfo=zone)
    first = local.utcoffset()
    second = local.replace(fold=1).utcoffset()
    if first == second:
        return LocalTime.OK
    return LocalTime.AMBIGUOUS if second < first else LocalTime.MISSING


@dataclass(frozen=True, slots=True)
class NativeRecord:
    identity: str
    device_id: str
    metric: str
    object_id: int
    family: LoggerFamily
    raw_timestamp: datetime
    occurrence: int
    value: float
    unit: str
    value_kind: ValueKind
    interpretation: Interpretation
    final: bool
    period_start: datetime | None = None
    period_end: datetime | None = None

    @property
    def key(self) -> tuple[str, int, datetime, int]:
        return (self.identity, self.object_id, self.raw_timestamp, self.occurrence)


@dataclass(frozen=True, slots=True)
class Conflict:
    """All raw points of an unresolved timestamp collision, in wire order."""

    identity: str
    object_id: int
    raw_timestamp: datetime
    wire_values: tuple[float, ...]
    queried_at: datetime


@dataclass(frozen=True, slots=True)
class PageInput:
    identity: str
    device_id: str
    series: LoggerSeries
    zone: ZoneInfo
    queried_at: datetime
    now: datetime
    resolution_seconds: float | None = None
    unit: str = ""


@dataclass(frozen=True, slots=True)
class PageResult:
    records: tuple[NativeRecord, ...]
    conflicts: tuple[Conflict, ...]


def _group(points: Sequence[TimeSeriesPoint]) -> dict[datetime, list[float]]:
    """Valid points per raw timestamp in wire order; unset-clock and non-finite points drop."""
    groups: dict[datetime, list[float]] = {}
    for point in points:
        if point.timestamp >= UNSET_CLOCK_CUTOFF and math.isfinite(point.value):
            groups.setdefault(point.timestamp, []).append(float(point.value))
    return groups


def _day_period(raw: datetime, zone: ZoneInfo) -> tuple[datetime, datetime]:
    first = raw.date()
    start = datetime.combine(first, time.min, tzinfo=zone)
    end = datetime.combine(first + timedelta(days=1), time.min, tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def _end_estimate(
    page: PageInput, raw: datetime, period_end: datetime | None
) -> datetime | None:
    """Latest plausible end of the period; None while the raster is unknown."""
    if period_end is not None:
        return period_end
    if not page.resolution_seconds or page.resolution_seconds <= 0:
        return None
    as_local = raw.replace(tzinfo=page.zone).astimezone(UTC)
    return max(raw, as_local) + timedelta(seconds=page.resolution_seconds)


def normalize_page(
    page: PageInput,
    points: Sequence[TimeSeriesPoint],
    confirm: Sequence[TimeSeriesPoint] | None = None,
) -> PageResult:
    """Turn one logger page into records and unresolved collisions.

    ``confirm`` is a second query of the same page: it settles the wire order of a
    fall-back pair and the "same value twice" condition of finalization.
    """
    again = None if confirm is None else _group(confirm)
    records: list[NativeRecord] = []
    conflicts: list[Conflict] = []
    series = page.series
    for raw, values in sorted(_group(points).items()):
        second = None if again is None else again.get(raw)
        state = local_state(raw.replace(tzinfo=None), page.zone)
        if series.family is LoggerFamily.DAY:
            # Repeated points of one day refine one event; the largest total wins.
            value = max(values)
            interpretation = (
                Interpretation.VERIFIED
                if state is LocalTime.OK
                else Interpretation.DST_AMBIGUOUS
            )
            start, end = _day_period(raw, page.zone)
            confirmed = second is not None and max(second) == value
            resolved = [(0, value, start, end, interpretation, confirmed)]
        elif len(values) == 2 and state is LocalTime.AMBIGUOUS and second == values:
            resolved = [
                (n, value, None, None, Interpretation.DST_AMBIGUOUS, True)
                for n, value in enumerate(values)
            ]
        elif len(set(values)) == 1:
            interpretation = (
                Interpretation.UNVERIFIED
                if state is LocalTime.OK
                else Interpretation.DST_AMBIGUOUS
            )
            confirmed = second == values
            resolved = [(0, values[0], None, None, interpretation, confirmed)]
        else:
            conflicts.append(
                Conflict(
                    page.identity,
                    series.object_id,
                    raw,
                    tuple(values),
                    page.queried_at,
                )
            )
            continue
        for occurrence, value, start, end, interpretation, confirmed in resolved:
            estimate = _end_estimate(page, raw, end)
            final = (
                confirmed
                and estimate is not None
                and estimate < page.now - settle_margin(series.family)
            )
            records.append(
                NativeRecord(
                    identity=page.identity,
                    device_id=page.device_id,
                    metric=series.name,
                    object_id=series.object_id,
                    family=series.family,
                    raw_timestamp=raw,
                    occurrence=occurrence,
                    value=value,
                    unit=page.unit,
                    value_kind=value_kind_of(series.name),
                    interpretation=interpretation,
                    final=final,
                    period_start=start,
                    period_end=end,
                )
            )
    return PageResult(tuple(records), tuple(conflicts))


@dataclass(frozen=True, slots=True)
class Existing:
    """What the History_Dataset already holds under a record key."""

    value: float
    final: bool


def decide_write(
    existing: Existing | None, record: NativeRecord
) -> tuple[WriteDecision, NativeRecord]:
    """Correction rules: open records follow the newest value, final ones only refine.

    The returned record is the one to write; a refinement of a final record stays final.
    """
    if existing is None:
        return WriteDecision.WRITE, record
    if not existing.final:
        changed = record.value != existing.value or record.final
        return (WriteDecision.WRITE if changed else WriteDecision.SKIP), record
    if record.value == existing.value:
        return WriteDecision.SKIP, record
    larger = record.value > existing.value
    if larger and record.value - existing.value <= refinement_tolerance(record.value):
        return WriteDecision.WRITE, replace(record, final=True)
    return WriteDecision.CONFLICT, record


class ConflictStore:
    """The ``conflicts`` table: unresolved collisions, stored without loss."""

    def __init__(self, ledger: LedgerDb) -> None:
        self._ledger = ledger

    def record(self, conflict: Conflict) -> bool:
        """Store a collision once per identical wire content; False for a repeat."""
        raw = conflict.raw_timestamp.isoformat()
        values = json.dumps(list(conflict.wire_values))
        with self._ledger.connect() as db:
            seen = db.execute(
                """SELECT 1 FROM conflicts WHERE identity = ? AND object_id = ?
                AND raw_timestamp = ? AND wire_values = ? AND status = 'open'""",
                (conflict.identity, conflict.object_id, raw, values),
            ).fetchone()
            if seen:
                return False
            db.execute(
                """INSERT INTO conflicts
                (identity, object_id, raw_timestamp, wire_values, queried_at, status)
                VALUES (?, ?, ?, ?, ?, 'open')""",
                (
                    conflict.identity,
                    conflict.object_id,
                    raw,
                    values,
                    conflict.queried_at.isoformat(),
                ),
            )
        return True

    def open_conflicts(self, identity: str | None = None) -> list[Conflict]:
        query = "SELECT * FROM conflicts WHERE status = 'open'"
        args: tuple[str, ...] = ()
        if identity is not None:
            query += " AND identity = ?"
            args = (identity,)
        with self._ledger.connect() as db:
            rows = db.execute(query + " ORDER BY id", args).fetchall()
        return [
            Conflict(
                row["identity"],
                row["object_id"],
                datetime.fromisoformat(row["raw_timestamp"]),
                tuple(json.loads(row["wire_values"])),
                datetime.fromisoformat(row["queried_at"]),
            )
            for row in rows
        ]
