#!/usr/bin/env python3
#
# app/history/verifier.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Existence checks of record keys in the history dataset; the TSDB, not the ledger, is the truth."""

import json
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol

from gillbates_rct_history import Interval, NativeRecord

from app.export.pusher import PushError
from app.export.questdb_admin import Execute, history_presence_sql
from app.history.coverage import REASON_TSDB_UNREACHABLE, CoverageState
from app.history.normalize import (
    Existing,
    WriteDecision,
    decide_write,
)
from app.history.retention import parse_time

Key = tuple[datetime, int]
Present = dict[Key, Existing]


class TsdbUnavailable(Exception):
    """The history dataset could not be read; coverage stays undecided."""


class PresenceSource(Protocol):
    """Blocking read of the keys (with value and final flag) of one series in a time range."""

    def read(
        self, identity: str, object_id: int, start: datetime, end: datetime
    ) -> Present: ...


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class QuestDbPresence:
    def __init__(self, execute: Execute, table: str) -> None:
        self._execute = execute
        self._table = table

    def read(
        self, identity: str, object_id: int, start: datetime, end: datetime
    ) -> Present:
        rows = (
            self._execute(
                history_presence_sql(
                    self._table, identity, f"{object_id:08x}", _utc(start), _utc(end)
                )
            ).get("dataset")
            or []
        )
        return {
            (parse_time(row[0]), int(row[1])): Existing(float(row[2]), bool(row[3]))
            for row in rows
        }


def _flux(text: str) -> str:
    return json.dumps(text).replace("${", "\\${")


class InfluxPresence:
    def __init__(
        self,
        query: Callable[[str], list[dict[str, str]]],
        bucket: str,
        measurement: str,
    ) -> None:
        self._query = query
        self._bucket = bucket
        self._measurement = measurement

    def read(
        self, identity: str, object_id: int, start: datetime, end: datetime
    ) -> Present:
        flux = (
            f"from(bucket: {_flux(self._bucket)}) "
            f"|> range(start: {_utc(start)}, stop: {_utc(end)}) "
            f"|> filter(fn: (r) => r._measurement == {_flux(self._measurement)} "
            f"and r.identity == {_flux(identity)} and r.object_id == {_flux(f'{object_id:08x}')}) "
            '|> filter(fn: (r) => r._field == "value" or r._field == "final") '
            '|> keep(columns: ["_time", "occurrence", "_field", "_value"])'
        )
        fields: dict[Key, dict[str, str]] = {}
        for row in self._query(flux):
            key = (parse_time(row["_time"]), int(row.get("occurrence") or 0))
            fields.setdefault(key, {})[row["_field"]] = row["_value"]
        return {
            key: Existing(float(values["value"]), values.get("final", "false").lower() == "true")
            for key, values in fields.items()
            if "value" in values
        }


@dataclass(frozen=True, slots=True)
class WritePlan:
    """What a fetched page leads to: records to send and finals whose value changed."""

    write: tuple[NativeRecord, ...]
    conflicts: tuple[NativeRecord, ...]
    skipped: int


class CoverageVerifier:
    """Reads the dataset before a write decision and again before an interval becomes PRESENT_NATIVE."""

    def __init__(self, source: PresenceSource) -> None:
        self._source = source

    def present(
        self, identity: str, object_id: int, start: datetime, end: datetime
    ) -> Present:
        """Keys in ``[start, end)``; a zero value is as present as any other."""
        try:
            return self._source.read(identity, object_id, start, end)
        except (PushError, OSError, ValueError, KeyError) as exc:
            raise TsdbUnavailable(str(exc)) from exc

    def present_keys(
        self, identity: str, object_id: int, start: datetime, end: datetime
    ) -> frozenset[Key]:
        return frozenset(self.present(identity, object_id, start, end))

    def select_writes(
        self,
        records: Sequence[NativeRecord],
        start: datetime,
        end: datetime,
    ) -> WritePlan:
        """Only keys that are absent, or non-final with a changed value, are written (Property 26)."""
        if not records:
            return WritePlan((), (), 0)
        identity, object_id = records[0].identity, records[0].object_id
        found = self.present(identity, object_id, start, end)
        write: list[NativeRecord] = []
        conflicts: list[NativeRecord] = []
        skipped = 0
        for record in records:
            decision, chosen = decide_write(
                found.get((record.raw_timestamp, record.occurrence)), record
            )
            if decision is WriteDecision.WRITE:
                write.append(chosen)
            elif decision is WriteDecision.CONFLICT:
                conflicts.append(record)
            else:
                skipped += 1
        return WritePlan(tuple(write), tuple(conflicts), skipped)

    def verify_after_write(
        self,
        identity: str,
        object_id: int,
        interval: Interval,
        written: Iterable[Key],
    ) -> Interval:
        """PENDING becomes PRESENT_NATIVE only when a fresh read finds every written key.

        An accepted write that is not visible returns the interval to MISSING; an unreadable
        TSDB leaves it UNKNOWN, never PRESENT_NATIVE.
        """
        keys = set(written)
        try:
            found = self.present_keys(identity, object_id, interval.start, interval.end)
        except TsdbUnavailable:
            return replace(interval, state=CoverageState.UNKNOWN, reason=REASON_TSDB_UNREACHABLE)
        if keys <= found:
            return replace(interval, state=CoverageState.PRESENT_NATIVE, reason=None)
        return replace(interval, state=CoverageState.MISSING, reason=None)
