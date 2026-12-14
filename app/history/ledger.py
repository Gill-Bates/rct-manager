#!/usr/bin/env python3
#
# app/history/ledger.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""SQLite ledger file of the history feature, versioned through ``PRAGMA user_version``.

Every schema change is one more entry of ``MIGRATIONS``; an entry is never edited once released.
"""

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.sqlite_safety import open_hardened_sqlite

log = logging.getLogger(__name__)

# One tuple of statements per schema version; index + 1 is the user_version it produces.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE gates (
            gate TEXT PRIMARY KEY CHECK (gate IN ('G1', 'G2', 'G3', 'G4')),
            state TEXT NOT NULL CHECK (state IN ('open', 'go', 'no_go')),
            found_at TEXT,
            operator TEXT,
            capture_ref TEXT,
            firmware TEXT,
            CHECK (state <> 'go' OR (operator IS NOT NULL AND capture_ref IS NOT NULL))
        ) STRICT""",
        "INSERT INTO gates (gate, state) VALUES ('G1', 'open'), ('G2', 'open'), ('G3', 'open'), ('G4', 'open')",
    ),
    (
        """CREATE TABLE gate_probes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            gate TEXT NOT NULL REFERENCES gates (gate),
            kind TEXT NOT NULL CHECK (kind IN ('serial', 'logger')),
            device_id TEXT NOT NULL,
            endpoint_id TEXT NOT NULL,
            epoch INTEGER NOT NULL,
            requested_at TEXT NOT NULL,
            operator TEXT NOT NULL,
            outcome TEXT NOT NULL CHECK (outcome IN ('response', 'timeout', 'refused', 'error')),
            request_hex TEXT,
            response_hex TEXT,
            object_matches INTEGER,
            echo_matches INTEGER,
            error_code TEXT,
            capture TEXT
        ) STRICT""",
    ),
    (
        """CREATE TABLE series (
            identity TEXT NOT NULL,
            object_id INTEGER NOT NULL,
            metric TEXT NOT NULL,
            family TEXT NOT NULL,
            status TEXT NOT NULL
                CHECK (status IN ('available', 'empty', 'unsupported', 'unresponsive')),
            earliest TEXT,
            latest TEXT,
            exhausted INTEGER NOT NULL CHECK (exhausted IN (0, 1)),
            cursor_before TEXT,
            resolution_seconds REAL,
            resolution_status TEXT NOT NULL CHECK (resolution_status IN ('unknown', 'measured')),
            catalog_hash TEXT NOT NULL,
            discovered_at TEXT NOT NULL,
            rediscover_at TEXT,
            failures INTEGER NOT NULL,
            retry_at TEXT,
            unset_clock_records INTEGER NOT NULL,
            rewalk INTEGER NOT NULL CHECK (rewalk IN (0, 1)),
            walk_earliest TEXT,
            walk_latest TEXT,
            PRIMARY KEY (identity, object_id)
        ) STRICT""",
        """CREATE TABLE intervals (
            identity TEXT NOT NULL,
            object_id INTEGER NOT NULL,
            start TEXT NOT NULL,
            "end" TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN (
                'PRESENT_NATIVE', 'PRESENT_ROLLUP', 'MISSING', 'PENDING',
                'EXPIRED', 'UNKNOWN', 'UNRECOVERABLE'
            )),
            reason TEXT,
            policy_version TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (identity, object_id, start)
        ) STRICT""",
        """CREATE TABLE records_open (
            identity TEXT NOT NULL,
            object_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            occurrence INTEGER NOT NULL,
            value REAL NOT NULL,
            observations INTEGER NOT NULL,
            last_seen TEXT NOT NULL,
            PRIMARY KEY (identity, object_id, timestamp, occurrence)
        ) STRICT""",
        """CREATE TABLE policy (
            version TEXT PRIMARY KEY,
            retention TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('current', 'superseded', 'pending_approval')),
            approved_at TEXT
        ) STRICT""",
        """CREATE TABLE identity_map (
            identity TEXT NOT NULL,
            device_id TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            PRIMARY KEY (identity, device_id)
        ) STRICT""",
        """CREATE TABLE findings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            identity TEXT,
            object_id INTEGER,
            detail TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('open', 'resolved'))
        ) STRICT""",
        """CREATE TABLE conflicts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            identity TEXT NOT NULL,
            object_id INTEGER NOT NULL,
            raw_timestamp TEXT NOT NULL,
            wire_values TEXT NOT NULL,
            queried_at TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('open', 'resolved'))
        ) STRICT""",
        """CREATE TABLE target (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            ledger_id TEXT NOT NULL,
            fingerprint TEXT,
            created_at TEXT NOT NULL
        ) STRICT""",
        """CREATE TABLE target_audit (
            identity TEXT NOT NULL,
            object_id INTEGER NOT NULL,
            full_at TEXT,
            incremental_at TEXT,
            cursor TEXT,
            PRIMARY KEY (identity, object_id)
        ) STRICT""",
    ),
)


class LedgerDb:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = open_hardened_sqlite(self.path)
        try:
            db.execute("PRAGMA synchronous = FULL")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def migrate(self) -> None:
        """Apply the missing migrations; a file newer than this build is refused."""
        with self.connect() as db:
            if db.execute("PRAGMA journal_mode = WAL").fetchone()[0].lower() != "wal":
                log.warning(
                    "SQLite WAL mode is unavailable; the history ledger uses the rollback journal"
                )
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise ValueError(
                    f"history ledger schema version {version} is newer than this build ({len(MIGRATIONS)})"
                )
            for target, statements in enumerate(
                MIGRATIONS[version:], start=version + 1
            ):
                db.execute("BEGIN IMMEDIATE")
                for statement in statements:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {target}")
                db.commit()
