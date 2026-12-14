#!/usr/bin/env python3
#
# app/history/consistency.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#
"""Read-only plausibility checks of day, month and year totals; findings only, never a correction."""

import calendar
import json
import logging
import re
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.gateway.rct_history import refinement_tolerance
from app.history.catalog import LoggerFamily
from app.history.coverage import CoverageState, IntervalStore
from app.history.discovery import SeriesState, SeriesStore
from app.history.ledger import LedgerDb
from app.history.normalize import ValueKind, settle_margin, value_kind_of
from app.history.verifier import CoverageVerifier, TsdbUnavailable

log = logging.getLogger(__name__)

LOOKBACK_MONTHS = 13
FINDING_KIND = "consistency"
_NAME = re.compile(r"^logger_(day|month|year)_(.+)_log_ts$")
_PAIRS = (("day", "month"), ("month", "year"))


@dataclass(frozen=True, slots=True)
class ConsistencyFinding:
    check: str  # day_month | month_year
    identity: str
    object_id: int  # object id of the total (month or year) series
    metric: str
    period_start: datetime
    summed: float
    total: float


def _month_start(moment: datetime, offset: int = 0) -> datetime:
    index = moment.year * 12 + moment.month - 1 + offset
    return datetime(index // 12, index % 12 + 1, 1, tzinfo=UTC)


def _span(family: str, start: datetime) -> tuple[datetime, datetime, int]:
    """Period of a total record, and how many parts of the finer family it holds."""
    if family == "month":
        return start, _month_start(start, 1), calendar.monthrange(start.year, start.month)[1]
    return start, datetime(start.year + 1, 1, 1, tzinfo=UTC), 12


class ConsistencyChecker:
    """Sum of final day records against the month, sum of final month records against the year.

    Run only for periods that are final and fully covered, and only for series whose value kind
    is energy_period_total. A total record is stamped inside its period (raw timestamp fields).
    """

    def __init__(self, ledger: LedgerDb, verifier: CoverageVerifier) -> None:
        self._verifier = verifier
        self._series = SeriesStore(ledger)
        self._intervals = IntervalStore(ledger)
        self._ledger = ledger

    def run(self, identity: str, now: datetime) -> list[ConsistencyFinding]:
        """Blocking; checks the recent periods of every pair of series of one inverter."""
        by_quantity: dict[str, dict[str, SeriesState]] = {}
        for state in self._series.all(identity):
            match = _NAME.match(state.metric)
            if match and _usable(state):
                by_quantity.setdefault(match.group(2), {})[match.group(1)] = state
        findings: list[ConsistencyFinding] = []
        for family_by_name in by_quantity.values():
            for fine, total in _PAIRS:
                if fine in family_by_name and total in family_by_name:
                    findings += self._compare(
                        f"{fine}_{total}", total, family_by_name[fine], family_by_name[total], now
                    )
        return findings

    def open_count(self, identity: str | None = None) -> int:
        with self._ledger.connect() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM findings WHERE kind = ? AND status = 'open' "
                "AND (? IS NULL OR identity = ?)",
                (FINDING_KIND, identity, identity),
            ).fetchone()
        return int(row[0])

    def _compare(
        self, check: str, total_family: str, fine: SeriesState, total: SeriesState, now: datetime
    ) -> list[ConsistencyFinding]:
        found: list[ConsistencyFinding] = []
        margin = settle_margin(LoggerFamily(total_family))
        if total_family == "month":
            starts = [_month_start(now, offset) for offset in range(-LOOKBACK_MONTHS, 1)]
        else:
            starts = [datetime(year, 1, 1, tzinfo=UTC) for year in range(now.year - 2, now.year + 1)]
        for start in starts:
            start, end, parts = _span(total_family, start)
            if end + margin > now:
                continue
            finding = self._check_period(check, fine, total, start, end, parts)
            if finding is not None and self._new(finding):
                self._store(finding, now)
                found.append(finding)
        return found

    def _check_period(
        self,
        check: str,
        fine: SeriesState,
        total: SeriesState,
        start: datetime,
        end: datetime,
        parts: int,
    ) -> ConsistencyFinding | None:
        try:
            totals = self._verifier.present(total.identity, total.object_id, start, end)
            pieces = self._verifier.present(fine.identity, fine.object_id, start, end)
        except TsdbUnavailable:
            return None
        whole = [existing for key, existing in totals.items() if key[1] == 0]
        parts_found = [(key[0], existing) for key, existing in pieces.items() if key[1] == 0]
        if len(whole) != 1 or not whole[0].final:
            return None
        if len(parts_found) != parts or not all(existing.final for _, existing in parts_found):
            return None
        if not self._covered(fine, [stamp for stamp, _ in parts_found]):
            return None
        summed = sum(existing.value for _, existing in parts_found)
        value = whole[0].value
        if abs(summed - value) <= refinement_tolerance(max(abs(summed), abs(value))):
            return None
        return ConsistencyFinding(check, total.identity, total.object_id, total.metric, start, summed, value)

    def _covered(self, fine: SeriesState, stamps: list[datetime]) -> bool:
        """Every record of the period lies in a PRESENT_NATIVE run of the ledger."""
        runs = [
            item
            for item in self._intervals.load(fine.identity, fine.object_id)
            if item.state is CoverageState.PRESENT_NATIVE
        ]
        starts = [item.start for item in runs]
        for stamp in stamps:
            position = bisect_left(starts, stamp + timedelta(microseconds=1)) - 1
            if position < 0 or not runs[position].start <= stamp < runs[position].end:
                return False
        return True

    def _new(self, finding: ConsistencyFinding) -> bool:
        with self._ledger.connect() as db:
            rows = db.execute(
                "SELECT detail FROM findings WHERE kind = ? AND identity = ? AND object_id = ?",
                (FINDING_KIND, finding.identity, finding.object_id),
            ).fetchall()
        period = finding.period_start.isoformat()
        return not any(
            (document := json.loads(row[0])).get("period_start") == period
            and document.get("check") == finding.check
            for row in rows
        )

    def _store(self, finding: ConsistencyFinding, now: datetime) -> None:
        self._series.add_finding(
            FINDING_KIND,
            finding.identity,
            finding.object_id,
            {
                "check": finding.check,
                "metric": finding.metric,
                "period_start": finding.period_start.isoformat(),
                "sum": finding.summed,
                "total": finding.total,
            },
            now,
        )
        log.warning("History consistency finding: %s %s", finding.metric, finding.period_start.date())


def _usable(state: SeriesState) -> bool:
    return (
        state.status == "available"
        and state.earliest is not None
        and value_kind_of(state.metric) is ValueKind.ENERGY_PERIOD_TOTAL
    )
