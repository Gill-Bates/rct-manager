#!/usr/bin/env python3
#
# app/history/retention.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Effective retention of the history dataset, read from the database, as two candidate horizons."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlencode

from app.export.questdb_admin import (
    Execute,
    history_partitions_sql,
    history_retention_sql,
    ttl_days,
)
from app.history.ledger import LedgerDb

BACKEND_QUESTDB = "questdb"
BACKEND_INFLUX = "influxdb_v2"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FIXED_UNITS = {"HOUR": 3600, "DAY": 86_400}


def parse_time(raw: object) -> datetime:
    """Timestamp of a database reply as an aware UTC datetime."""
    moment = datetime.fromisoformat(str(raw))
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def partition_floor(moment: datetime, unit: str) -> datetime:
    """Start of the QuestDB partition (a name such as ``MONTH``) or shard group (seconds) of ``moment``."""
    moment = moment.astimezone(UTC)
    if unit.isdigit():
        size = int(unit)
        return _EPOCH + timedelta(seconds=(int((moment - _EPOCH).total_seconds()) // size) * size)
    if unit == "YEAR":
        return datetime(moment.year, 1, 1, tzinfo=UTC)
    if unit == "MONTH":
        return datetime(moment.year, moment.month, 1, tzinfo=UTC)
    if unit == "WEEK":
        day = datetime(moment.year, moment.month, moment.day, tzinfo=UTC)
        return day - timedelta(days=day.weekday())
    if unit in _FIXED_UNITS:
        return partition_floor(moment, str(_FIXED_UNITS[unit]))
    raise ValueError(f"unsupported partition unit '{unit}'")


@dataclass(frozen=True, slots=True)
class RawRetention:
    """What the database reports; ``readable`` is False for a foreign or unknown TTL."""

    backend: str
    ttl: timedelta | None  # None: no expiry
    unit: str  # partition name (QuestDB) or shard group seconds (InfluxDB)
    readable: bool
    latest: datetime | None = None
    partition_starts: tuple[datetime, ...] = ()


@dataclass(frozen=True, slots=True)
class Horizons:
    early: datetime
    late: datetime


def compute_horizons(
    backend: str,
    ttl: timedelta,
    unit: str,
    now: datetime,
    latest: datetime | None,
) -> Horizons:
    """Both candidate horizons on partition boundaries; ``early`` is never later than ``late``.

    QuestDB drops a partition ending before ``reference - TTL`` with ``reference`` either
    ``min(wall clock, newest timestamp)`` or the newest timestamp alone. InfluxDB drops whole shard
    groups, so the uncertainty is one shard group duration.
    """
    if backend == BACKEND_INFLUX:
        late = partition_floor(now - ttl, unit)
        return Horizons(late - timedelta(seconds=int(unit)), late)
    newest = latest if latest is not None else now
    early = partition_floor(min(now, newest) - ttl, unit)
    late = partition_floor(newest - ttl, unit)
    return Horizons(min(early, late), max(early, late))


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    backend: str
    target: str
    ttl: timedelta | None
    unit: str
    readable: bool
    horizons: Horizons | None  # None while retention is unlimited or unreadable
    version: str
    latest: datetime | None = None
    partition_starts: tuple[datetime, ...] = ()

    @property
    def unlimited(self) -> bool:
        return self.readable and self.ttl is None


def _model(backend: str) -> str:
    return "influx-shard-group" if backend == BACKEND_INFLUX else "questdb-two-horizon"


def policy_version(backend: str, target: str, ttl: timedelta | None, unit: str, readable: bool) -> str:
    """Hash of backend, target, horizon model and retention values; the volatile clock is excluded."""
    document = {
        "backend": backend,
        "target": target,
        "model": _model(backend),
        "ttl_seconds": None if ttl is None else int(ttl.total_seconds()),
        "unit": unit,
        "readable": readable,
    }
    return hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()[:16]


def evaluate(raw: RawRetention, target: str, now: datetime) -> RetentionPolicy:
    horizons = None
    if raw.readable and raw.ttl is not None:
        horizons = compute_horizons(raw.backend, raw.ttl, raw.unit, now, raw.latest)
    return RetentionPolicy(
        backend=raw.backend,
        target=target,
        ttl=raw.ttl,
        unit=raw.unit,
        readable=raw.readable,
        horizons=horizons,
        version=policy_version(raw.backend, target, raw.ttl, raw.unit, raw.readable),
        latest=raw.latest,
        partition_starts=raw.partition_starts,
    )


class RetentionSource(Protocol):
    """Blocking read of the retention of the history dataset."""

    backend: str
    target: str

    def load(self) -> RawRetention: ...


class QuestDbRetentionSource:
    """``tables()`` for TTL and partitioning, ``table_partitions()`` for the partitions that exist."""

    backend = BACKEND_QUESTDB

    def __init__(self, execute: Execute, table: str) -> None:
        self._execute = execute
        self.target = table

    def load(self) -> RawRetention:
        rows = (
            self._execute(history_retention_sql(self.target)).get("dataset") or []
        )
        if not rows:
            return RawRetention(self.backend, None, "", False)
        value, unit, partition_by = rows[0][:3]
        days = ttl_days(value, unit)
        by = str(partition_by or "NONE").upper()
        try:
            partition_floor(_EPOCH, by)
        except ValueError:
            # Without a partition unit the TTL cannot be mapped onto removable partitions.
            return RawRetention(self.backend, None, by, False)
        if days is None:
            return RawRetention(self.backend, None, by, False)
        parts = (
            self._execute(history_partitions_sql(self.target)).get("dataset") or []
        )
        latest = max((parse_time(row[1]) for row in parts if row[1]), default=None)
        starts = tuple(
            sorted({partition_floor(parse_time(row[0]), by) for row in parts if row[0]})
        )
        return RawRetention(
            self.backend,
            timedelta(days=days) if days > 0 else None,
            by,
            True,
            latest,
            starts,
        )


class InfluxRetentionSource:
    """Bucket retention rule and shard group duration from ``/api/v2/buckets``."""

    backend = BACKEND_INFLUX

    def __init__(self, get: Callable[[str], dict], bucket: str, org: str) -> None:
        self._get = get
        self.target = bucket
        self._org = org

    def load(self) -> RawRetention:
        query = urlencode({"name": self.target, "org": self._org})
        buckets = self._get(f"/api/v2/buckets?{query}").get("buckets") or []
        rules = [rule for bucket in buckets[:1] for rule in bucket.get("retentionRules") or []]
        if not buckets:
            return RawRetention(self.backend, None, "", False)
        if not rules:
            return RawRetention(self.backend, None, "", True)
        every = rules[0].get("everySeconds")
        shard = rules[0].get("shardGroupDurationSeconds")
        if not isinstance(every, int) or not isinstance(shard, int) or shard <= 0:
            return RawRetention(self.backend, None, "", False)
        if every <= 0:
            return RawRetention(self.backend, None, str(shard), True)
        return RawRetention(self.backend, timedelta(seconds=every), str(shard), True)


class RetentionAdapter:
    """Reads the live retention and turns it into a policy with a stable version."""

    def __init__(self, source: RetentionSource) -> None:
        self._source = source

    def current(self, now: datetime) -> RetentionPolicy:
        return evaluate(self._source.load(), self._source.target, now)


class PolicyChange(StrEnum):
    NONE = "none"
    FIRST = "first"
    SHORTENED = "shortened"
    EXTENDED = "extended"
    OTHER = "other"


def _seconds(policy: RetentionPolicy) -> float:
    return float("inf") if policy.ttl is None else policy.ttl.total_seconds()


class PolicyStore:
    """The ledger ``policy`` table: the approved retention and a pending, not yet approved extension."""

    def __init__(self, ledger: LedgerDb) -> None:
        self._ledger = ledger

    def observe(self, policy: RetentionPolicy, now: datetime) -> PolicyChange:
        """Record an evaluation; a longer retention waits for approval, anything else applies at once."""
        if not policy.readable:
            return PolicyChange.NONE  # an unreadable retention never replaces a known one
        stamp = now.astimezone(UTC).isoformat()
        with self._ledger.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT version, retention, status FROM policy "
                "WHERE status IN ('current', 'pending_approval')"
            ).fetchall()
            current = next((row for row in rows if row[2] == "current"), None)
            pending = next((row for row in rows if row[2] == "pending_approval"), None)
            if current is not None and current[0] == policy.version:
                if pending is not None:
                    db.execute("UPDATE policy SET status = 'superseded' WHERE version = ?", (pending[0],))
                return PolicyChange.NONE
            if pending is not None and pending[0] == policy.version:
                return PolicyChange.EXTENDED
            document = json.dumps(_document(policy))
            if current is None:
                change, status = PolicyChange.FIRST, "current"
            elif _seconds(policy) > _seconds_of(current[1]):
                change, status = PolicyChange.EXTENDED, "pending_approval"
            else:
                change = (
                    PolicyChange.SHORTENED
                    if _seconds(policy) < _seconds_of(current[1])
                    else PolicyChange.OTHER
                )
                status = "current"
            if status == "current" and current is not None:
                db.execute("UPDATE policy SET status = 'superseded' WHERE status = 'current'")
            if pending is not None:
                db.execute("UPDATE policy SET status = 'superseded' WHERE status = 'pending_approval'")
            db.execute(
                "INSERT OR REPLACE INTO policy (version, retention, created_at, status, approved_at) "
                "VALUES (?, ?, ?, ?, NULL)",
                (policy.version, document, stamp, status),
            )
        return change

    def pending_extension(self) -> str | None:
        """Version of the extension that waits for the operator, if any."""
        with self._ledger.connect() as db:
            row = db.execute(
                "SELECT version FROM policy WHERE status = 'pending_approval'"
            ).fetchone()
        return None if row is None else str(row[0])

    def approve_extension(self, now: datetime) -> bool:
        """The operator's approval; the pending retention becomes the current one."""
        with self._ledger.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT version FROM policy WHERE status = 'pending_approval'"
            ).fetchone()
            if row is None:
                return False
            db.execute("UPDATE policy SET status = 'superseded' WHERE status = 'current'")
            db.execute(
                "UPDATE policy SET status = 'current', approved_at = ? WHERE version = ?",
                (now.astimezone(UTC).isoformat(), row[0]),
            )
        return True

    def approved_floor(self, policy: RetentionPolicy, now: datetime) -> datetime | None:
        """Late horizon of the retention the operator approved; older data waits while an extension is pending.

        None when nothing waits for approval.
        """
        with self._ledger.connect() as db:
            pending = db.execute(
                "SELECT 1 FROM policy WHERE status = 'pending_approval'"
            ).fetchone()
            row = db.execute(
                "SELECT retention FROM policy WHERE status = 'current'"
            ).fetchone()
        if pending is None or row is None:
            return None
        document = json.loads(row[0])
        ttl_seconds = document["ttl_seconds"]
        if ttl_seconds is None:
            return None
        return compute_horizons(
            policy.backend,
            timedelta(seconds=ttl_seconds),
            document["unit"],
            now,
            policy.latest,
        ).late


def _document(policy: RetentionPolicy) -> dict:
    return {
        "backend": policy.backend,
        "target": policy.target,
        "ttl_seconds": None if policy.ttl is None else int(policy.ttl.total_seconds()),
        "unit": policy.unit,
        "readable": policy.readable,
    }


def _seconds_of(document: str) -> float:
    value = json.loads(document)["ttl_seconds"]
    return float("inf") if value is None else float(value)
