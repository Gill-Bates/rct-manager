#!/usr/bin/env python3
#
# app/export/internal.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Blocking local numeric capture history, independent of external delivery queues."""

import hashlib
import json
from collections.abc import Iterable, Mapping
from itertools import islice
from pathlib import Path

from gillbates_tsdb_sqlite import (
    TS_MAX,
    Point,
    RetentionPolicy,
    SeriesKind,
    SeriesNotFoundError,
    StoreOptions,
    StoreStats,
    WriteResult,
    open_store,
)

from app.core.config import Settings

MAX_CAPTURE_SAMPLES = 10_000
MAX_READ_POINTS = 10_000
HOUR_US = 3_600_000_000
DAY_US = 24 * HOUR_US


class InternalMetricsStore:
    """Persist capture-time snapshots, not source-event timestamps or counter deltas.

    All captured series use GAUGE: collect() supplies numeric values without kind metadata.
    The library owns schema, transactions, path checks and compressed chunks. Each operation
    owns and closes its store; callers on an event loop must offload it.
    """

    def __init__(self, settings: Settings) -> None:
        self.path = Path(settings.admin_db_path).parent / "metrics-internal.db"
        self.retention_days = settings.internal_retention_days

    @staticmethod
    def _series_name(name: str, tags: Mapping[str, str]) -> str:
        if not isinstance(name, str) or not name:
            raise ValueError("metric name must be a non-empty string")
        identity = json.dumps([name, sorted(tags.items())], ensure_ascii=True, separators=(",", ":"))
        # Keep a readable metric prefix, but bound names and preserve every label in the identity.
        return name[:180] + ":" + hashlib.sha256(identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _options(timestamp_us: int | None = None) -> StoreOptions:
        return StoreOptions(
            chunk_window_us=HOUR_US,
            rollup_widths_us=(),
            max_batch_points=MAX_CAPTURE_SAMPLES,
            checkpoint_on_close=False,
            clock_us=None if timestamp_us is None else lambda: timestamp_us,
        )

    def write(
        self, samples: Iterable[tuple[str, Mapping[str, str], float]], timestamp_us: int
    ) -> tuple[WriteResult, StoreStats]:
        """Atomically persist one bounded capture, then flush completed hours and apply retention."""
        captured = list(islice(samples, MAX_CAPTURE_SAMPLES + 1))
        if len(captured) > MAX_CAPTURE_SAMPLES:
            raise ValueError("internal capture exceeds the sample limit")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open_store(self.path, options=self._options(timestamp_us)) as store:
            with store.savepoint():
                batch = {}
                for name, tags, value in captured:
                    series = store.series(self._series_name(name, tags), kind=SeriesKind.GAUGE)
                    batch[series.series_id] = [(timestamp_us, value)]
                written = store.write_many(batch)
            store.flush()
            store.retention(RetentionPolicy(raw_max_age_us=self.retention_days * DAY_US), now=timestamp_us)
            return written, store.stats()

    def read(self, name: str, tags: Mapping[str, str], start_us: int, end_us: int, *, limit: int = 1000) -> list[Point]:
        """Read at most 10,000 points, ascending, from [start_us, end_us); never create a file or series."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_READ_POINTS:
            raise ValueError("internal read limit must be between 1 and 10000")
        if (
            isinstance(start_us, bool)
            or isinstance(end_us, bool)
            or not isinstance(start_us, int)
            or not isinstance(end_us, int)
            or not 0 <= start_us < end_us <= TS_MAX + 1
        ):
            raise ValueError("internal read requires a valid microsecond range")
        with open_store(self.path, options=self._options(), read_only=True, create=False) as store:
            try:
                series = store.series(self._series_name(name, tags), create=False)
            except SeriesNotFoundError:
                return []
            return store.read(series.series_id, start_us, end_us, limit=limit)
