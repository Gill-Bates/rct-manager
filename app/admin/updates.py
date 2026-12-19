#!/usr/bin/env python3
#
# app/admin/updates.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Check the latest RCT Manager release for the administration page."""

import logging
import threading
import time

from gillbates_github_release_checker import (
    ReleaseCheckError,
    ReleaseHttpStatusError,
    ReleaseNetworkError,
    fetch_latest_release,
    is_newer,
)

from app import __version__

_log = logging.getLogger(__name__)
_REPOSITORY = "Gill-Bates/rct-manager"
_CACHE_TTL = 3600
_ERROR_TTL = 60  # failures are retried soon instead of being cached for the full hour
_FORCE_MIN_INTERVAL = 30  # a forced refresh may not hit GitHub more often than this
_cache: dict | None = None
_cache_time = 0.0
_lock = threading.Lock()  # guards the cache state only
_fetch_lock = threading.Lock()  # serializes the network request


def _cached(force: bool) -> dict | None:
    """Return a copy of the cached result while it is fresh enough, else None."""
    with _lock:
        if _cache is None:
            return None
        if force:
            ttl = _FORCE_MIN_INTERVAL
        else:
            ttl = _ERROR_TTL if _cache["error"] else _CACHE_TTL
        if time.monotonic() - _cache_time < ttl:
            return _cache.copy()
    return None


def _fetch() -> dict:
    result = {
        "update_available": False,
        "current_version": __version__,
        "latest_version": None,
        "release_url": None,
        "published_at": None,
        "error": None,
    }
    try:
        release = fetch_latest_release(_REPOSITORY, user_agent=f"rct-manager/{__version__}", timeout=10.0, max_notes=0)
    except ReleaseHttpStatusError as exc:
        result["error"] = f"GitHub API error: {exc.status}"
    except ReleaseNetworkError as exc:
        _log.debug("Release check failed: %s", exc)
        result["error"] = "Network error while checking releases"
    except ReleaseCheckError as exc:
        result["error"] = f"Invalid release response: {exc}"
    else:
        result["latest_version"] = release.version
        result["release_url"] = release.html_url
        result["published_at"] = release.published_at
        result["update_available"] = is_newer(__version__, release.version)
    return result


def check_for_updates(force: bool = False) -> dict:
    """Return the latest GitHub release from a cache; a forced refresh is rate-limited too."""
    global _cache, _cache_time

    cached = _cached(force)
    if cached is not None:
        return cached
    # One request in flight at a time; waiting callers re-check the cache and share its result.
    # The state lock is never held during network I/O.
    with _fetch_lock:
        cached = _cached(force)
        if cached is not None:
            return cached
        result = _fetch()
        with _lock:
            _cache = result.copy()
            _cache_time = time.monotonic()
        return result
