#!/usr/bin/env python3
#
# app/history/planner.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#
"""Coverage classification of a logger series and the plan of what to fetch; only MISSING acts."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.history.coverage import (
    REASON_POLICY_EXTENDED,
    REASON_RETENTION_UNCERTAIN,
    REASON_TSDB_UNREACHABLE,
    REASON_TTL_UNREADABLE,
    CoverageState,
    Interval,
    merge,
)
from app.history.normalize import NativeRecord
from app.history.retention import RetentionPolicy

REASON_OPEN_PERIOD = "open_period"
REASON_EXTENSION_PENDING = "policy_extended_pending"
REASON_NOT_AT_SOURCE = "before_source_earliest"

S = CoverageState

# Callers plan bounded windows; a longer span is a bug, not a workload.
MAX_CELLS = 200_000


@dataclass(frozen=True, slots=True)
class SourceRange:
    """What discovery found: the range the inverter holds and its measured grid."""

    earliest: datetime
    latest: datetime
    step: timedelta

    def __post_init__(self) -> None:
        if self.step <= timedelta(0):
            raise ValueError("the grid step must be positive")


def _cell(moment: datetime, anchor: datetime, step: timedelta) -> int:
    return (moment - anchor) // step


class GapPlanner:
    """Gives every cell of a series exactly one state; cells are the measured grid anchored at ``earliest``.

    Precedence of an absent cell: open period, then retention (EXPIRED before the early horizon,
    UNKNOWN between the two), then UNRECOVERABLE before the source's earliest, then MISSING.
    The Live_Table is no input here, so its content can never create a gap.
    """

    def plan(
        self,
        source: SourceRange,
        span_start: datetime,
        span_end: datetime,
        present: Iterable[datetime] | None,
        policy: RetentionPolicy,
        now: datetime,
        *,
        rollup: Iterable[datetime] = (),
        approved_floor: datetime | None = None,
        hold_extension: bool = True,
    ) -> list[Interval]:
        """Intervals covering ``[span_start, min(span_end, end of the latest cell))``.

        ``present`` are the timestamps found in the history dataset (None: the TSDB could not be
        read). ``approved_floor`` is the late horizon of the approved retention while an extension
        waits for approval; cells older than it are held back unless ``hold_extension`` is False.
        """
        anchor, step = source.earliest, source.step
        first = _cell(span_start, anchor, step)
        last = _cell(min(span_end - timedelta(microseconds=1), source.latest), anchor, step)
        if last < first:
            return []
        if last - first >= MAX_CELLS:
            raise ValueError("the planned span holds too many cells")
        have = None if present is None else {_cell(moment, anchor, step) for moment in present}
        covered = {_cell(moment, anchor, step) for moment in rollup}
        cells = [
            self._classify(
                index, anchor, step, source, have, covered, policy, now, approved_floor, hold_extension
            )
            for index in range(first, last + 1)
        ]
        return merge(cells)

    def _classify(
        self,
        index: int,
        anchor: datetime,
        step: timedelta,
        source: SourceRange,
        have: set[int] | None,
        covered: set[int],
        policy: RetentionPolicy,
        now: datetime,
        approved_floor: datetime | None,
        hold_extension: bool,
    ) -> Interval:
        start = anchor + index * step
        end = start + step

        def cell(state: CoverageState, reason: str | None = None) -> Interval:
            return Interval(start, end, state, reason, policy.version)

        if have is None:
            return cell(S.UNKNOWN, REASON_TSDB_UNREACHABLE)
        if index in have:
            return cell(S.PRESENT_NATIVE)
        if index in covered:
            return cell(S.PRESENT_ROLLUP)
        if end > now:
            return cell(S.PENDING, REASON_OPEN_PERIOD)
        if not policy.readable:
            return cell(S.UNKNOWN, REASON_TTL_UNREADABLE)
        extended = False
        if policy.horizons is not None:
            if start < policy.horizons.early:
                return cell(S.EXPIRED)
            if start < policy.horizons.late:
                return cell(S.UNKNOWN, REASON_RETENTION_UNCERTAIN)
            extended = approved_floor is not None and start < approved_floor
        if start < source.earliest:
            return cell(S.UNRECOVERABLE, REASON_NOT_AT_SOURCE)
        if extended and hold_extension:
            return cell(S.EXPIRED, REASON_EXTENSION_PENDING)
        return cell(S.MISSING, REASON_POLICY_EXTENDED if extended else None)


def missing_ranges(intervals: Sequence[Interval]) -> list[tuple[datetime, datetime]]:
    """The only ranges for which logger pages are requested and records written."""
    return [
        (item.start, item.end)
        for item in intervals
        if item.state is S.MISSING and item.reason != REASON_POLICY_EXTENDED
    ]


def writable(moment: datetime, policy: RetentionPolicy) -> bool:
    """False for a record in a partition or shard group the later horizon would remove at once."""
    if not policy.readable:
        return False
    return policy.horizons is None or moment >= policy.horizons.late


def writable_records(
    records: Iterable[NativeRecord], policy: RetentionPolicy
) -> list[NativeRecord]:
    return [record for record in records if writable(record.raw_timestamp, policy)]
