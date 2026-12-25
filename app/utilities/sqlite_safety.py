#!/usr/bin/env python3
#
# app/utilities/sqlite_safety.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Fail-closed path validation for the local SQLite database files.

The encrypted admin and dispatch stores open a SQLite file by path with ``sqlite3.connect(path)``.
A path-based open is a time-of-check/time-of-use hazard: validating a file descriptor obtained
earlier (``os.open(..., O_NOFOLLOW)``) says nothing about the path SQLite itself resolves a moment
later, because a principal with write access to a parent directory can swap the final component
(symlink, rename) in between. Protecting the descriptor cannot close that window; protecting the
directory the path resolves through can.

``validated_sqlite_path`` validates the containing directory chain and the file fail closed and
returns the path only when the resolution is trustworthy:

* every directory from the database's parent up to the filesystem root must be owned by this
  process' user (or root) and must not be group- or world-writable without the sticky bit, so no
  other principal can rename or replace a component of the path, and
* if the database file already exists it must be a regular file (not a symlink, FIFO, device, or
  directory) owned by this process' user (or root) and not group- or world-writable.

Any violation raises ``UnsafeDatabasePath`` and the caller must refuse to open the database rather
than fall back to a less safe location. See the OWASP File Upload and Injection Prevention cheat
sheets for the underlying directory-trust reasoning.

