#!/usr/bin/env python3
#
# app/history/engine.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#
"""History sync engine: discovery, plan, fetch, normalize, write, verify, ledger update."""

import asyncio
import logging
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from gillbates_rct_protocol.timeseries import TimeSeriesPoint

from app.errors import DeviceApiError, DeviceTimeout, ProtocolError
from app.export.pusher import PushError
from app.history.auditor import AuditCounters, CoverageAuditor
from app.history.catalog import HistoryCatalog, LoggerSeries
from app.history.consistency import ConsistencyChecker
from app.history.coverage import (
    REASON_COLLISION,
    CoverageState,
    Interval,
    IntervalStore,
    can_transition,
    merge,
)
from app.history.discovery import (
    PAGE_BUDGET,
    UNSET_CLOCK_CUTOFF,
    SeriesDiscovery,
    SeriesState,
    SeriesStore,
)
from app.history.ledger import LedgerDb
from app.history.normalize import (
    ConflictStore,
    NativeRecord,
    PageInput,
    PageResult,
    normalize_page,
    settle_margin,
)
from app.history.planner import (
    REASON_EXTENSION_PENDING,
    GapPlanner,
    SourceRange,
    missing_ranges,
    writable_records,
)
from app.history.retention import PolicyStore, RetentionAdapter, RetentionPolicy
from app.history.verifier import CoverageVerifier, TsdbUnavailable
from app.history.writer import HistoryWriter

log = logging.getLogger(__name__)

S = CoverageState

WINDOW_CELLS = 20_000
REASON_ABSENT_AT_SOURCE = "absent_at_source"

STATUS_OK = "ok"
STATUS_IDENTITY_MISMATCH = "identity_mismatch"
STATUS_BUSY = "busy"
STATUS_UNREACHABLE = "unreachable"
STATUS_TSDB_UNAVAILABLE = "tsdb_unavailable"

_READ_ONLY = re.compile(r"^\s*select\b", re.IGNORECASE)
_NO_WRITE = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|refresh|rename|copy)\b|\bview\b",
    re.IGNORECASE,
)

Execute = Callable[[str], dict]
Blocking = Callable[..., Awaitable[Any]]


def read_only(execute: Execute) -> Execute:
    """Wrap a SQL executor so it passes SELECT statements only (Property 32)."""

    def run(sql: str) -> dict:
        if not _READ_ONLY.match(sql) or _NO_WRITE.search(sql):
            raise ValueError("history reads allow SELECT statements only")
        return execute(sql)

    return run


class DeviceBusy(Exception):
    """Another request waits in the device queue; the run ends and resumes later."""


