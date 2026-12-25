#!/usr/bin/env python3
#
# app/admin/updates.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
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
    is_stable,
    parse_version,
)

from app import __version__

_log = logging.getLogger(__name__)
_REPOSITORY = "Gill-Bates/rct-manager"
_CACHE_TTL = 3600
_ERROR_TTL = 60  # failures are retried soon instead of being cached for the full hour
_RATE_LIMIT_TTL = 900  # hold for a 403/429 answer that names no retry time
_FORCE_MIN_INTERVAL = 30  # a forced refresh may not hit GitHub more often than this
_cache: dict | None = None
_cache_time = 0.0
_rate_limit_hold: float | None = None  # GitHub refused the request; also binds forced refreshes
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
        if _rate_limit_hold is not None:
            ttl = max(ttl, _rate_limit_hold)
        if time.monotonic() - _cache_time < ttl:
            return _cache.copy()
    return None


def _fetch() -> tuple[dict, float | None]:
    """Return the result and, after a 403 or 429, the seconds to wait before asking again."""
    hold = None
    result = {
        "update_available": False,
        "current_is_newer": False,
        "current_is_prerelease": parse_version(__version__) is not None and not is_stable(__version__),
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
        if exc.status in (403, 429):
            hold = _RATE_LIMIT_TTL if exc.retry_after is None else exc.retry_after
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
        result["current_is_newer"] = is_newer(release.version, __version__)
    return result, hold


def check_for_updates(force: bool = False) -> dict:
    """Return the latest GitHub release from a cache; a forced refresh is rate-limited too."""
    global _cache, _cache_time, _rate_limit_hold

    cached = _cached(force)
    if cached is not None:
        return cached
    # One request in flight at a time; waiting callers re-check the cache and share its result.
    # The state lock is never held during network I/O.
    with _fetch_lock:
        cached = _cached(force)
        if cached is not None:
            return cached
        result, hold = _fetch()
        with _lock:
            _cache = result.copy()
            _cache_time = time.monotonic()
            _rate_limit_hold = hold
        return result
