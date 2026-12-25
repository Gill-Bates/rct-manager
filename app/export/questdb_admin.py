#!/usr/bin/env python3
#
# app/export/questdb_admin.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""QuestDB OSS provisioning: table, TTL and materialized-view rollups.

Rollup planning, readiness and TTL ownership live in ``gillbates-questdb-client``'s
``RetentionEngine``; this module holds the app's presets, its counter rule and its table layout.
A TTL that exists and was not set by this service belongs to the administrator and is never
replaced.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from gillbates_questdb_client import RetentionEngine, RetentionPolicy, RetentionStatus, Rollup
from gillbates_questdb_client import quote_ident as ident

log = logging.getLogger(__name__)

# QuestDB answers 431 once the request head exceeds http.request.header.buffer.size (64 KiB default);
# half of it stays free for the request line, Host, Authorization and a possible decoded copy.
MAX_STATEMENT_BYTES = 32 * 1024

STATE_TABLE = "_rct_export_retention"
_COUNTER_SUFFIXES = ("_total", "_sum", "_count")


@dataclass(frozen=True, slots=True)
class Preset:
    raw_retention_days: int
    rollup_interval: str


PRESETS: dict[str, Preset] = {
    "low": Preset(30, "1m"),
    "medium": Preset(7, "1m"),
    "high": Preset(1, "5m"),
}

Execute = Callable[[str], list]


def effective_raw_days(
    downsampling: str, raw_days: int | None, total_days: int
) -> int | None:
    """Days of raw data: manual uses its explicit TTL; off (no preset) returns None here, and the
    total TTL is applied downstream in ``QuestDbProvisioner.run()`` rather than by this function.
    """
    if downsampling == "manual":
        if raw_days is None:
            raise ValueError("manual downsampling requires raw retention days")
        return raw_days
    preset = PRESETS.get(downsampling)
    if preset is None:
        return None
    days = raw_days if raw_days is not None else preset.raw_retention_days
    if total_days <= 0:
        return days
    if raw_days is not None and raw_days > total_days:
        # Raw retention can never exceed total; the clamp stays, but an explicit operator value
        # losing to it is otherwise invisible, so make the effective retention observable.
        log.warning(
            "QuestDB raw retention of %d day(s) exceeds total retention of %d day(s); "
            "clamping raw retention to %d day(s)",
            raw_days,
            total_days,
            total_days,
        )
    return min(days, total_days)


def create_table_sql(table: str) -> str:
    return (
        f"CREATE TABLE IF NOT EXISTS {ident(table)} (timestamp TIMESTAMP, device SYMBOL, endpoint SYMBOL, "
        "state SYMBOL, metric SYMBOL) TIMESTAMP(timestamp) PARTITION BY DAY;"
    )


def counter_aggregates(name: str) -> tuple[str, ...]:
    """Counters keep their last value per bucket; every other metric gets the full statistics."""
    return ("last",) if name.endswith(_COUNTER_SUFFIXES) else ("avg", "min", "max", "last")


def rollup_for(table: str, interval: str) -> Rollup:
    return Rollup(table, interval, value_aggregates=counter_aggregates, max_statement_bytes=MAX_STATEMENT_BYTES)


class QuestDbProvisioner:
    """The app's retention policy on top of the library's ``RetentionEngine``."""

    def __init__(
        self,
        execute: Execute,
        table: str,
        downsampling: str,
        raw_days: int | None,
        total_days: int,
    ) -> None:
        self._exec = execute
        self.table = table
        self.downsampling = downsampling
        self.total_days = total_days
        self.raw_days = effective_raw_days(downsampling, raw_days, total_days)
        preset = PRESETS.get(downsampling)
        self._engine = RetentionEngine(execute, state_table=STATE_TABLE)
        if preset is None:
            days = (self.raw_days or 0) if downsampling == "manual" else total_days
            self._policy = RetentionPolicy(table, full_days=days)
        else:
            self._policy = RetentionPolicy(
                table,
                (rollup_for(table, preset.rollup_interval),),
                raw_days=self.raw_days or 0,
                full_days=total_days,
                view_days=total_days,
            )

    def ensure_tables(self) -> None:
        self._exec(create_table_sql(self.table))

    def run(self, *, ensure: bool = True) -> bool:
        """Apply retention and rollups; False while any rollup view is not ready (retry later)."""
        if ensure:
            self.ensure_tables()
        status = self._engine.run(self._policy).status
        return status in (RetentionStatus.ACTIVE, RetentionStatus.DISABLED)
