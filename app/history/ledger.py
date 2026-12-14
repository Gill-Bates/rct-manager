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
