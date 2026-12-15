#!/usr/bin/env python3
#
# app/history/normalize.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Native logger records: write decisions on top of the package records, and the collision store."""

import json
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from gillbates_rct_history import Conflict, NativeRecord, refinement_tolerance

from app.history.ledger import LedgerDb

SOURCE = "rct_logger"
COLLISION_REASON = "timestamp_collision"


class WriteDecision(StrEnum):
    WRITE = "write"
    SKIP = "skip"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class Existing:
    """What the History_Dataset already holds under a record key."""

    value: float
    final: bool


def decide_write(
    existing: Existing | None, record: NativeRecord
) -> tuple[WriteDecision, NativeRecord]:
    """Correction rules: open records follow the newest value, final ones only refine.

    The returned record is the one to write; a refinement of a final record stays final.
    """
    if existing is None:
        return WriteDecision.WRITE, record
    if not existing.final:
        changed = record.value != existing.value or record.final
        return (WriteDecision.WRITE if changed else WriteDecision.SKIP), record
    if record.value == existing.value:
        return WriteDecision.SKIP, record
    larger = record.value > existing.value
    if larger and record.value - existing.value <= refinement_tolerance(record.value):
        return WriteDecision.WRITE, replace(record, final=True)
    return WriteDecision.CONFLICT, record


class ConflictStore:
    """The ``conflicts`` table: unresolved collisions, stored without loss."""

    def __init__(self, ledger: LedgerDb) -> None:
        self._ledger = ledger

    def record(self, conflict: Conflict) -> bool:
        """Store a collision once per identical wire content; False for a repeat."""
        raw = conflict.raw_timestamp.isoformat()
        values = json.dumps(list(conflict.wire_values))
        with self._ledger.connect() as db:
            seen = db.execute(
                """SELECT 1 FROM conflicts WHERE identity = ? AND object_id = ?
                AND raw_timestamp = ? AND wire_values = ? AND status = 'open'""",
                (conflict.identity, conflict.object_id, raw, values),
            ).fetchone()
            if seen:
                return False
            db.execute(
                """INSERT INTO conflicts
                (identity, object_id, raw_timestamp, wire_values, queried_at, status)
                VALUES (?, ?, ?, ?, ?, 'open')""",
                (
                    conflict.identity,
                    conflict.object_id,
                    raw,
                    values,
                    conflict.queried_at.isoformat(),
                ),
            )
        return True

    def open_conflicts(self, identity: str | None = None) -> list[Conflict]:
        query = "SELECT * FROM conflicts WHERE status = 'open'"
        args: tuple[str, ...] = ()
        if identity is not None:
            query += " AND identity = ?"
            args = (identity,)
        with self._ledger.connect() as db:
            rows = db.execute(query + " ORDER BY id", args).fetchall()
        return [
            Conflict(
                row["identity"],
                row["object_id"],
                datetime.fromisoformat(row["raw_timestamp"]),
                tuple(json.loads(row["wire_values"])),
                datetime.fromisoformat(row["queried_at"]),
            )
            for row in rows
        ]