class HistorySource(Protocol):
    """The device side of a sync run; in the application this is the RctGateway."""

    async def history_identity(self, device_id: str) -> str: ...

    async def query_history_series(
        self, device_id: str, name: str, before: datetime
    ) -> Sequence[TimeSeriesPoint]: ...

    def history_idle(self, device_id: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class RunReport:
    device_id: str
    status: str
    identity: str | None = None
    pages: int = 0
    written: int = 0
    series: int = 0


@dataclass(slots=True)
class _Grid:
    anchor: datetime
    step: timedelta

    def index(self, moment: datetime) -> int:
        return (moment - self.anchor) // self.step

    def start(self, index: int) -> datetime:
        return self.anchor + index * self.step

    def cell(self, index: int, state: S, reason: str | None, version: str) -> Interval:
        start = self.start(index)
        return Interval(start, start + self.step, state, reason, version)


@dataclass(slots=True)
class _Run:
    device_id: str
    identity: str
    series: LoggerSeries
    state: SeriesState
    grid: _Grid
    policy: RetentionPolicy
    zone: ZoneInfo
    now: datetime
    approved: bool
    pages: int = 0
    written: int = 0


class OpenRecordStore:
    """Records written non-final; they are fetched again once their period settled."""

    def __init__(self, ledger: LedgerDb) -> None:
        self._ledger = ledger

    def add(self, records: Sequence[NativeRecord], now: datetime) -> None:
        if not records:
            return
        with self._ledger.connect() as db:
            db.executemany(
                "INSERT INTO records_open (identity, object_id, timestamp, occurrence, value, "
                "observations, last_seen) VALUES (?, ?, ?, ?, ?, 1, ?) "
                "ON CONFLICT (identity, object_id, timestamp, occurrence) DO UPDATE SET "
                "value = excluded.value, observations = observations + 1, last_seen = excluded.last_seen",
                [
                    (
                        r.identity,
                        r.object_id,
                        r.raw_timestamp.astimezone(UTC).isoformat(),
                        r.occurrence,
                        r.value,
                        now.astimezone(UTC).isoformat(),
                    )
                    for r in records
                ],
            )

    def remove(self, records: Sequence[NativeRecord]) -> None:
        if not records:
            return
        with self._ledger.connect() as db:
            db.executemany(
                "DELETE FROM records_open WHERE identity = ? AND object_id = ? "
                "AND timestamp = ? AND occurrence = ?",
                [
                    (r.identity, r.object_id, r.raw_timestamp.astimezone(UTC).isoformat(), r.occurrence)
                    for r in records
                ],
            )

    def due(self, identity: str, object_id: int, until: datetime) -> list[datetime]:
        """Timestamps of open records before ``until``."""
        with self._ledger.connect() as db:
            rows = db.execute(
                "SELECT timestamp FROM records_open WHERE identity = ? AND object_id = ? "
                "ORDER BY timestamp",
                (identity, object_id),
            ).fetchall()
        stamps = [datetime.fromisoformat(row[0]) for row in rows]
        return [stamp for stamp in stamps if stamp < until]


def _terminal(item: Interval, version: str) -> bool:
    if item.state in (S.PRESENT_NATIVE, S.PRESENT_ROLLUP, S.UNRECOVERABLE):
        return True
    return (
        item.state is S.EXPIRED
        and item.reason != REASON_EXTENSION_PENDING
        and item.policy_version == version
    )


def _settled(stored: Sequence[Interval], start: datetime, end: datetime, version: str) -> bool:
    """True when stored intervals cover ``[start, end)`` without a gap and all are terminal."""
    position = start
    for item in sorted(stored, key=lambda i: i.start):
        if item.end <= start or item.start >= end:
            continue
        if item.start > position or not _terminal(item, version):
            return False
        position = max(position, item.end)
    return position >= end


def _guard(old: Sequence[Interval], new: Interval, approved: bool) -> list[Interval]:
    """``new`` laid over ``old``; a move the state diagram forbids keeps the old state."""
    pieces: list[Interval] = []
    cursor = new.start
    for item in sorted(old, key=lambda i: i.start):
        if item.end <= new.start or item.start >= new.end:
            continue
        if item.start > cursor:
            pieces.append(replace(new, start=cursor, end=item.start))
        start, end = max(item.start, new.start), min(item.end, new.end)
        if can_transition(item.state, new.state, extension_approved=approved):
            pieces.append(replace(new, start=start, end=end))
        else:
            pieces.append(replace(item, start=start, end=end))
        cursor = end
    if cursor < new.end:
        pieces.append(replace(new, start=cursor))
    return merge(pieces)


class HistorySyncEngine:
    """Runs one device through discovery, planning, fetching, writing and verification."""

    def __init__(
        self,
        *,
        source: HistorySource,
        ledger: LedgerDb,
        catalog: HistoryCatalog,
        retention: RetentionAdapter,
        verifier: CoverageVerifier,
        writer: HistoryWriter,
        timezone: Callable[[], str],
        now: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
        page_pause: float = 1.0,
        page_budget: int = PAGE_BUDGET,
        blocking: Blocking = asyncio.to_thread,
        auditor: CoverageAuditor | None = None,
        consistency: ConsistencyChecker | None = None,
    ) -> None:
        self._source = source
        self._auditor = auditor
        self._consistency = consistency
        self._catalog = catalog
        self._retention = retention
        self._verifier = verifier
        self._writer = writer
        self._timezone = timezone
        self._now = now
        self._sleep = sleep
        self._pause = page_pause
        self._budget = page_budget
        self._blocking = blocking
        self._series = SeriesStore(ledger)
        self._intervals = IntervalStore(ledger)
        self._policies = PolicyStore(ledger)
        self._conflicts = ConflictStore(ledger)
        self._open = OpenRecordStore(ledger)
        self._discovery = SeriesDiscovery(self._series, page_budget=page_budget)
        self._planner = GapPlanner()
        self._schema_ready = False
        self._statuses: dict[str, str] = {}
        self._sent_in_run = 0
        self._writes: Counter[tuple[str, str]] = Counter()

    @property
    def audit_counters(self) -> AuditCounters | None:
        return self._auditor.counters if self._auditor is not None else None

    def write_counts(self) -> dict[tuple[str, str], int]:
        """Records written per (device, result ok|error|unverified)."""
        return dict(self._writes)

    def status(self, device_id: str) -> str | None:
        """Outcome of the last run of a device, e.g. ``identity_mismatch``."""
        return self._statuses.get(device_id)

    def accept_identity(self, device_id: str, identity: str) -> None:
        """Operator decision that a replaced inverter keeps the device (resumes sync)."""
        self._series.record_identity(identity, device_id, self._now())
        self._statuses.pop(device_id, None)

    def approve_extension(self) -> bool:
        return self._policies.approve_extension(self._now())

    async def change_token(self) -> tuple[str, str] | None:
        """Catalog hash and policy version; a change asks for a new run."""
        try:
            policy = await self._blocking(self._retention.current, self._now())
        except (PushError, OSError, ValueError, KeyError):
            return None
        return self._catalog.catalog_hash(), policy.version

    async def run_once(self, device_id: str) -> RunReport:
        report = await self._run(device_id)
        self._statuses[device_id] = report.status
        return report

    async def _run(self, device_id: str) -> RunReport:
        now = self._now()
        self._sent_in_run = 0
        try:
            identity = await self._source.history_identity(device_id)
        except DeviceApiError as exc:
            log.info("History sync of %s waits: %s", device_id, exc)
            return RunReport(device_id, STATUS_UNREACHABLE)
        known = self._series.identities(device_id)
        if known and identity not in known:
            self._series.add_finding("identity_mismatch", identity, 0, {"device": device_id}, now)
            log.warning("History sync of %s stopped: serial number differs from the stored one", device_id)
            return RunReport(device_id, STATUS_IDENTITY_MISMATCH, identity)
        self._series.record_identity(identity, device_id, now)
        try:
            policy = await self._blocking(self._retention.current, now)
            if not self._schema_ready:
                await self._blocking(self._writer.ensure_schema)
                self._schema_ready = True
        except (PushError, OSError, ValueError, KeyError) as exc:
            log.warning("History sync of %s waits for the TSDB: %s", device_id, exc)
            return RunReport(device_id, STATUS_TSDB_UNAVAILABLE, identity)
        self._policies.observe(policy, now)
        await self._audit(device_id, identity, policy, now)
        floor = self._policies.approved_floor(policy, now)
        zone = _zone(self._timezone())
        catalog_hash = self._catalog.catalog_hash()
        status = STATUS_OK
        pages = written = count = 0
        try:
            for series in self._catalog.series():
                state = await self._discovery.run(
                    identity,
                    series,
                    self._fetcher(device_id, series.name),
                    now=now,
                    catalog_hash=catalog_hash,
                )
                count += 1
                if not _plannable(state):
                    continue
                run = _Run(
                    device_id,
                    identity,
                    series,
                    state,
                    _Grid(state.earliest, timedelta(seconds=max(1.0, state.resolution_seconds))),
                    policy,
                    zone,
                    now,
                    floor is None,
                )
                if not await self._sync_series(run, floor):
                    status = STATUS_TSDB_UNAVAILABLE
                    break
                pages += run.pages
                written += run.written
        except DeviceBusy:
            status = STATUS_BUSY
        except (DeviceTimeout, ProtocolError) as exc:
            log.warning("History sync of %s deferred: %s", device_id, exc)
            status = STATUS_UNREACHABLE
        except DeviceApiError as exc:
            log.info("History sync of %s lost its session: %s", device_id, exc)
            status = STATUS_UNREACHABLE
        await self._check_consistency(identity, now)
        return RunReport(device_id, status, identity, pages, written, count)

    async def _audit(
        self, device_id: str, identity: str, policy: RetentionPolicy, now: datetime
    ) -> None:
        """TSDB-only audit before any logger query, then the marker of a new target."""
        if self._auditor is None:
            return
        try:
            await self._blocking(self._auditor.run, device_id, identity, policy, now)
            await self._blocking(self._auditor.ensure_marker, now)
        except (PushError, OSError, ValueError, KeyError) as exc:
            log.warning("History audit of %s skipped: %s", device_id, exc)

    async def _check_consistency(self, identity: str, now: datetime) -> None:
        if self._consistency is None:
            return
        try:
            await self._blocking(self._consistency.run, identity, now)
        except (PushError, OSError, ValueError, KeyError) as exc:
            log.warning("History consistency check skipped: %s", exc)

    def _fetcher(self, device_id: str, name: str) -> Callable[[datetime], Awaitable[Sequence[TimeSeriesPoint]]]:
        async def fetch(before: datetime) -> Sequence[TimeSeriesPoint]:
            if not self._source.history_idle(device_id):
                raise DeviceBusy
            if self._sent_in_run:
                await self._sleep(self._pause)
            self._sent_in_run += 1
            return await self._source.query_history_series(device_id, name, before)

        return fetch

    async def _sync_series(self, run: _Run, floor: datetime | None) -> bool:
        state, grid = run.state, run.grid
        source = SourceRange(state.earliest, state.latest, grid.step)
        version = run.policy.version
        end_cell = grid.index(state.latest)
        series_end = grid.start(end_cell + 1)
        if not await self._refinalize(run):
            return False
        window_end = series_end
        while window_end > state.earliest:
            window_start = max(state.earliest, window_end - WINDOW_CELLS * grid.step)
            stored = self._intervals.load(run.identity, run.series.object_id)
            if not _settled(stored, window_start, window_end, version) and not await self._plan(
                run, source, window_start, window_end, floor
            ):
                return False
            for start, end in missing_ranges(
                self._intervals.load(run.identity, run.series.object_id)
            ):
                if end <= window_start or start >= window_end:
                    continue
                if not await self._fetch_range(run, max(start, window_start), min(end, window_end)):
                    return False
            window_end = window_start
        return True

    async def _plan(
        self,
        run: _Run,
        source: SourceRange,
        start: datetime,
        end: datetime,
        floor: datetime | None,
    ) -> bool:
        identity, object_id = run.identity, run.series.object_id
        try:
            present = await self._blocking(
                self._verifier.present_keys, identity, object_id, start, end
            )
            stamps: list[datetime] | None = [key[0] for key in present]
        except TsdbUnavailable:
            stamps = None
        planned = self._planner.plan(
            source,
            start,
            end,
            stamps,
            run.policy,
            run.now,
            approved_floor=floor,
        )
        self._apply(run, planned)
        return stamps is not None

    def _apply(self, run: _Run, intervals: Sequence[Interval]) -> None:
        identity, object_id = run.identity, run.series.object_id
        old = self._intervals.load(identity, object_id)
        for item in intervals:
            self._intervals.replace_span(
                identity, object_id, item.start, item.end, _guard(old, item, run.approved), run.now
            )

    def _missing_cells(self, run: _Run, start: datetime, end: datetime) -> list[int]:
        cells: list[int] = []
        for item in self._intervals.load(run.identity, run.series.object_id):
            if item.state is not S.MISSING or item.end <= start or item.start >= end:
                continue
            first = max(run.grid.index(item.start), run.grid.index(start))
            last = min(run.grid.index(item.end - timedelta(microseconds=1)), run.grid.index(end - timedelta(microseconds=1)))
            cells.extend(range(first, last + 1))
        return cells

    async def _refinalize(self, run: _Run) -> bool:
        margin = settle_margin(run.series.family) + run.grid.step
        due = self._open.due(run.identity, run.series.object_id, run.now - margin)
        if not due:
            return True
        return await self._fetch_range(run, min(due), max(due) + timedelta(seconds=1))

    async def _fetch_range(self, run: _Run, start: datetime, end: datetime) -> bool:
        """Page backwards over ``[start, end)``; False when the TSDB stopped the run."""
        before = end
        while run.pages < self._budget:
            fetch = self._fetcher(run.device_id, run.series.name)
            points = [p for p in await fetch(before) if p.timestamp < before]
            run.pages += 1
            valid = [p for p in points if p.timestamp >= UNSET_CLOCK_CUTOFF]
            if not valid:
                self._resolve_cells(run, start, before, set(), set())
                return True
            low = min(p.timestamp for p in valid)
            confirm = None
            if low < run.now - settle_margin(run.series.family):
                confirm = [p for p in await fetch(before) if p.timestamp < before]
            page = PageInput(
                run.identity,
                run.device_id,
                run.series,
                run.zone,
                run.now,
                run.now,
                run.state.resolution_seconds,
            )
            result = normalize_page(page, points, confirm)
            if not await self._store_page(run, result, low, before):
                return False
            if low <= start:
                return True
            before = low
        return True

    def _resolve_cells(
        self,
        run: _Run,
        start: datetime,
        end: datetime,
        record_cells: set[int],
        collision_cells: set[int],
    ) -> list[int]:
        """Settle MISSING cells of an answered range; returns the cells that await a write."""
        version = run.policy.version
        pending: list[int] = []
        items: list[Interval] = []
        for index in self._missing_cells(run, start, end):
            if index in collision_cells:
                items.append(run.grid.cell(index, S.UNKNOWN, REASON_COLLISION, version))
            elif index in record_cells:
                items.append(run.grid.cell(index, S.PENDING, None, version))
                pending.append(index)
            else:
                items.append(run.grid.cell(index, S.UNRECOVERABLE, REASON_ABSENT_AT_SOURCE, version))
        self._apply(run, merge(items))
        return pending

    async def _store_page(self, run: _Run, result: PageResult, low: datetime, before: datetime) -> bool:
        identity, object_id = run.identity, run.series.object_id
        grid = run.grid
        for conflict in result.conflicts:
            self._conflicts.record(conflict)
        records = writable_records(result.records, run.policy)
        plan_write: tuple[NativeRecord, ...] = ()
        if records:
            lo = min(r.raw_timestamp for r in records)
            hi = max(r.raw_timestamp for r in records) + timedelta(seconds=1)
            try:
                plan = await self._blocking(self._verifier.select_writes, records, lo, hi)
            except TsdbUnavailable:
                return False
            plan_write = plan.write
            for record in plan.conflicts:
                self._series.add_finding(
                    "final_conflict",
                    identity,
                    object_id,
                    {"timestamp": record.raw_timestamp.isoformat(), "value": record.value},
                    run.now,
                )
        record_cells = {grid.index(r.raw_timestamp) for r in records}
        collision_cells = {grid.index(c.raw_timestamp) for c in result.conflicts}
        pending = self._resolve_cells(run, low, before, record_cells, collision_cells)
        version = run.policy.version
        affected = set(pending) | {grid.index(r.raw_timestamp) for r in plan_write}
        state, reason = S.PRESENT_NATIVE, None
        if plan_write:
            try:
                await self._blocking(self._writer.write, plan_write, run.now)
            except (PushError, OSError, ValueError) as exc:
                log.warning("History write of %s failed: %s", run.series.name, exc)
                self._writes[(run.device_id, "error")] += len(plan_write)
                self._apply(run, [grid.cell(i, S.MISSING, None, version) for i in pending])
                return False
            run.written += len(plan_write)
            span = Interval(
                grid.start(min(affected)), grid.start(max(affected) + 1), S.PENDING, None, version
            )
            verified = await self._blocking(
                self._verifier.verify_after_write,
                identity,
                object_id,
                span,
                [(r.raw_timestamp, r.occurrence) for r in plan_write],
            )
            state, reason = verified.state, verified.reason
            outcome = "ok" if state is S.PRESENT_NATIVE else "unverified"
            self._writes[(run.device_id, outcome)] += len(plan_write)
        if pending:
            self._apply(run, merge([grid.cell(i, state, reason, version) for i in pending]))
        if state is not S.PRESENT_NATIVE:
            return False
        self._open.add([r for r in plan_write if not r.final], run.now)
        self._open.remove([r for r in records if r.final])
        return True


def _plannable(state: SeriesState) -> bool:
    return (
        state.status == "available"
        and state.exhausted
        and state.earliest is not None
        and state.latest is not None
        and state.resolution_seconds is not None
    )


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return ZoneInfo("UTC")
