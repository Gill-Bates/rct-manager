#!/usr/bin/env python3
#
# tests/test_sqlite_safety.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Fail-closed SQLite path validation (P2-2): the shared helper both encrypted stores open through.

The admin and dispatch stores resolve the database by path in ``sqlite3.connect``, so a writable
parent directory is a TOCTOU swap vector. The hardening is opt-in via ``RCT_SQLITE_STRICT_PATH``
(so the app still starts from a developer tree or an owner-foreign parent such as ``/opt``); when it
is on, ``validated_sqlite_path`` must refuse an untrusted parent or a non-regular database file
before the open, and accept a private directory with a not-yet-created file.
"""

import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from app.utilities.sqlite_safety import (
    UnsafeDatabasePath,
    open_hardened_sqlite,
    strict_path_enabled,
    validated_sqlite_path,
)


@pytest.mark.parametrize("statement", ["PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 5000"])
@pytest.mark.parametrize("failure", [sqlite3.OperationalError, KeyboardInterrupt])
def test_open_hardened_sqlite_closes_connection_when_setup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str, failure: type[BaseException]
) -> None:
    opened = []
    connect = sqlite3.connect

    class FailingConnection(sqlite3.Connection):
        closed = False

        def execute(self, sql, *args, **kwargs):
            if sql == statement:
                raise failure("setup failed")
            return super().execute(sql, *args, **kwargs)

        def close(self):
            self.closed = True
            super().close()

    def failing_connect(*args, **kwargs):
        connection = connect(*args, **kwargs, factory=FailingConnection)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", failing_connect)
    with pytest.raises(failure, match="setup failed"):
        open_hardened_sqlite(tmp_path / "state" / "store.db")
    assert len(opened) == 1
    try:
        assert opened[0].closed
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            opened[0].execute("SELECT 1")
    finally:
        opened[0].close()


@pytest.fixture
def strict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RCT_SQLITE_STRICT_PATH", "1")
    assert strict_path_enabled()


def test_strict_mode_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default is pass-through: the hardening only runs when explicitly enabled."""
    monkeypatch.delenv("RCT_SQLITE_STRICT_PATH", raising=False)
    assert strict_path_enabled() is False


def test_without_strict_mode_an_unsafe_parent_is_returned_unchecked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off by default: even a world-writable parent is returned unchecked so startup is not blocked."""
    monkeypatch.delenv("RCT_SQLITE_STRICT_PATH", raising=False)
    db_dir = tmp_path / "shared"
    db_dir.mkdir()
    os.chmod(db_dir, 0o777)  # noqa: S103 - deliberately unsafe; must still pass when strict mode is off
    db_path = db_dir / "dispatch.db"
    assert validated_sqlite_path(db_path) == str(db_path)


def test_a_private_directory_with_a_missing_file_is_accepted(tmp_path: Path, strict: None) -> None:
    """A tight, owner-owned directory and a database file that does not exist yet is the normal
    first-start case: connect() creates the file under the validated directory."""
    db_dir = tmp_path / "state"
    db_dir.mkdir(mode=0o700)
    db_path = db_dir / "dispatch.db"
    assert validated_sqlite_path(db_path) == str(db_path)


def test_an_existing_regular_private_file_is_accepted(tmp_path: Path, strict: None) -> None:
    db_dir = tmp_path / "state"
    db_dir.mkdir(mode=0o700)
    db_path = db_dir / "dispatch.db"
    db_path.write_bytes(b"")
    os.chmod(db_path, 0o600)
    assert validated_sqlite_path(db_path) == str(db_path)


def test_a_world_writable_parent_without_the_sticky_bit_is_refused(tmp_path: Path, strict: None) -> None:
    """The core TOCTOU guard: a parent any principal can write to (and that is not sticky) lets the
    final component be swapped between the check and sqlite3.connect, so the open must fail closed."""
    db_dir = tmp_path / "shared"
    db_dir.mkdir(mode=0o777)
    os.chmod(db_dir, 0o777)  # noqa: S103 - a world-writable parent is exactly what the guard rejects
    assert not db_dir.stat().st_mode & stat.S_ISVTX
    with pytest.raises(UnsafeDatabasePath, match="sticky bit"):
        validated_sqlite_path(db_dir / "dispatch.db")


def test_a_world_writable_parent_with_the_sticky_bit_is_accepted(tmp_path: Path, strict: None) -> None:
    """A sticky shared-writable directory (as /tmp) is safe: only a component's owner may rename or
    remove it, so the swap the guard defends against cannot happen."""
    db_dir = tmp_path / "sticky"
    db_dir.mkdir()
    os.chmod(db_dir, 0o1777)  # noqa: S103 - sticky shared-writable dir (as /tmp) must be accepted
    db_path = db_dir / "dispatch.db"
    assert validated_sqlite_path(db_path) == str(db_path)


def test_a_symlinked_database_file_is_refused(tmp_path: Path, strict: None) -> None:
    """The database path must be a regular file; a symlink (the classic redirect) fails closed even
    when its target is otherwise fine."""
    db_dir = tmp_path / "state"
    db_dir.mkdir(mode=0o700)
    target = db_dir / "real.db"
    target.write_bytes(b"")
    link = db_dir / "dispatch.db"
    link.symlink_to(target)
    with pytest.raises(UnsafeDatabasePath, match="not a regular file"):
        validated_sqlite_path(link)


def test_a_group_or_world_writable_database_file_is_refused(tmp_path: Path, strict: None) -> None:
    db_dir = tmp_path / "state"
    db_dir.mkdir(mode=0o700)
    db_path = db_dir / "dispatch.db"
    db_path.write_bytes(b"")
    os.chmod(db_path, 0o666)  # noqa: S103 - a world-writable DB file is exactly what the guard rejects
    with pytest.raises(UnsafeDatabasePath, match="group- or world-writable"):
        validated_sqlite_path(db_path)


def test_open_hardened_sqlite_creates_a_private_db_with_base_pragmas(tmp_path: Path) -> None:
    """The shared open skeleton both stores use: parent 0o700, file 0o600, foreign_keys/busy_timeout
    on. The per-store synchronous policy is set by the caller, not here."""
    db_path = tmp_path / "state" / "store.db"
    db = open_hardened_sqlite(db_path)
    try:
        assert stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        assert db.row_factory is sqlite3.Row
        assert db.isolation_level == ""
        assert db.autocommit == sqlite3.LEGACY_TRANSACTION_CONTROL
        assert not db.in_transaction
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        db.close()


def test_open_hardened_sqlite_tightens_a_loosely_created_file(tmp_path: Path) -> None:
    """A database left over with a loose mode is tightened to 0o600 on open."""
    db_dir = tmp_path / "state"
    db_dir.mkdir(mode=0o700)
    db_path = db_dir / "store.db"
    db_path.write_bytes(b"")
    os.chmod(db_path, 0o644)  # intentionally loose; open_hardened_sqlite must tighten it
    db = open_hardened_sqlite(db_path)
    try:
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    finally:
        db.close()


@pytest.mark.parametrize("mode", [0o600, 0o644])
@pytest.mark.parametrize(
    ("transaction", "statement"),
    [
        ("IMMEDIATE", "UPDATE entries SET value = value + 1"),
        ("EXCLUSIVE", "SELECT value FROM entries"),
    ],
)
def test_open_hardened_sqlite_preserves_another_connections_locks(
    tmp_path: Path, mode: int, transaction: str, statement: str
) -> None:
    db_path = tmp_path / "store.db"
    holder = sqlite3.connect(db_path)
    opened = None
    try:
        assert holder.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
        holder.execute("CREATE TABLE entries (value INTEGER NOT NULL)")
        holder.execute("INSERT INTO entries VALUES (1)")
        holder.commit()
        os.chmod(db_path, mode)
        holder.execute(f"BEGIN {transaction}")
        holder.execute("UPDATE entries SET value = 2")
        opened = open_hardened_sqlite(db_path)
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        assert holder.in_transaction
        # A separate interpreter observes kernel locks, not SQLite's same-process lock bookkeeping.
        probe = """
