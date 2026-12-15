#!/usr/bin/env python3
#
# app/history/fingerprint.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Identity of the history database target and its marker; read-only except the marker write."""

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from urllib.parse import urlencode

from app.export.lineprotocol import escape_key, escape_measurement
from app.export.questdb_admin import Execute, history_marker_sql, history_table_id_sql
from app.history.ledger import LedgerDb
from app.history.retention import BACKEND_INFLUX, BACKEND_QUESTDB, parse_time

MARKER_RENEW_AFTER = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class TargetFingerprint:
    """Backend, URL, dataset and the server-side id that a drop and recreate or a restore changes."""

    backend: str
    base_url: str
    dataset: str
    server_id: str
    created_at: str = ""

    def text(self) -> str:
        return f"{self.backend}|{self.base_url}|{self.dataset}|{self.server_id}|{self.created_at}"


@dataclass(frozen=True, slots=True)
class Marker:
    fingerprint: str
    written_at: datetime


class TargetProbe(Protocol):
    """Blocking access to the target: identity, marker read and marker write."""

    def identify(self) -> TargetFingerprint: ...

    def marker(self, ledger_id: str) -> Marker | None: ...

    def write_marker(self, ledger_id: str, fingerprint: str, now: datetime) -> None: ...

    @property
    def renews_marker(self) -> bool: ...


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _flux(text: str) -> str:
    return json.dumps(text).replace("${", "\\${")


def marker_line(measurement: str, ledger_id: str, fingerprint: str, now: datetime) -> str:
    stamp = round(now.timestamp()) * 1_000_000_000
    return (
        f"{escape_measurement(measurement)},ledger_id={escape_key(ledger_id)} "
        f"fingerprint={_quoted(fingerprint)} {stamp}"
    )


class QuestDbTarget:
    """The marker table has no TTL, so a marker is written once and never renewed."""

    renews_marker = False

    def __init__(
        self,
        execute: Execute,
        write: Callable[[str], None],
        base_url: str,
        table: str,
        marker_table: str,
    ) -> None:
        self._execute = execute
        self._write = write
        self._base_url = base_url
        self._table = table
        self._marker_table = marker_table

    def identify(self) -> TargetFingerprint:
        rows = self._execute(history_table_id_sql(self._table)).get("dataset") or []
        server_id = str(rows[0][0]) if rows else ""
        return TargetFingerprint(BACKEND_QUESTDB, self._base_url, self._table, server_id)

    def marker(self, ledger_id: str) -> Marker | None:
        rows = self._execute(history_marker_sql(self._marker_table, ledger_id)).get("dataset") or []
        if not rows:
            return None
        return Marker(str(rows[0][1]), parse_time(rows[0][0]))

    def write_marker(self, ledger_id: str, fingerprint: str, now: datetime) -> None:
        self._write(marker_line(self._marker_table, ledger_id, fingerprint, now))


class InfluxTarget:
    """Bucket retention can expire the marker, so it is renewed while the audit runs."""

    renews_marker = True

    def __init__(
        self,
        get: Callable[[str], dict],
        query: Callable[[str], list[dict[str, str]]],
        write: Callable[[str], None],
        base_url: str,
        bucket: str,
        org: str,
        marker_measurement: str,
    ) -> None:
        self._get = get
        self._query = query
        self._write = write
        self._base_url = base_url
        self._bucket = bucket
        self._org = org
        self._measurement = marker_measurement

    def identify(self) -> TargetFingerprint:
        path = "/api/v2/buckets?" + urlencode({"name": self._bucket, "org": self._org})
        buckets = self._get(path).get("buckets") or []
        server_id = str(buckets[0].get("id", "")) if buckets else ""
        created = str(buckets[0].get("createdAt", "")) if buckets else ""
        return TargetFingerprint(BACKEND_INFLUX, self._base_url, self._bucket, server_id, created)

    def marker(self, ledger_id: str) -> Marker | None:
        flux = (
            f"from(bucket: {_flux(self._bucket)}) "
            "|> range(start: 1970-01-01T00:00:00Z) "
            f"|> filter(fn: (r) => r._measurement == {_flux(self._measurement)} "
            f"and r.ledger_id == {_flux(ledger_id)} "
            'and r._field == "fingerprint") '
            '|> last() |> keep(columns: ["_time", "_value"])'
        )
        rows = self._query(flux)
        if not rows:
            return None
        return Marker(rows[0]["_value"], parse_time(rows[0]["_time"]))

    def write_marker(self, ledger_id: str, fingerprint: str, now: datetime) -> None:
        self._write(marker_line(self._measurement, ledger_id, fingerprint, now))


@dataclass(frozen=True, slots=True)
class StoredTarget:
    ledger_id: str
    fingerprint: str | None


class TargetStore:
    """The ``target`` row of the ledger: instance id and the fingerprint last seen."""

    def __init__(self, ledger: LedgerDb) -> None:
        self._ledger = ledger

    def load(self) -> StoredTarget | None:
        with self._ledger.connect() as db:
            row = db.execute("SELECT ledger_id, fingerprint FROM target WHERE singleton = 1").fetchone()
        return None if row is None else StoredTarget(row[0], row[1])

    def create(self, fingerprint: str, now: datetime) -> StoredTarget:
        ledger_id = uuid.uuid4().hex
        with self._ledger.connect() as db:
            db.execute(
                "INSERT INTO target (singleton, ledger_id, fingerprint, created_at) VALUES (1, ?, ?, ?)",
                (ledger_id, fingerprint, now.astimezone(UTC).isoformat()),
            )
        return StoredTarget(ledger_id, fingerprint)

    def save_fingerprint(self, fingerprint: str) -> None:
        with self._ledger.connect() as db:
            db.execute("UPDATE target SET fingerprint = ? WHERE singleton = 1", (fingerprint,))
