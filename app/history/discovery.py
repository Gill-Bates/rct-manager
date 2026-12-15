#!/usr/bin/env python3
#
# app/history/discovery.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#
"""Per-series discovery of the native logger history, resumable through the ledger.

Discovery starts at "now" and pages backward by the oldest timestamp of the previous page. It has
no start date and no lookback limit; a run is bounded only by the page budget, and the cursor
persisted after every page lets the next run continue where the last one stopped.
"""

import json
import logging
import sqlite3
import statistics
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise

from gillbates_rct_protocol.timeseries import TimeSeriesPoint

from app.errors import DeviceTimeout, ProtocolError
from app.history.catalog import LoggerSeries
from app.history.ledger import LedgerDb

log = logging.getLogger(__name__)

# One answer per query: the logger points preceding ``before``.
Fetch = Callable[[datetime], Awaitable[Sequence[TimeSeriesPoint]]]

PAGE_BUDGET = 8
# Epoch-zero stamps of an unset device clock: the first year after 1970 is not a record.
UNSET_CLOCK_CUTOFF = datetime(1971, 1, 1, tzinfo=UTC)
EDGE_INTERVAL = timedelta(days=1)
EARLIEST_INTERVAL = timedelta(days=7)
BACKOFF_BASE = timedelta(minutes=1)
BACKOFF_MAX = timedelta(hours=6)
# Protocol errors in a row on a series that never answered before: the object is not supported.
UNSUPPORTED_AFTER = 3

STATUSES = ("available", "empty", "unsupported", "unresponsive")


@dataclass(frozen=True, slots=True)
class SeriesState:
    identity: str
    object_id: int
    metric: str
    family: str
    status: str
    catalog_hash: str
    discovered_at: datetime
    earliest: datetime | None = None
    latest: datetime | None = None
    exhausted: bool = False
    cursor_before: datetime | None = None
    resolution_seconds: float | None = None
    rediscover_at: datetime | None = None
    failures: int = 0
    retry_at: datetime | None = None
    unset_clock_records: int = 0
    rewalk: bool = False
    walk_earliest: datetime | None = None
    walk_latest: datetime | None = None

    @property
    def resolution_status(self) -> str:
        return "measured" if self.resolution_seconds is not None else "unknown"


