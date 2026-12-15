#!/usr/bin/env python3
#
# app/history/coverage.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Coverage states of logger intervals, their transition guards and the ledger interval store."""

from datetime import UTC, datetime
from enum import StrEnum

from gillbates_rct_history import Interval, splice

from app.history.ledger import LedgerDb


class CoverageState(StrEnum):
    PRESENT_NATIVE = "PRESENT_NATIVE"
    PRESENT_ROLLUP = "PRESENT_ROLLUP"
    MISSING = "MISSING"
    PENDING = "PENDING"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"
    UNRECOVERABLE = "UNRECOVERABLE"


S = CoverageState

# Reasons that name why an interval is not decidable or not recoverable.
REASON_RETENTION_UNCERTAIN = "retention_uncertain"
REASON_TTL_UNREADABLE = "ttl_unreadable"
REASON_TSDB_UNREACHABLE = "tsdb_unreachable"
REASON_POLICY_EXTENDED = "policy_extended"
REASON_COLLISION = "timestamp_collision"

# Moves the sync engine may make; EXPIRED -> MISSING is guarded separately (operator approval).
_TRANSITIONS: dict[CoverageState, frozenset[CoverageState]] = {
    S.UNKNOWN: frozenset(
        {S.UNKNOWN, S.MISSING, S.PRESENT_NATIVE, S.PRESENT_ROLLUP, S.EXPIRED, S.UNRECOVERABLE}
    ),
    S.MISSING: frozenset({S.PENDING, S.UNRECOVERABLE, S.UNKNOWN, S.EXPIRED, S.MISSING}),
    S.PENDING: frozenset({S.PRESENT_NATIVE, S.MISSING, S.UNKNOWN, S.EXPIRED}),
    S.PRESENT_NATIVE: frozenset({S.PRESENT_NATIVE, S.EXPIRED, S.UNKNOWN}),
    S.PRESENT_ROLLUP: frozenset({S.PRESENT_ROLLUP, S.EXPIRED, S.UNKNOWN}),
    S.EXPIRED: frozenset({S.EXPIRED, S.MISSING}),
    S.UNRECOVERABLE: frozenset({S.UNRECOVERABLE}),
}


def can_transition(
    old: CoverageState, new: CoverageState, *, extension_approved: bool = False
) -> bool:
    """Whether ``old -> new`` is allowed; leaving EXPIRED for MISSING needs an approved extension."""
    if new not in _TRANSITIONS[old]:
        return False
    return not (old is S.EXPIRED and new is S.MISSING and not extension_approved)


def _text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


class IntervalStore:
    """Coverage intervals of the ledger; one transaction per series update."""

    def __init__(self, ledger: LedgerDb) -> None:
        self._ledger = ledger

    def load(self, identity: str, object_id: int) -> list[Interval]:
        with self._ledger.connect() as db:
            rows = db.execute(
                'SELECT start, "end", state, reason, policy_version FROM intervals '
                "WHERE identity = ? AND object_id = ? ORDER BY start",
                (identity, object_id),
            ).fetchall()
        return [
            Interval(
                datetime.fromisoformat(start),
                datetime.fromisoformat(end),
                CoverageState(state),
                reason,
                tag,
            )
            for start, end, state, reason, tag in rows
        ]

    def replace_span(
        self,
        identity: str,
        object_id: int,
        start: datetime,
        end: datetime,
        intervals: list[Interval],
        now: datetime,
    ) -> list[Interval]:
        """Replace the stored intervals inside ``[start, end)``; returns the stored runs."""
        with self._ledger.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                'SELECT start, "end", state, reason, policy_version FROM intervals '
                "WHERE identity = ? AND object_id = ? ORDER BY start",
                (identity, object_id),
            ).fetchall()
            current = [
                Interval(
                    datetime.fromisoformat(a),
                    datetime.fromisoformat(b),
                    CoverageState(c),
                    d,
                    e,
                )
                for a, b, c, d, e in rows
            ]
            result = splice(current, start, end, intervals)
            db.execute(
                "DELETE FROM intervals WHERE identity = ? AND object_id = ?",
                (identity, object_id),
            )
            db.executemany(
                "INSERT INTO intervals (identity, object_id, start, \"end\", state, reason, "
                "policy_version, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        identity,
                        object_id,
                        _text(item.start),
                        _text(item.end),
                        item.state.value,
                        item.reason,
                        item.tag,
                        _text(now),
                    )
                    for item in result
                ],
            )
        return result

    def demote_present(
        self,
        reason: str,
        now: datetime,
        *,
        identity: str | None = None,
        object_id: int | None = None,
    ) -> int:
        """PRESENT_NATIVE -> UNKNOWN for one series, one identity or the whole target."""
        with self._ledger.connect() as db:
            cursor = db.execute(
                "UPDATE intervals SET state = 'UNKNOWN', reason = ?, updated_at = ? "
                "WHERE state = 'PRESENT_NATIVE' AND (? IS NULL OR identity = ?) "
                "AND (? IS NULL OR object_id = ?)",
                (reason, _text(now), identity, identity, object_id, object_id),
            )
            return cursor.rowcount
