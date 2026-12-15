#!/usr/bin/env python3
#
# app/history/writer.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Idempotent writer of native logger records into the history dataset."""

from collections.abc import Callable, Sequence
from datetime import datetime

from gillbates_rct_history import NativeRecord

from app.config import DbType, Settings
from app.export import pusher
from app.export.lineprotocol import batches, escape_key, escape_measurement
from app.export.pusher import Target
from app.export.questdb_admin import (
    Execute,
    apply_history_ttl,
    create_history_marker_table_sql,
    create_history_table_sql,
    create_state_table_sql,
    history_marker_table_name,
    history_table_name,
)
from app.history.normalize import SOURCE

Sender = Callable[[Target, str], None]


def history_measurement(settings: Settings) -> str:
    return history_table_name(pusher.measurement_name(settings))


def history_bucket(settings: Settings) -> str | None:
    """InfluxDB bucket of the history dataset; the live bucket only when shared."""
    if settings.influxdb_history_bucket:
        return settings.influxdb_history_bucket
    return settings.influxdb_bucket if settings.influxdb_history_shared_bucket else None


def _string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _micros(moment: datetime) -> int:
    return round(moment.timestamp() * 1_000_000)


def _tags(tags: dict[str, str]) -> str:
    return "".join(
        f",{escape_key(key)}={escape_key(value)}"
        for key, value in tags.items()
        if value != ""
    )


def questdb_line(measurement: str, record: NativeRecord, ingested_at: datetime) -> str:
    tags = {
        "identity": record.identity,
        "object_id": f"{record.object_id:08x}",
        "device": record.device_id,
        "metric": record.metric,
        "family": record.family.value,
        "unit": record.unit,
        "value_kind": record.value_kind.value,
        "interpretation": record.interpretation.value,
        "source": SOURCE,
    }
    fields = [
        f"occurrence={record.occurrence}i",
        f"value={float(record.value)!r}",
        f"final={'t' if record.final else 'f'}",
        f"ingested_at={_micros(ingested_at)}t",
    ]
    if record.period_start is not None:
        fields.append(f"period_start={_micros(record.period_start)}t")
    if record.period_end is not None:
        fields.append(f"period_end={_micros(record.period_end)}t")
    return _line(measurement, _tags(tags), fields, record)


def influx_line(measurement: str, record: NativeRecord, ingested_at: datetime) -> str:
    # Only the record key forms the tag set; metadata changes must overwrite the same point.
    tags = {
        "identity": record.identity,
        "object_id": f"{record.object_id:08x}",
        "occurrence": str(record.occurrence),
    }
    fields = [
        f"value={float(record.value)!r}",
        f"device={_string(record.device_id)}",
        f"metric={_string(record.metric)}",
        f"family={_string(record.family.value)}",
        f"unit={_string(record.unit)}",
        f"value_kind={_string(record.value_kind.value)}",
        f"interpretation={_string(record.interpretation.value)}",
        f"final={'true' if record.final else 'false'}",
        f"source={_string(SOURCE)}",
        f"ingested_at_unix={round(ingested_at.timestamp())}i",
    ]
    if record.period_start is not None:
        fields.append(f"period_start_unix={round(record.period_start.timestamp())}i")
    if record.period_end is not None:
        fields.append(f"period_end_unix={round(record.period_end.timestamp())}i")
    return _line(measurement, _tags(tags), fields, record)


def _line(measurement: str, tags: str, fields: list[str], record: NativeRecord) -> str:
    stamp = round(record.raw_timestamp.timestamp()) * 1_000_000_000
    return f"{escape_measurement(measurement)}{tags} {','.join(fields)} {stamp}"


class HistoryWriter:
    """Writes only into ``<measurement>_history``; blocking, so callers use a worker thread."""

    def __init__(
        self,
        settings: Settings,
        *,
        sender: Sender = pusher.write,
        execute: Execute | None = None,
    ) -> None:
        self._settings = settings
        self._influx = settings.db_type is DbType.INFLUXDB_V2
        self._target = Target.from_settings(settings, bucket=history_bucket(settings))
        self._sender = sender
        self._execute = execute
        self.measurement = history_measurement(settings)

    @property
    def marker_measurement(self) -> str:
        return history_marker_table_name(pusher.measurement_name(self._settings))

    def ensure_schema(self) -> None:
        """QuestDB history and marker tables and the history TTL; InfluxDB needs no DDL."""
        if self._influx:
            return
        target = self._target
        execute = self._execute or (lambda sql: pusher.questdb_exec(target, sql))
        execute(create_state_table_sql())
        execute(create_history_table_sql(self.measurement))
        execute(create_history_marker_table_sql(self.marker_measurement))
        apply_history_ttl(
            execute, self.measurement, self._settings.history_retention_days
        )

    def lines(self, records: Sequence[NativeRecord], ingested_at: datetime) -> list[str]:
        keys = [record.key for record in records]
        if len(set(keys)) != len(keys):
            raise ValueError("two records share one record key")
        build = influx_line if self._influx else questdb_line
        return [build(self.measurement, record, ingested_at) for record in records]

    def write(self, records: Sequence[NativeRecord], ingested_at: datetime) -> int:
        """Send already filtered records (missing or changed only); returns their count."""
        lines = self.lines(records, ingested_at)
        for body in batches(lines):
            self._sender(self._target, body)
        return len(lines)
