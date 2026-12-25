#!/usr/bin/env python3
#
# app/export/pusher.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Periodic push of the Prometheus samples as line protocol; failures never reach the API."""

import asyncio
import logging
import sqlite3
from itertools import islice
from threading import Event
from time import monotonic

import httpx2
from gillbates_influxdb_client import (
    NO_RETRY,
    InfluxDBAuthError,
    InfluxDBClient,
    InfluxDBConfig,
    InfluxDBError,
    InfluxDBUnavailableError,
    InfluxDBWriteError,
    WritePrecision,
)
from gillbates_questdb_client import (
    QuestDBConfig,
    QuestDBError,
    QuestDBQueryError,
    QuestDBWriteError,
    RaisingQuestDBClient,
    format_exception,
    is_permanent_failure,
)
from gillbates_sqlite_toolkit import SqliteToolkitError
from gillbates_tsdb_sqlite import RecordStats, TsdbError

from app.core.clock import Clock
from app.core.config import DbType, Settings
from app.export.buffer import REPLAY_RECORDS, MetricsBuffer, MetricsBufferError
from app.export.internal import MAX_CAPTURE_SAMPLES, InternalMetricsStore
from app.export.lineprotocol import batches, build_lines
from app.export.questdb_admin import MAX_STATEMENT_BYTES, QuestDbProvisioner
from app.observability.exporter import MetricsExporter
from app.observability.stats import ServiceCounters

log = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 10.0
MAX_BACKOFF_SECONDS = 300.0
# How often the QuestDB rollup health is re-checked once its schema is provisioned, so a view that
# regresses to invalid or stops refreshing is noticed while the shortened raw TTL is still active.
PROVISION_RECHECK_SECONDS = 300.0
_RESPONSE_LIMIT = 1_048_576  # bounded read of QuestDB /exec JSON replies
REPLAY_SECONDS = 10.0


def _backoff(interval: float, failures: int) -> float:
    """Delay after ``failures`` consecutive failures: doubling from ``interval``, capped."""
    return min(interval * 2 ** min(failures, 8), max(interval, MAX_BACKOFF_SECONDS))