def _text(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _stamp(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


class SeriesStore:
    """Reads and writes the ``series`` and ``identity_map`` tables of the ledger."""

    def __init__(self, ledger: LedgerDb) -> None:
        self._ledger = ledger

    def get(self, identity: str, object_id: int) -> SeriesState | None:
        with self._ledger.connect() as db:
            row = db.execute(
                "SELECT * FROM series WHERE identity = ? AND object_id = ?",
                (identity, object_id),
            ).fetchone()
        return None if row is None else _state(row)

    def all(self, identity: str) -> list[SeriesState]:
        with self._ledger.connect() as db:
            rows = db.execute(
                "SELECT * FROM series WHERE identity = ? ORDER BY object_id",
                (identity,),
            ).fetchall()
        return [_state(row) for row in rows]

    def save(self, state: SeriesState) -> None:
        with self._ledger.connect() as db:
            db.execute(
                """INSERT OR REPLACE INTO series (
                    identity, object_id, metric, family, status, earliest, latest,
                    exhausted, cursor_before, resolution_seconds, resolution_status,
                    catalog_hash, discovered_at, rediscover_at, failures, retry_at,
                    unset_clock_records, rewalk, walk_earliest, walk_latest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    state.identity,
                    state.object_id,
                    state.metric,
                    state.family,
                    state.status,
                    _text(state.earliest),
                    _text(state.latest),
                    int(state.exhausted),
                    _text(state.cursor_before),
                    state.resolution_seconds,
                    state.resolution_status,
                    state.catalog_hash,
                    _text(state.discovered_at),
                    _text(state.rediscover_at),
                    state.failures,
                    _text(state.retry_at),
                    state.unset_clock_records,
                    int(state.rewalk),
                    _text(state.walk_earliest),
                    _text(state.walk_latest),
                ),
            )

    def record_identity(self, identity: str, device_id: str, now: datetime) -> None:
        """Remember which device name carries an inverter identity."""
        with self._ledger.connect() as db:
            db.execute(
                """INSERT INTO identity_map (identity, device_id, first_seen, last_seen)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (identity, device_id) DO UPDATE SET last_seen = excluded.last_seen""",
                (identity, device_id, _text(now), _text(now)),
            )

    def identities(self, device_id: str) -> list[str]:
        with self._ledger.connect() as db:
            rows = db.execute(
                "SELECT identity FROM identity_map WHERE device_id = ? ORDER BY last_seen DESC",
                (device_id,),
            ).fetchall()
        return [row["identity"] for row in rows]

    def add_finding(
        self,
        kind: str,
        identity: str,
        object_id: int,
        detail: dict[str, object],
        now: datetime,
    ) -> None:
        with self._ledger.connect() as db:
            db.execute(
                """INSERT INTO findings (kind, identity, object_id, detail, created_at, status)
                VALUES (?, ?, ?, ?, ?, 'open')""",
                (kind, identity, object_id, json.dumps(detail, sort_keys=True), _text(now)),
            )


def _state(row: sqlite3.Row) -> SeriesState:
    return SeriesState(
        identity=row["identity"],
        object_id=row["object_id"],
        metric=row["metric"],
        family=row["family"],
        status=row["status"],
        catalog_hash=row["catalog_hash"],
        discovered_at=_stamp(row["discovered_at"]),
        earliest=_stamp(row["earliest"]),
        latest=_stamp(row["latest"]),
        exhausted=bool(row["exhausted"]),
        cursor_before=_stamp(row["cursor_before"]),
        resolution_seconds=row["resolution_seconds"],
        rediscover_at=_stamp(row["rediscover_at"]),
        failures=row["failures"],
        retry_at=_stamp(row["retry_at"]),
        unset_clock_records=row["unset_clock_records"],
        rewalk=bool(row["rewalk"]),
        walk_earliest=_stamp(row["walk_earliest"]),
        walk_latest=_stamp(row["walk_latest"]),
    )


def _backoff(failures: int) -> timedelta:
    return min(BACKOFF_MAX, BACKOFF_BASE * 2 ** max(0, failures - 1))


def _resolution(stamps: list[datetime]) -> float | None:
    unique = sorted(set(stamps))
    gaps = [(b - a).total_seconds() for a, b in pairwise(unique)]
    return statistics.median(gaps) if gaps else None


class SeriesDiscovery:
    """Runs the resumable backward discovery of one logger series."""

    def __init__(self, store: SeriesStore, *, page_budget: int = PAGE_BUDGET) -> None:
        self._store = store
        self._budget = page_budget

    async def run(
        self,
        identity: str,
        series: LoggerSeries,
        fetch: Fetch,
        *,
        now: datetime,
        catalog_hash: str,
    ) -> SeriesState:
        """Advance the discovery by at most the page budget and return the stored state."""
        state = self._store.get(identity, series.object_id)
        if state is None:
            state = SeriesState(
                identity=identity,
                object_id=series.object_id,
                metric=series.name,
                family=series.family.value,
                status="empty",
                catalog_hash=catalog_hash,
                discovered_at=now,
            )
            self._store.save(state)
        elif state.catalog_hash != catalog_hash:
            state = self._begin_rewalk(state, catalog_hash=catalog_hash)
            self._store.save(state)
        if state.retry_at is not None and state.retry_at > now:
            return state
        pages = 0
        if state.exhausted and not state.rewalk:
            if now - state.discovered_at >= EARLIEST_INTERVAL:
                state = self._begin_rewalk(state)
            elif state.rediscover_at is not None and now >= state.rediscover_at:
                state, pages = await self._check_edge(state, fetch, now)
            if state.exhausted and not state.rewalk:
                return state
        return await self._walk(state, fetch, now, pages)

    def _begin_rewalk(
        self, state: SeriesState, *, catalog_hash: str | None = None
    ) -> SeriesState:
        return replace(
            state,
            catalog_hash=catalog_hash or state.catalog_hash,
            exhausted=False,
            rewalk=True,
            cursor_before=None,
            walk_earliest=None,
            walk_latest=None,
        )

    async def _check_edge(
        self, state: SeriesState, fetch: Fetch, now: datetime
    ) -> tuple[SeriesState, int]:
        """Daily look at the newest end; a latest timestamp that moved back is a logger reset."""
        try:
            points = await fetch(now)
        except (DeviceTimeout, ProtocolError) as exc:
            return self._failed(state, exc, now), 1
        newest = max(
            (p.timestamp for p in points if UNSET_CLOCK_CUTOFF <= p.timestamp < now),
            default=None,
        )
        if state.latest is not None and (newest is None or newest < state.latest):
            self._store.add_finding(
                "logger_reset",
                state.identity,
                state.object_id,
                {"stored_latest": _text(state.latest), "found_latest": _text(newest)},
                now,
            )
            state = self._begin_rewalk(state)
        else:
            state = replace(
                state,
                latest=newest if newest is not None else state.latest,
                rediscover_at=now + EDGE_INTERVAL,
                failures=0,
                retry_at=None,
            )
        self._store.save(state)
        return state, 1

    def _failed(self, state: SeriesState, exc: Exception, now: datetime) -> SeriesState:
        failures = state.failures + 1
        status = state.status
        if state.earliest is None and state.walk_earliest is None:
            status = (
                "unsupported"
                if isinstance(exc, ProtocolError) and failures >= UNSUPPORTED_AFTER
                else "unresponsive"
            )
        log.warning(
            "History series %s of %s deferred (failure %d): %s",
            state.metric,
            state.identity,
            failures,
            exc,
        )
        state = replace(
            state,
            status=status,
            failures=failures,
            retry_at=now + _backoff(failures),
        )
        self._store.save(state)
        return state

    async def _walk(
        self, state: SeriesState, fetch: Fetch, now: datetime, pages: int
    ) -> SeriesState:
        while pages < self._budget and not state.exhausted:
            before = state.cursor_before or now
            try:
                points = await fetch(before)
            except (DeviceTimeout, ProtocolError) as exc:
                return self._failed(state, exc, now)
            pages += 1
            valid = [p for p in points if p.timestamp >= UNSET_CLOCK_CUTOFF]
            unset = len(points) - len(valid)
            older = [p.timestamp for p in valid if p.timestamp < before]
            state = replace(
                state,
                failures=0,
                retry_at=None,
                unset_clock_records=state.unset_clock_records + unset,
            )
            if not older:
                state = self._finish(state, now)
            else:
                state = self._advance(state, older)
            self._store.save(state)
        return state

    def _advance(self, state: SeriesState, older: list[datetime]) -> SeriesState:
        low, high = min(older), max(older)
        first_page = state.cursor_before is None
        resolution = _resolution(older) if first_page else None
        update: dict[str, object] = {"cursor_before": low, "status": "available"}
        if resolution is not None:
            update["resolution_seconds"] = resolution
        if state.rewalk:
            update["walk_earliest"] = _lowest(state.walk_earliest, low)
            update["walk_latest"] = _highest(state.walk_latest, high)
        else:
            update["earliest"] = _lowest(state.earliest, low)
            update["latest"] = _highest(state.latest, high)
        return replace(state, **update)

    def _finish(self, state: SeriesState, now: datetime) -> SeriesState:
        if state.rewalk:
            walked_earliest, walked_latest = state.walk_earliest, state.walk_latest
            if (
                state.earliest is not None
                and walked_earliest is not None
                and walked_earliest > state.earliest
            ) or (
                state.latest is not None
                and (walked_latest is None or walked_latest < state.latest)
            ):
                self._store.add_finding(
                    "logger_reset",
                    state.identity,
                    state.object_id,
                    {
                        "stored_earliest": _text(state.earliest),
                        "found_earliest": _text(walked_earliest),
                        "stored_latest": _text(state.latest),
                        "found_latest": _text(walked_latest),
                    },
                    now,
                )
            state = replace(
                state,
                earliest=walked_earliest,
                latest=walked_latest,
                rewalk=False,
                walk_earliest=None,
                walk_latest=None,
            )
        return replace(
            state,
            exhausted=True,
            status="available" if state.earliest is not None else "empty",
            discovered_at=now,
            rediscover_at=now + EDGE_INTERVAL,
        )


def _lowest(current: datetime | None, new: datetime) -> datetime:
    return new if current is None else min(current, new)


def _highest(current: datetime | None, new: datetime) -> datetime:
    return new if current is None else max(current, new)
