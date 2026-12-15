#!/usr/bin/env python3
#
# app/export/events.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Event export of live telemetry: sink, bounded queue, optional SQLite spool and batch exporter.

Every decoded numeric value becomes one event with its own arrival time. The sink is O(1) and does no
I/O, so the receive path never waits; the queue drops its oldest event on overflow. The spool is only
durable for events whose committing transaction finished (Requirements 11 and 12).
"""

import asyncio
import logging
import math
import sqlite3
import threading
from collections import Counter, deque
from collections.abc import Callable, Iterable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gillbates_rct_protocol.values import ScalarValue

from app.clock import Clock
from app.config import Settings
from app.export.lineprotocol import MAX_LINES_PER_BATCH, event_line
from app.export.pusher import MAX_BACKOFF_SECONDS, PushError, Target, _backoff, measurement_name, write
from app.sqlite_safety import open_hardened_sqlite

log = logging.getLogger(__name__)

QUEUE_CAPACITY = 50_000
SPOOL_LIMIT = 2_000_000
SPOOL_WARN_PERCENT = 80.0
SPOOL_REARM_PERCENT = 70.0
SPOOL_FLUSH_SECONDS = 1.0
SPOOL_FLUSH_EVENTS = 500
EXPORT_BATCH_EVENTS = MAX_LINES_PER_BATCH
EXPORT_BATCH_SECONDS = 5.0
POLL_SECONDS = 0.25
DROP_REASONS = ("overflow", "rejected", "spool_overflow", "shutdown")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SPOOL_SCHEMA = (
    "CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT NOT NULL,"
    " metric TEXT NOT NULL, value REAL NOT NULL, ts_ns INTEGER NOT NULL) STRICT"
)


def epoch_ns(moment: datetime) -> int:
    """Exact integer nanoseconds since the epoch (microsecond resolution of ``datetime``)."""
    return (moment - _EPOCH) // timedelta(microseconds=1) * 1000


def from_epoch_ns(value: int) -> datetime:
    return _EPOCH + timedelta(microseconds=value // 1000)


@dataclass(frozen=True, slots=True)
class TelemetryEvent:
    device_id: str
    metric: str
    value: float
    measured_at: datetime


@dataclass(slots=True)
class EventStats:
    """Counters of the event pipeline; ``spooled`` and the queue are read at scrape time."""

    dropped: Counter[str]
    pushes_ok: int = 0
    pushes_error: int = 0
    exported: int = 0
    spooled: int = 0
    queue: EventQueue | None = None
    held: int = 0
    spool_limit: int = 0
    export_failures: int = 0
    spool_failing: bool = False

    @classmethod
    def new(cls) -> EventStats:
        return cls(dropped=Counter({reason: 0 for reason in DROP_REASONS}))

    @property
    def queue_length(self) -> int:
        return len(self.queue) if self.queue is not None else 0

    @property
    def pending_in_memory(self) -> int:
        return self.queue_length + self.held

    @property
    def export_failing(self) -> bool:
        return self.export_failures > 0

    @property
    def spool_fill_percent(self) -> float:
        return round(100.0 * self.spooled / self.spool_limit, 1) if self.spool_limit else 0.0


class EventQueue:
    """Bounded FIFO that drops its oldest event when full (``drop_oldest``)."""

    def __init__(self, capacity: int = QUEUE_CAPACITY, stats: EventStats | None = None) -> None:
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.capacity = capacity
        self.stats = stats if stats is not None else EventStats.new()
        self.stats.queue = self
        self._items: deque[TelemetryEvent] = deque()

    def __len__(self) -> int:
        return len(self._items)

    def put(self, event: TelemetryEvent) -> None:
        if len(self._items) >= self.capacity:
            self._items.popleft()
            self.stats.dropped["overflow"] += 1
        self._items.append(event)

    def take(self, limit: int) -> list[TelemetryEvent]:
        count = min(limit, len(self._items))
        return [self._items.popleft() for _ in range(count)]

    def restore_front(self, events: Sequence[TelemetryEvent]) -> None:
        """Put events back in front after a failed hand-over; the overflow rule still applies."""
        self._items.extendleft(reversed(events))
        while len(self._items) > self.capacity:
            self._items.popleft()
            self.stats.dropped["overflow"] += 1

    def snapshot(self) -> list[TelemetryEvent]:
        return list(self._items)


class EventSink:
    """``MetricSampleSink`` that appends numeric samples to the queue without awaiting or I/O."""

    def __init__(self, queue: EventQueue, series_name: Callable[[str], str | None]) -> None:
        self._queue = queue
        self._series_name = series_name

    def sample(self, device_id: str, metric_name: str, value: ScalarValue, measured_at: datetime) -> None:
        if isinstance(value, str) or self._series_name(metric_name) is None:
            return
        number = float(value)
        if math.isfinite(number):
            self._queue.put(TelemetryEvent(device_id, metric_name, number, measured_at))


class EventSpool:
    """SQLite buffer of events; an event is durable once the transaction holding it committed."""

    def __init__(self, path: Path, limit: int = SPOOL_LIMIT) -> None:
        self.path = path
        self.limit = limit
        self._lock = threading.Lock()
        with self._connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                db.execute("PRAGMA journal_mode = WAL")
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SPOOL_SCHEMA)
                db.execute("PRAGMA user_version = 1")
                db.commit()
            self._count = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    @contextmanager
    def _connect(self):
        db = open_hardened_sqlite(self.path)
        try:
            db.execute("PRAGMA synchronous = FULL")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @property
    def count(self) -> int:
        return self._count

    def append(self, events: Sequence[TelemetryEvent]) -> int:
        """Commit ``events`` in one transaction; returns how many oldest rows the limit evicted."""
        rows = [(e.device_id, e.metric, e.value, epoch_ns(e.measured_at)) for e in events]
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("INSERT INTO events (device, metric, value, ts_ns) VALUES (?, ?, ?, ?)", rows)
            excess = max(0, self._count + len(rows) - self.limit)
            if excess:
                db.execute(
                    "DELETE FROM events WHERE id IN (SELECT id FROM events ORDER BY id LIMIT ?)", (excess,)
                )
            db.commit()
            self._count += len(rows) - excess
        return excess

    def read(self, limit: int) -> list[tuple[int, TelemetryEvent]]:
        with self._lock, self._connect() as db:
            found = db.execute(
                "SELECT id, device, metric, value, ts_ns FROM events ORDER BY id LIMIT ?", (limit,)
            ).fetchall()
        return [
            (row["id"], TelemetryEvent(row["device"], row["metric"], row["value"], from_epoch_ns(row["ts_ns"])))
            for row in found
        ]

    def delete(self, ids: Iterable[int]) -> None:
        keys = [(i,) for i in ids]
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("DELETE FROM events WHERE id = ?", keys)
            db.commit()
            self._count = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]


class EventExporter:
    """Writes events in batches of at most 500 lines or after at most 5 seconds."""

    def __init__(
        self,
        settings_provider: Callable[[], Settings],
        queue: EventQueue,
        series_name: Callable[[str], str | None],
        clock: Clock,
        *,
        spool: EventSpool | None = None,
        sender: Callable[[Target, str], None] = write,
    ) -> None:
        self._settings = settings_provider
        self._queue = queue
        self._stats = queue.stats
        self._series_name = series_name
        self._clock = clock
        self._spool = spool
        self._sender = sender
        self._held: list[TelemetryEvent] = []
        self._held_ids: list[int] = []
        self._failures = 0
        self._waiting_since: float | None = None
        self._spool_failures = 0
        self._tasks: list[asyncio.Task] = []
        self._spool_task: asyncio.Task | None = None
        self._export_task: asyncio.Task | None = None
        self.recovered_callbacks: list[Callable[[], None]] = []
        self._spool_warned = False
        self._overflow_warned = False
        if spool is not None:
            self._stats.spooled = spool.count
            self._stats.spool_limit = spool.limit

    def _build_body(self, events: Sequence[TelemetryEvent]) -> str:
        settings = self._settings()
        measurement = measurement_name(settings)
        lines = []
        for event in events:
            series = self._series_name(event.metric)
            if series is not None:
                lines.append(event_line(measurement, event.device_id, series, event.value, epoch_ns(event.measured_at)))
        return "\n".join(lines) + "\n" if lines else ""

    async def _load_batch(self) -> None:
        if self._held:
            return
        if self._spool is not None:
            rows = await asyncio.to_thread(self._spool.read, EXPORT_BATCH_EVENTS)
            self._held_ids = [row_id for row_id, _ in rows]
            self._held = [event for _, event in rows]
        else:
            self._held = self._queue.take(EXPORT_BATCH_EVENTS)
        self._stats.held = len(self._held) if self._spool is None else 0

    async def _confirm(self, *, exported: bool) -> None:
        count = len(self._held)
        if self._spool is not None and self._held_ids:
            await asyncio.to_thread(self._spool.delete, self._held_ids)
            self._stats.spooled = self._spool.count
        if exported:
            self._stats.exported += count
        self._held, self._held_ids, self._stats.held = [], [], 0

    async def cycle(self) -> float:
        """Send one batch when due; returns the delay until the next cycle."""
        interval = float(self._settings().metrics_export_interval_seconds)
        pending = self._spool.count if self._spool is not None else len(self._held) + len(self._queue)
        if pending == 0:
            self._waiting_since = None
            return POLL_SECONDS
        now = self._clock.monotonic()
        if self._waiting_since is None:
            self._waiting_since = now
        if pending < EXPORT_BATCH_EVENTS and now - self._waiting_since < EXPORT_BATCH_SECONDS and not self._held:
            return POLL_SECONDS
        try:
            await self._load_batch()
            if not self._held:
                return POLL_SECONDS
            body = self._build_body(self._held)
            if body:
                await asyncio.to_thread(self._sender, Target.from_settings(self._settings()), body)
        except PushError as exc:
            self._stats.pushes_error += 1
            if exc.retryable or getattr(exc, "auth", False):
                self._failures += 1
                self._stats.export_failures = self._failures
                if self._failures & (self._failures - 1) == 0:
                    log.warning("Event export failed (attempt %d): %s", self._failures, exc)
                if getattr(exc, "auth", False):
                    return MAX_BACKOFF_SECONDS
                return _backoff(interval, self._failures)
            log.warning("Event export rejected a batch of %d event(s): %s", len(self._held), exc)
            self._stats.dropped["rejected"] += len(self._held)
            self._waiting_since = None
            await self._confirm(exported=False)
            return POLL_SECONDS
        except Exception:
            log.exception("Event export failed unexpectedly")
            self._stats.pushes_error += 1
            self._failures += 1
            self._stats.export_failures = self._failures
            return _backoff(interval, self._failures)
        if self._failures:
            log.info("Event export recovered after %d failed attempt(s)", self._failures)
            for callback in self.recovered_callbacks:
                try:
                    callback()
                except Exception:
                    log.exception("Event export recovery callback failed")
        self._failures = 0
        self._stats.export_failures = 0
        self._stats.pushes_ok += 1
        await self._confirm(exported=True)
        self._waiting_since = None
        return 0.0 if len(self._queue) + (self._spool.count if self._spool else 0) >= EXPORT_BATCH_EVENTS else POLL_SECONDS

    async def flush_to_spool(self) -> None:
        """Move the whole queue into the spool, one committed transaction per 500 events."""
        if self._spool is None:
            return
        while True:
            batch = self._queue.take(SPOOL_FLUSH_EVENTS)
            if not batch:
                return
            try:
                evicted = await asyncio.to_thread(self._spool.append, batch)
            except Exception:
                self._queue.restore_front(batch)
                self._spool_failures += 1
                self._stats.spool_failing = True
                if self._spool_failures & (self._spool_failures - 1) == 0:
                    log.exception("Event spool write failed (attempt %d)", self._spool_failures)
                raise
            self._spool_failures = 0
            self._stats.spool_failing = False
            self._stats.spooled = self._spool.count
            if evicted:
                self._stats.dropped["spool_overflow"] += evicted
            self._warn_capacity(evicted)

    def _warn_capacity(self, evicted: int) -> None:
        """Log once per crossing of 80 % fill and once per overflow episode; both re-arm below 70 %."""
        fill = self._stats.spool_fill_percent
        if fill < SPOOL_REARM_PERCENT:
            self._spool_warned = self._overflow_warned = False
        if evicted and not self._overflow_warned:
            self._overflow_warned = True
            log.warning("Event spool is full (%d events): the oldest events are dropped", self._stats.spool_limit)
        elif fill >= SPOOL_WARN_PERCENT and not self._spool_warned:
            self._spool_warned = True
            log.warning("Event spool is %.0f %% full (%d of %d events)", fill, self._stats.spooled, self._stats.spool_limit)

    async def _spool_loop(self) -> None:
        last = self._clock.monotonic()
        while True:
            await self._clock.sleep(POLL_SECONDS)
            now = self._clock.monotonic()
            if len(self._queue) >= SPOOL_FLUSH_EVENTS or now - last >= SPOOL_FLUSH_SECONDS:
                last = now
                try:
                    await self.flush_to_spool()
                except (OSError, sqlite3.Error):
                    await self._clock.sleep(SPOOL_FLUSH_SECONDS)

    async def _export_loop(self) -> None:
        while True:
            await self._clock.sleep(await self.cycle())

    def start_spool(self) -> None:
        """Start only the spool writer (queue -> SQLite); idempotent, a no-op without a spool."""
        if self._spool is None or self._spool_task is not None:
            return
        self._spool_task = asyncio.create_task(self._spool_loop())
        self._tasks.append(self._spool_task)

    def start(self) -> list[asyncio.Task]:
        """Start the export task and, with a spool, the spool task; a second call is a no-op."""
        if self._export_task is not None:
            return list(self._tasks)
        self.start_spool()
        self._export_task = asyncio.create_task(self._export_loop())
        self._tasks.append(self._export_task)
        log.info("Event export enabled%s", " with spool" if self._spool is not None else "")
        return list(self._tasks)

    async def stop(self, grace: float) -> None:
        """Stop the tasks, then flush the queue into the spool within ``grace`` seconds."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._spool_task = None
        self._export_task = None
        if self._spool is not None:
            try:
                await asyncio.wait_for(self.flush_to_spool(), timeout=max(grace, 0.0))
            except (TimeoutError, OSError, sqlite3.Error):
                log.warning("Event queue could not be flushed to the spool completely")
        lost = len(self._queue)
        if lost:
            self._stats.dropped["shutdown"] += lost
            log.info("%d queued event(s) were not exported before shutdown", lost)


def spool_path(settings: Settings) -> Path:
    return settings.history_ledger_db_path.with_name("rct-events.db")


__all__ = [
    "EventExporter",
    "EventQueue",
    "EventSink",
    "EventSpool",
    "EventStats",
    "TelemetryEvent",
    "epoch_ns",
    "spool_path",
]