This path hardening is opt-in via ``RCT_SQLITE_STRICT_PATH`` and OFF by default by operator
decision: the shipped database path sits under ``/opt`` (owner-foreign to the service user in the
reference environment), where a fail-closed default would block startup, so strict checking is
enabled per deployment rather than globally.
"""

import os
import sqlite3
import stat
from contextlib import ExitStack
from pathlib import Path

# Group- and world-writable bits: a path component carrying either lets a principal other than the
# owner replace it, which is what makes the symlink/rename swap possible.
_UNSAFE_WRITE_BITS = stat.S_IWGRP | stat.S_IWOTH

# The fail-closed SQLite path hardening (this module's directory/file trust checks, shared by both
# stores through open_hardened_sqlite) is OPT-IN. By default the path is accepted without ownership
# or permission checks, so the app runs from a developer's group-writable working tree (umask 0002)
# or a path under a non-root-owned parent such as /opt. Set RCT_SQLITE_STRICT_PATH=1 (or true/yes/on)
# to re-enable the checks for a hardened deployment.
_STRICT_PATH_ENV = "RCT_SQLITE_STRICT_PATH"


def strict_path_enabled() -> bool:
    """Whether the opt-in fail-closed path hardening should run (off unless explicitly enabled)."""
    return os.environ.get(_STRICT_PATH_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class UnsafeDatabasePath(Exception):
    """The directory or file a SQLite database would be opened from is not trustworthy.

    Raised fail closed before ``sqlite3.connect``: an owner-foreign or shared-writable parent, or a
    database path that is not a regular file, must stop the open rather than be worked around.
    """


def _is_owner_trusted(file_stat: os.stat_result) -> bool:
    """Whether ``file_stat`` is owned by this process' effective user or by root.

    root (uid 0) is accepted because a root-owned parent of a service directory is the normal case
    for a system-managed install; any other owner could tamper with the path.
    """
    return file_stat.st_uid in (os.geteuid(), 0)


def _ensure_trusted_directory(directory: Path) -> None:
    """Fail closed unless every directory from ``directory`` up to the root is a trusted directory.

    A single owner-foreign component, or a group/world-writable one without the sticky bit, anywhere
    on the path is enough for another principal to swap the final file in, so the whole chain is
    checked, not only the immediate parent. The sticky bit (S_ISVTX) makes a shared-writable
    directory safe: only a component's owner may then rename or remove it, as on ``/tmp``.
    """
    current = directory.resolve()
    while True:
        try:
            dir_stat = os.stat(current)
        except OSError as exc:
            raise UnsafeDatabasePath(
                f"database directory {current} cannot be inspected: {exc}"
            ) from exc
        if not stat.S_ISDIR(dir_stat.st_mode):
            raise UnsafeDatabasePath(
                f"database path component {current} is not a directory"
            )
        if not _is_owner_trusted(dir_stat):
            raise UnsafeDatabasePath(
                f"database directory {current} is owned by an untrusted user"
            )
        if (
            dir_stat.st_mode & _UNSAFE_WRITE_BITS
            and not dir_stat.st_mode & stat.S_ISVTX
        ):
            raise UnsafeDatabasePath(
                f"database directory {current} is group- or world-writable without the sticky bit"
            )
        parent = current.parent
        if parent == current:  # reached the filesystem root
            return
        current = parent


def _ensure_trusted_file(path: Path) -> None:
    """Fail closed unless an existing ``path`` is a regular, owner-trusted, non-shared-writable file.

    A missing file is fine — ``connect()`` creates it under the already-validated directory with a
    tight mode. A present symlink, FIFO, device node, or directory, a foreign owner, or a group/
    world-writable mode means the target is not the private database it must be.
    """
    try:
        file_stat = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise UnsafeDatabasePath(
            f"database file {path} cannot be inspected: {exc}"
        ) from exc
    if not stat.S_ISREG(file_stat.st_mode):
        raise UnsafeDatabasePath(f"database file {path} is not a regular file")
    if not _is_owner_trusted(file_stat):
        raise UnsafeDatabasePath(f"database file {path} is owned by an untrusted user")
    if file_stat.st_mode & _UNSAFE_WRITE_BITS:
        raise UnsafeDatabasePath(f"database file {path} is group- or world-writable")


def validated_sqlite_path(path: Path) -> str:
    """Validate ``path`` fail closed and return it as a string for ``sqlite3.connect``.

    Call this immediately before opening so the directory-trust check and the SQLite open are as
    close together as possible. It creates nothing and performs no write; the caller stays
    responsible for creating the parent directory with a tight mode first.

    The directory-trust and file-trust checks are OPT-IN (see ``strict_path_enabled``): they run
    only when ``RCT_SQLITE_STRICT_PATH`` is set. By default the path is returned unchecked, so a
    group-writable working tree or an owner-foreign parent such as ``/opt`` does not block startup.
    When strict mode is on, raises ``UnsafeDatabasePath`` on any untrusted parent directory or
    non-regular existing file.
    """
    if strict_path_enabled():
        _ensure_trusted_directory(path.parent)
        _ensure_trusted_file(path)
    return str(path)


def open_hardened_sqlite(path: Path) -> sqlite3.Connection:
    """Open ``path`` as a private SQLite database, fail closed, and apply the base PRAGMAs.

    Both encrypted stores share this open-and-harden skeleton: create the parent with a tight 0o700
    mode, inspect the file with ``O_PATH | O_NOFOLLOW`` and tighten its mode to 0o600, then connect by the
    directory-validated path (see ``validated_sqlite_path`` for the TOCTOU reasoning). The returned
    connection has ``row_factory = sqlite3.Row`` and ``foreign_keys``/``busy_timeout`` set. The
    caller owns the per-store ``synchronous``/WAL policy and the transaction scope.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Closing an ordinary descriptor drops POSIX locks held by this process's SQLite connections.
    # Create without opening, then inspect and chmod the checked inode through an O_PATH descriptor.
    try:
        os.mknod(path, stat.S_IFREG | 0o600)
    except FileExistsError:
        pass
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        file_stat = os.fstat(fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise UnsafeDatabasePath(f"database file {path} is not a regular file")
        if file_stat.st_mode & 0o077:
            os.chmod(f"/proc/self/fd/{fd}", 0o600)
    finally:
        os.close(fd)
    with ExitStack() as cleanup:
        db = sqlite3.connect(validated_sqlite_path(path), timeout=5)
        cleanup.callback(db.close)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 5000")
        cleanup.pop_all()  # Ownership transfers to the caller only after setup succeeds.
        return db
