#!/usr/bin/env python3
#
# app/export/buffer.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Target-specific durable FIFO of original line-protocol payloads."""

import hashlib
import json
import sqlite3
from pathlib import Path

from gillbates_sqlite_toolkit import SqliteToolkitError
from gillbates_tsdb_sqlite import Record, RecordStats, StoreOptions, TsdbError, open_store

from app.core.config import DbType, Settings
from app.export.lineprotocol import MAX_LINES_PER_BATCH

MAX_PAYLOAD_BYTES = 262_144
REPLAY_RECORDS = 32


class MetricsBufferError(Exception):
    pass


class MetricsBuffer:
    def __init__(self, settings: Settings) -> None:
        endpoint = settings.export_endpoint()
        if endpoint is None:
            raise ValueError("export is disabled")
        target = [settings.db_type.value, endpoint.host.lower(), endpoint.port, endpoint.tls]
        if settings.db_type is DbType.INFLUXDB_V2:
            target.extend(
                [settings.influxdb_organization, settings.influxdb_bucket, settings.influxdb_measurement_name]
            )
        else:
            target.extend([settings.questdb_username or "", settings.questdb_measurement_name])
        key = hashlib.sha256(json.dumps(target, separators=(",", ":")).encode()).hexdigest()
        self.path = Path(settings.admin_db_path).parent / "metrics-buffer" / f"{key}.db"
        self.rejected_path = self.path.with_suffix(".rejected.db")

    def _open(self, path: Path | None = None):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return open_store(self.path if path is None else path, options=StoreOptions(checkpoint_on_close=False))

    def enqueue(self, lines: list[str]) -> RecordStats:
        payloads = []
        current = bytearray()
        count = 0
        try:
            for line in lines:
                encoded = (line + "\n").encode("utf-8")
                if len(encoded) > MAX_PAYLOAD_BYTES:
                    raise MetricsBufferError("metrics line exceeds the persistent payload limit")
                if current and (len(current) + len(encoded) > MAX_PAYLOAD_BYTES or count == MAX_LINES_PER_BATCH):
                    payloads.append(bytes(current))
                    current.clear()
                    count = 0
                current.extend(encoded)
                count += 1
            if current:
                payloads.append(bytes(current))
            with self._open() as store:
                store.enqueue_records(payloads)
                return store.record_stats()
        except OSError, sqlite3.Error, TsdbError, SqliteToolkitError, ValueError:
            raise MetricsBufferError("metrics could not be persisted") from None

    def read(self, limit: int = REPLAY_RECORDS) -> list[Record]:
        try:
            with self._open() as store:
                return store.read_records(limit=limit)
        except OSError, sqlite3.Error, TsdbError, SqliteToolkitError:
            raise MetricsBufferError("metrics buffer could not be read") from None

    def acknowledge(self, seq: int) -> None:
        try:
            with self._open() as store:
                store.ack_records(seq)
        except OSError, sqlite3.Error, TsdbError, SqliteToolkitError:
            raise MetricsBufferError("metrics buffer acknowledgement failed") from None

    def quarantine(self, payload: bytes) -> None:
        try:
            with self._open(self.rejected_path) as store:
                result = store.enqueue_records([payload])
                if result.accepted != 1 or result.dropped:
                    raise MetricsBufferError("rejected metrics were not durably preserved")
        except OSError, sqlite3.Error, TsdbError, SqliteToolkitError:
            raise MetricsBufferError("rejected metrics could not be persisted") from None

    def rejected_stats(self) -> RecordStats:
        try:
            with self._open(self.rejected_path) as store:
                return store.record_stats()
        except OSError, sqlite3.Error, TsdbError, SqliteToolkitError:
            raise MetricsBufferError("rejected metrics status is unavailable") from None

    def stats(self) -> RecordStats:
        try:
            with self._open() as store:
                return store.record_stats()
        except OSError, sqlite3.Error, TsdbError, SqliteToolkitError:
            raise MetricsBufferError("metrics buffer status is unavailable") from None
