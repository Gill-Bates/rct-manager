#!/usr/bin/env python3
#
# app/history/gates.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Hardware Go/No-Go gates (G1..G4) persisted in the history ledger."""

import json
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


class ProbeOutcome(StrEnum):
    RESPONSE = "response"
    TIMEOUT = "timeout"
    REFUSED = "refused"
    ERROR = "error"


# Probe rows kept per gate; older ones are dropped on insert.
PROBE_HISTORY_LIMIT = 20


@dataclass(frozen=True, slots=True)
class ProbeRecord:
    """One diagnostic probe: its request, response or timeout and the capture excerpt."""

    gate: GateId
    kind: str
    device_id: str
    endpoint_id: str
    epoch: int
    requested_at: datetime
    operator: str
    outcome: ProbeOutcome
    request_hex: str | None = None
    response_hex: str | None = None
    object_matches: bool | None = None
    echo_matches: bool | None = None
    error_code: str | None = None
    capture: dict[str, object] | None = None
    id: int | None = None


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

    def record_probe(self, record: ProbeRecord) -> int:
        """Store a probe exchange with the gate report; the gate state is never changed."""
        with self._ledger.connect() as db:
            cursor = db.execute(
                "INSERT INTO gate_probes (gate, kind, device_id, endpoint_id, epoch, requested_at, operator, "
                "outcome, request_hex, response_hex, object_matches, echo_matches, error_code, capture) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.gate.value,
                    record.kind,
                    record.device_id,
                    record.endpoint_id,
                    record.epoch,
                    record.requested_at.astimezone(UTC).isoformat(),
                    record.operator,
                    record.outcome.value,
                    record.request_hex,
                    record.response_hex,
                    _flag(record.object_matches),
                    _flag(record.echo_matches),
                    record.error_code,
                    json.dumps(record.capture) if record.capture is not None else None,
                ),
            )
            probe_id = int(cursor.lastrowid or 0)
            db.execute(
                "DELETE FROM gate_probes WHERE gate = ? AND id NOT IN "
                "(SELECT id FROM gate_probes WHERE gate = ? ORDER BY id DESC LIMIT ?)",
                (record.gate.value, record.gate.value, PROBE_HISTORY_LIMIT),
            )
        return probe_id

    def probes(self, gate: GateId | None = None) -> list[ProbeRecord]:
        """Stored probes, newest first."""
        query, args = "SELECT * FROM gate_probes", ()
        if gate is not None:
            query, args = query + " WHERE gate = ?", (gate.value,)
        with self._ledger.connect() as db:
            rows = db.execute(query + " ORDER BY id DESC", args).fetchall()
        return [_probe(row) for row in rows]


def _flag(value: bool | None) -> int | None:
    return None if value is None else int(value)


def _probe(row: sqlite3.Row) -> ProbeRecord:
    return ProbeRecord(
        id=row["id"],
        gate=GateId(row["gate"]),
        kind=row["kind"],
        device_id=row["device_id"],
        endpoint_id=row["endpoint_id"],
        epoch=row["epoch"],
        requested_at=datetime.fromisoformat(row["requested_at"]),
        operator=row["operator"],
        outcome=ProbeOutcome(row["outcome"]),
        request_hex=row["request_hex"],
        response_hex=row["response_hex"],
        object_matches=None if row["object_matches"] is None else bool(row["object_matches"]),
        echo_matches=None if row["echo_matches"] is None else bool(row["echo_matches"]),
        error_code=row["error_code"],
        capture=json.loads(row["capture"]) if row["capture"] else None,
    )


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
