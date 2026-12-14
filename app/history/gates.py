#!/usr/bin/env python3
#
# app/history/gates.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Hardware Go/No-Go gates (G1..G4) persisted in the history ledger."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from app.config import InboundPushMode, Settings, TransportMode
from app.errors import ConfigError
from app.history.ledger import LedgerDb


class GateId(StrEnum):
    G1 = "G1"  # connectivity
    G2 = "G2"  # unsolicited telemetry
    G3 = "G3"  # back channel: reads and logger queries
    G4 = "G4"  # READ_PERIODICALLY registration


class GateState(StrEnum):
    OPEN = "open"
    GO = "go"
    NO_GO = "no_go"


# Gates a feature depends on; a feature is "unverified" while any of them is not go.
FEATURE_GATES: dict[str, frozenset[GateId]] = {
    "inbound_telemetry": frozenset({GateId.G1, GateId.G2}),
    "registered_push": frozenset({GateId.G1, GateId.G4}),
    "history_sync": frozenset({GateId.G1, GateId.G3}),
}


@dataclass(frozen=True, slots=True)
class GateReport:
    gate: GateId
    state: GateState
    found_at: datetime | None = None
    operator: str | None = None
    capture_ref: str | None = None
    firmware: str | None = None


class GateStore:
    def __init__(self, ledger: LedgerDb) -> None:
        self._ledger = ledger

    def get(self, gate: GateId) -> GateReport:
        with self._ledger.connect() as db:
            row = db.execute(
                "SELECT * FROM gates WHERE gate = ?", (gate.value,)
            ).fetchone()
        return _report(row)

    def report(self) -> dict[GateId, GateReport]:
        with self._ledger.connect() as db:
            rows = db.execute("SELECT * FROM gates ORDER BY gate").fetchall()
        return {GateId(row["gate"]): _report(row) for row in rows}

    def set(
        self,
        gate: GateId,
        state: GateState,
        operator: str,
        capture_ref: str | None = None,
        firmware: str | None = None,
        now: datetime | None = None,
    ) -> GateReport:
        """Record an operator finding; ``go`` needs a capture reference as evidence."""
        operator = operator.strip()
        capture_ref = (capture_ref or "").strip() or None
        if not operator:
            raise ValueError("a gate finding needs an operator")
        if state is GateState.GO and capture_ref is None:
            raise ValueError("setting a gate to go requires a capture reference")
        found_at = (now or datetime.now(UTC)).astimezone(UTC).isoformat()
        with self._ledger.connect() as db:
            db.execute(
                "UPDATE gates SET state = ?, found_at = ?, operator = ?, capture_ref = ?, firmware = ? "
                "WHERE gate = ?",
                (state.value, found_at, operator, capture_ref, firmware, gate.value),
            )
        return self.get(gate)


def _report(row: sqlite3.Row) -> GateReport:
    found_at = row["found_at"]
    return GateReport(
        gate=GateId(row["gate"]),
        state=GateState(row["state"]),
        found_at=datetime.fromisoformat(found_at) if found_at else None,
        operator=row["operator"],
        capture_ref=row["capture_ref"],
        firmware=row["firmware"],
    )


def check_gate_dependencies(settings: Settings, store: GateStore) -> None:
    """Refuse settings that need a channel capability a gate has ruled out (inbound mode only)."""
    if settings.transport_mode is not TransportMode.INBOUND:
        return
    gates = store.report()
    if settings.history_sync_enabled and gates[GateId.G3].state is GateState.NO_GO:
        raise ConfigError(
            "gate_no_go", detail="HISTORY_SYNC_ENABLED is rejected: gate G3 is no_go"
        )
    if (
        settings.inbound_push_mode is InboundPushMode.REGISTERED_PUSH
        and gates[GateId.G4].state is GateState.NO_GO
    ):
        raise ConfigError(
            "gate_no_go",
            detail="INBOUND_PUSH_MODE=registered_push is rejected: gate G4 is no_go",
        )


def open_gate_store(settings: Settings) -> GateStore:
    """Open the ledger file of ``settings``, apply its migrations and return the gate store."""
    ledger = LedgerDb(settings.history_ledger_db_path)
    ledger.migrate()
    return GateStore(ledger)