import sqlite3
import sys

db = sqlite3.connect(sys.argv[1], timeout=0)
try:
    try:
        db.execute(sys.argv[2]).fetchall()
        db.commit()
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
            raise
        print("locked")
    else:
        print(db.execute("SELECT value FROM entries").fetchone()[0])
finally:
    db.close()
"""
        blocked = subprocess.run(
            [sys.executable, "-c", probe, str(db_path), statement],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        assert blocked.stdout.strip() == "locked"
        holder.commit()
        released = subprocess.run(
            [sys.executable, "-c", probe, str(db_path), statement],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        assert released.stdout.strip() == ("3" if transaction == "IMMEDIATE" else "2")
        assert holder.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        if opened is not None:
            opened.close()
        holder.close()


@pytest.mark.parametrize("nested", [False, True])
def test_open_hardened_sqlite_rejects_an_untrusted_parent_in_strict_mode(
    tmp_path: Path, strict: None, nested: bool
) -> None:
    """Strict mode routes the open through validated_sqlite_path, so an untrusted parent fails
    closed before sqlite3.connect for both stores alike."""
    db_dir = tmp_path / "shared"
    db_dir.mkdir(mode=0o777)
    os.chmod(db_dir, 0o777)  # noqa: S103 - a world-writable parent is exactly what the guard rejects
    if nested:
        db_dir = db_dir / "private"
        db_dir.mkdir(mode=0o700)
    with pytest.raises(UnsafeDatabasePath):
        open_hardened_sqlite(db_dir / "store.db")


@pytest.mark.parametrize("strict_mode", ["0", "1"])
@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory"])
def test_open_hardened_sqlite_rejects_non_regular_files_without_changing_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strict_mode: str, kind: str
) -> None:
    monkeypatch.setenv("RCT_SQLITE_STRICT_PATH", strict_mode)
    target = tmp_path / "target"
    target.write_bytes(b"unchanged")
    os.chmod(target, 0o644)
    db_path = tmp_path / "store.db"
    if kind == "symlink":
        db_path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(db_path, 0o644)
    else:
        db_path.mkdir(mode=0o755)
    before = db_path.lstat()
    with pytest.raises(UnsafeDatabasePath, match="not a regular file"):
        open_hardened_sqlite(db_path)
    after = db_path.lstat()
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert target.read_bytes() == b"unchanged"