class PushError(Exception):
    def __init__(self, message: str, *, retryable: bool = True, payload_rejected: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.payload_rejected = payload_rejected


def influxdb_config(settings: Settings) -> InfluxDBConfig:
    endpoint = settings.export_endpoint()
    if endpoint is None:
        raise ValueError("export is disabled")
    return InfluxDBConfig(
        host=endpoint.host,
        port=endpoint.port,
        https=endpoint.tls,
        token=settings.influxdb_token.get_secret_value() if settings.influxdb_token else "",
        organization=settings.influxdb_organization,
        bucket=settings.influxdb_bucket,
        verify_certificate=settings.influxdb_verify_tls,
        # Settings already enforces the application's explicit HTTP/TLS policy.
        allow_insecure=settings.influxdb_allow_plaintext_credentials or not settings.influxdb_verify_tls,
        timeout=HTTP_TIMEOUT_SECONDS,
    )


def to_push_error(exc: QuestDBError | httpx2.HTTPError) -> PushError:
    """Map a questdb client failure onto the exporter's retry decision.

    Only what a later attempt can fix is retryable: transport errors, HTTP 408, 429 and 5xx.
    Rejected SQL, size limits, credentials and other 4xx do not change on repetition, and neither
    does a redirect, which the client never follows and which points at a misconfigured endpoint.
    """
    if isinstance(exc, QuestDBWriteError):
        retryable = exc.status_code == 408 or exc.transient
    elif isinstance(exc, httpx2.HTTPStatusError):
        status = exc.response.status_code
        retryable = status in (408, 429) or status >= 500
    else:
        retryable = not (is_permanent_failure(exc) or isinstance(exc, QuestDBQueryError))
    return PushError(format_exception(exc), retryable=retryable)


def questdb_client(settings: Settings) -> RaisingQuestDBClient:
    endpoint = settings.export_endpoint()
    if endpoint is None:
        raise ValueError("export is disabled")
    password = settings.questdb_password.get_secret_value() if settings.questdb_password else ""
    config = QuestDBConfig(
        host=endpoint.host,
        port=endpoint.port,
        https=endpoint.tls,
        username=settings.questdb_username or "",
        password=password,
        verify_certificate=settings.questdb_verify_tls,
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    return RaisingQuestDBClient(config, max_statement_bytes=MAX_STATEMENT_BYTES, max_response_bytes=_RESPONSE_LIMIT)


class PushExporter:
    def __init__(
        self,
        settings: Settings,
        exporter: MetricsExporter,
        stats: ServiceCounters,
        clock: Clock,
    ) -> None:
        self._settings = settings
        self._exporter = exporter
        self._stats = stats
        self._clock = clock
        stats.export_buffer_available = None
        stats.export_buffer_records = 0
        stats.export_buffer_bytes = 0
        stats.export_buffer_oldest_unix = None
        stats.export_buffer_rejected_records = 0
        stats.export_buffer_rejected_bytes = 0
        stats.export_last_success_unix = None
        stats.internal_available = None
        stats.internal_series = 0
        stats.internal_buffer_points = 0
        stats.internal_chunks = 0
        stats.internal_raw_floor_us = 0
        self._internal = InternalMetricsStore(settings) if settings.db_type is DbType.INTERNAL else None
        self._outbox = None if self._internal is not None else MetricsBuffer(settings)
        self.rejected_status: RecordStats | None = None
        self._drain_lock = asyncio.Lock()
        self._cycle_lock = asyncio.Lock()
        self._columns: frozenset[str] = frozenset()
        self._failures = 0
        self._tables_ready = False
        self._provision_checked_columns: frozenset[str] | None = None
        self._provision_failures = 0
        self._provision_retry_at = 0.0
        self._provision_recheck_at = 0.0
        self._provisioner: QuestDbProvisioner | None = None
        if settings.db_type is DbType.QUESTDB:
            self._provisioner = QuestDbProvisioner(
                self._execute_questdb,
                settings.questdb_measurement_name,
                settings.questdb_downsampling.value,
                settings.questdb_raw_retention_days,
                settings.questdb_retention_days,
            )

    @staticmethod
    def _call(function, *args):
        try:
            return function(*args)
        except (QuestDBError, httpx2.HTTPError) as exc:
            raise to_push_error(exc) from None

    def _execute_questdb(self, sql: str):
        with questdb_client(self._settings) as client:
            return self._call(client.execute, sql)

    async def _worker(self, function, *args):
        stop = Event()
        task = asyncio.create_task(asyncio.to_thread(function, *args, stop))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            # Cancellation cannot stop a thread; join it before a replacement may acknowledge this FIFO.
            while not task.done():
                try:
                    await asyncio.shield(asyncio.gather(task, return_exceptions=True))
                except asyncio.CancelledError:
                    continue
            await asyncio.gather(task, return_exceptions=True)
            raise

    @property
    def measurement(self) -> str:
        s = self._settings
        return (
            s.influxdb_measurement_name
            if s.db_type is DbType.INFLUXDB_V2
            else s.questdb_measurement_name
        )

    def _push_lines(self, lines: list[str], cancelled: Event) -> None:
        """Blocking I/O only; runs in a worker thread with already built, immutable lines."""
        if self._settings.db_type is DbType.INFLUXDB_V2:
            if not lines or cancelled.is_set():
                return
            try:
                # The worker owns cleanup even if its awaiting task is cancelled or replaced.
                with InfluxDBClient(influxdb_config(self._settings), retry=NO_RETRY) as client:
                    for body in batches(lines):
                        if cancelled.is_set():
                            return
                        client.write(body, precision=WritePrecision.NS)
            except InfluxDBError as exc:
                status = exc.status_code
                retryable = status in (408, 429) or (status is not None and status >= 500)
                if status is None:
                    retryable = isinstance(exc, InfluxDBUnavailableError)
                message = "authentication failed" if isinstance(exc, InfluxDBAuthError) else "InfluxDB write failed"
                if status is not None:
                    message += f" (HTTP {status})"
                # Neither server bodies nor exception text are safe to log: they can echo credentials.
                rejected = isinstance(exc, InfluxDBWriteError) and (
                    exc.retention_drop or exc.payload_rejected or exc.too_large
                )
                raise PushError(message, retryable=retryable, payload_rejected=rejected) from None
            except ValueError:
                raise PushError("invalid InfluxDB client configuration or payload", retryable=False) from None
            return
        if self._provisioner is not None and not self._tables_ready:
            self._provisioner.ensure_tables()  # symbol columns exist before the first line arrives
            self._tables_ready = True
        for body in batches(lines):
            if cancelled.is_set():
                return
            with questdb_client(self._settings) as client:
                self._call(client.write, body)

    def _buffer_status(self, status, rejected_status: RecordStats) -> None:
        self.rejected_status = rejected_status
        self._stats.export_buffer_available = True
        self._stats.export_buffer_records = status.rows
        self._stats.export_buffer_bytes = status.payload_bytes
        self._stats.export_buffer_oldest_unix = (
            None if status.oldest_enqueued_us is None else status.oldest_enqueued_us / 1_000_000
        )
        self._stats.export_buffer_rejected_records = rejected_status.rows
        self._stats.export_buffer_rejected_bytes = rejected_status.payload_bytes

    def _persist(self, lines: list[str], stop: Event):
        status = self._outbox.enqueue(lines)
        return status, self._outbox.rejected_stats()

    def _persist_internal(self, samples, timestamp_us: int, stop: Event):
        if stop.is_set():
            return None
        return self._internal.write(samples, timestamp_us)

    async def _capture(self) -> bool:
        try:
            collected = self._exporter.collect()
            samples = (
                list(islice(collected, MAX_CAPTURE_SAMPLES + 1)) if self._internal is not None else list(collected)
            )
            if self._internal is not None:
                result = await self._worker(
                    self._persist_internal, samples, round(self._clock.now().timestamp() * 1_000_000)
                )
                written, status = result
                self._stats.internal_available = True
                self._stats.internal_series = status.series
                self._stats.internal_buffer_points = status.buffer_points
                self._stats.internal_chunks = status.chunks
                self._stats.internal_raw_floor_us = status.raw_floor_us
                if written.accepted:
                    self._stats.export_success += 1
                    self._stats.export_last_success_unix = self._clock.now().timestamp()
                if self._failures:
                    log.info("Internal metrics storage recovered after %d failed attempt(s)", self._failures)
                self._failures = 0
                return True
            timestamp_ns = round(self._clock.now().timestamp() * 1_000_000_000)
            lines = build_lines(samples, self.measurement, timestamp_ns, db_type=self._settings.db_type)
            self._columns = frozenset(name for name, _, _ in samples) | {k for _, tags, _ in samples for k in tags}
            status, rejected_status = await self._worker(self._persist, lines)
            self._buffer_status(status, rejected_status)
        except MetricsBufferError as exc:
            self._stats.export_buffer_available = False
            self._record_failure(str(exc))
            return False
        except (ValueError, TypeError, RuntimeError, OSError, sqlite3.Error, TsdbError, SqliteToolkitError) as exc:
            if self._internal is not None:
                self._stats.internal_available = False
            log.error("Metrics capture failed: %s", type(exc).__name__)
            self._record_failure("metrics capture failed unexpectedly")
            return False
        return True

    def _replay(self, stop: Event):
        sent = 0
        rejected = []
        error = None
        try:
            records = self._outbox.read(limit=REPLAY_RECORDS)
            deadline = monotonic() + REPLAY_SECONDS
            for record in records:
                if stop.is_set() or monotonic() >= deadline:
                    break
                try:
                    self._push_lines(record.payload.decode("utf-8").removesuffix("\n").split("\n"), stop)
                except PushError as exc:
                    if not exc.payload_rejected:
                        raise
                    if stop.is_set():
                        break
                    # The durable copy precedes active acknowledgement; a crash can duplicate it, never lose it.
                    self._outbox.quarantine(record.payload)
                    if stop.is_set():
                        break
                    self._outbox.acknowledge(record.seq)
                    rejected.append(str(exc))
                    continue
                if stop.is_set():
                    break
                self._outbox.acknowledge(record.seq)
                sent += 1
        except (PushError, MetricsBufferError) as exc:
            error = exc
        except (ValueError, TypeError, RuntimeError, OSError) as exc:
            log.error("Metrics replay failed: %s", type(exc).__name__)
            error = PushError("metrics replay failed unexpectedly")
        try:
            status = self._outbox.stats()
            rejected_status = self._outbox.rejected_stats()
        except MetricsBufferError as exc:
            status = None
            rejected_status = None
            error = exc
        return sent, status, error, rejected, rejected_status

    async def _drain(self) -> float:
        interval = float(self._settings.metrics_export_interval_seconds)
        async with self._drain_lock:
            sent, status, error, rejected, rejected_status = await self._worker(self._replay)
            if status is not None:
                self._buffer_status(status, rejected_status)
            for reason in rejected:
                self._record_failure(f"Metrics payload quarantined: {reason}")
            if sent:
                self._stats.export_success += sent
                self._stats.export_last_success_unix = self._clock.now().timestamp()
            if error is not None:
                if isinstance(error, MetricsBufferError):
                    self._stats.export_buffer_available = False
                self._record_failure(str(error))
                if isinstance(error, PushError) and not error.retryable:
                    return MAX_BACKOFF_SECONDS
                return _backoff(interval, self._failures)
            if self._failures and not rejected:
                log.info("Metrics export recovered after %d failed attempt(s)", self._failures)
            self._failures = 0
            if sent:
                await self._provision(self._columns)
            return min(interval, 1.0) if status is not None and status.rows else interval

    async def cycle(self) -> float:
        """Persist one capture; only external targets replay the bounded FIFO prefix."""
        async with self._cycle_lock:
            if not await self._capture():
                return _backoff(float(self._settings.metrics_export_interval_seconds), self._failures)
            if self._internal is not None:
                return float(self._settings.metrics_export_interval_seconds)
            return await self._drain()

    async def _provision(self, columns: frozenset[str]) -> None:
        """Retention and rollup health after a stored write; its failures never taint the export.

        Two concerns, deliberately separated: the schema DDL (``CREATE MATERIALIZED VIEW``) only
        needs to run when the column set changes, but the rollup *health* must keep being checked.
        The provisioner's ``run()`` does both — its DDL is ``IF NOT EXISTS`` (idempotent) and it
        re-checks view readiness and reconciles the TTL every time — so this method re-invokes it
        periodically even when the columns are unchanged. Without that re-check a view that turns
        ``invalid`` or stops refreshing days later goes unnoticed while the shortened raw TTL keeps
        deleting data no working rollup holds. A changed column set runs immediately (bypassing the
        throttle); an unchanged set runs on a periodic cadence.
        """
        if self._provisioner is None:
            return
        now = self._clock.monotonic()
        schema_changed = columns != self._provision_checked_columns
        if not schema_changed and now < self._provision_recheck_at:
            return
        if now < self._provision_retry_at:
            return
        try:
            await self._worker(lambda stop: self._provisioner.run(ensure=False))
        except Exception as exc:  # noqa: BLE001 - provisioning must never fail the export
            self._provision_failures += 1
            interval = float(self._settings.metrics_export_interval_seconds)
            self._provision_retry_at = now + _backoff(
                interval, self._provision_failures
            )
            if self._provision_failures & (self._provision_failures - 1) == 0:
                log.warning(
                    "QuestDB provisioning failed (attempt %d): %s",
                    self._provision_failures,
                    exc,
                )
            return
        self._provision_failures = 0
        # Re-check the rollup health on a steady cadence regardless of the result: a ``ready`` view
        # can later regress, and a not-yet-ready one must keep being retried.
        self._provision_recheck_at = now + PROVISION_RECHECK_SECONDS
        self._provision_checked_columns = columns

    def _record_failure(self, message: str) -> None:
        self._failures += 1
        self._stats.export_failures += 1
        # First failure and then every power of two: visible without flooding the log.
        if self._failures & (self._failures - 1) == 0:
            log.warning(
                "%s failed (attempt %d): %s",
                "Internal metrics storage" if self._internal is not None else "Metrics export",
                self._failures,
                message,
            )

    async def run(self) -> None:
        if self._internal is not None:
            log.info("Internal metrics storage enabled, every %ds", self._settings.metrics_export_interval_seconds)
            while True:
                next_capture = self._clock.monotonic() + float(self._settings.metrics_export_interval_seconds)
                await self._capture()
                await self._clock.sleep(max(0.0, next_capture - self._clock.monotonic()))
        log.info(
            "Metrics export to %s enabled, every %ds",
            self._settings.db_type.value,
            self._settings.metrics_export_interval_seconds,
        )
        ready = asyncio.Event()
        ready.set()

        async def capture() -> None:
            while True:
                next_capture = self._clock.monotonic() + float(self._settings.metrics_export_interval_seconds)
                if await self._capture():
                    ready.set()
                await self._clock.sleep(max(0.0, next_capture - self._clock.monotonic()))

        async def drain() -> None:
            while True:
                await ready.wait()
                ready.clear()
                delay = await self._drain()
                if self._failures or self._stats.export_buffer_records:
                    # A capture can enqueue after the startup read; its pending signal must not wait on idle delay.
                    if self._failures or not ready.is_set():
                        await self._clock.sleep(delay)
                    ready.set()
                else:
                    idle = asyncio.create_task(self._clock.sleep(delay))
                    wake = asyncio.create_task(ready.wait())
                    try:
                        await asyncio.wait((idle, wake), return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        idle.cancel()
                        wake.cancel()
                        await asyncio.gather(idle, wake, return_exceptions=True)
                    ready.set()

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(capture())
            tasks.create_task(drain())
