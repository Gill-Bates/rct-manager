#!/usr/bin/env python3
#
# tests/test_updates.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Release check of the administration page on top of gillbates-github-release-checker."""

import functools
import json
import types

import pytest
from gillbates_github_release_checker import ReleaseHttpStatusError, fetch_latest_release

from app.admin import updates

_VALID = "https://github.com/Gill-Bates/rct-manager/releases/tag/v1.1.0"


def _release_from(payload: dict):
    def transport(url: str, user_agent: str, /) -> bytes:
        return json.dumps(payload).encode()

    return functools.partial(fetch_latest_release, transport=transport)


@pytest.mark.parametrize("tag", ["garbage", "1.2.3_junk", "v", ""])
def test_fetch_rejects_an_unparseable_release_tag(tag: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tag GitHub returns that does not parse must not be stored as latest_version."""
    payload = {"tag_name": tag, "html_url": _VALID, "published_at": "2026-10-01T12:00:00Z"}
    monkeypatch.setattr(updates, "fetch_latest_release", _release_from(payload))
    result, _ = updates._fetch()
    assert result["latest_version"] is None
    assert result["update_available"] is False
    assert result["error"].startswith("Invalid release response")


def test_a_newer_release_is_reported_with_its_url(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"tag_name": "v99.0.0", "html_url": _VALID, "published_at": "2026-10-01T12:00:00Z"}
    monkeypatch.setattr(updates, "fetch_latest_release", _release_from(payload))
    result, _ = updates._fetch()
    assert (result["latest_version"], result["update_available"], result["release_url"]) == ("99.0.0", True, _VALID)
    assert result["error"] is None


@pytest.mark.parametrize(
    "html_url",
    [
        None,
        123,
        "javascript:alert(1)",
        "http://github.com/Gill-Bates/rct-manager/releases/tag/v1.1.0",
        "https://evil.example/Gill-Bates/rct-manager/releases/tag/v1.1.0",
        "https://github.com.evil.example/Gill-Bates/rct-manager/releases/tag/v1.1.0",
        "https://github.com/other/repo/releases/tag/v1.1.0",
    ],
)
def test_a_release_url_outside_the_allowlist_is_dropped(html_url: object, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"tag_name": "v99.0.0", "html_url": html_url}
    monkeypatch.setattr(updates, "fetch_latest_release", _release_from(payload))
    assert updates._fetch()[0]["release_url"] is None


def test_the_current_version_is_not_an_update(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"tag_name": f"v{updates.__version__}"}
    monkeypatch.setattr(updates, "fetch_latest_release", _release_from(payload))
    assert updates._fetch()[0]["update_available"] is False


@pytest.mark.parametrize(("current", "latest", "newer", "prerelease", "available"), [
    ("1.2.0-rc1", "1.2.0", False, True, True),
    ("1.3.0", "1.2.0", True, False, False),
    ("1.3.0-rc1", "1.2.0", True, True, False),
    ("1.2.0", "1.2.0", False, False, False),
])
def test_release_comparison_is_projected_for_the_browser(monkeypatch, current, latest, newer, prerelease, available):
    monkeypatch.setattr(updates, "__version__", current)
    monkeypatch.setattr(updates, "fetch_latest_release", _release_from({"tag_name": latest}))
    result, _ = updates._fetch()
    assert result["current_is_newer"] is newer
    assert result["current_is_prerelease"] is prerelease
    assert result["update_available"] is available


def test_a_redirect_is_not_followed_and_reported_as_a_status_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The library transport refuses redirects, so a bounce to an internal host never happens."""

    def transport(url: str, user_agent: str, /) -> bytes:
        raise ReleaseHttpStatusError(302)

    monkeypatch.setattr(updates, "fetch_latest_release", functools.partial(fetch_latest_release, transport=transport))
    assert updates._fetch()[0]["error"] == "GitHub API error: 302"


def test_a_network_failure_is_reported_without_details(monkeypatch: pytest.MonkeyPatch) -> None:
    def transport(url: str, user_agent: str, /) -> bytes:
        raise OSError("connection refused")

    monkeypatch.setattr(updates, "fetch_latest_release", functools.partial(fetch_latest_release, transport=transport))
    assert updates._fetch()[0]["error"] == "Network error while checking releases"


@pytest.mark.parametrize(
    ("status", "retry_after", "force", "hold"),
    [
        (403, None, False, 900),
        (403, None, True, 900),
        (429, None, False, 900),
        (429, None, True, 900),
        (403, 1800.0, False, 1800),
        (429, 120.0, True, 120),
        (429, 0.0, False, 60),
        (429, 0.0, True, 30),
        (500, None, False, 60),
        (500, None, True, 30),
    ],
)
def test_a_failed_check_is_not_repeated_before_its_hold_time(
    status: int, retry_after: float | None, force: bool, hold: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rate-limit refusal holds as long as GitHub asks, else 15 minutes, also against forced refreshes."""
    calls = []
    now = [1000.0]

    def transport(url: str, user_agent: str, /) -> bytes:
        calls.append(url)
        raise ReleaseHttpStatusError(status, retry_after=retry_after)

    monkeypatch.setattr(updates, "fetch_latest_release", functools.partial(fetch_latest_release, transport=transport))
    monkeypatch.setattr(updates, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(updates, "_cache", None)
    monkeypatch.setattr(updates, "_cache_time", 0.0)
    monkeypatch.setattr(updates, "_rate_limit_hold", None)

    updates.check_for_updates()
    now[0] += hold - 1
    assert updates.check_for_updates(force=force)["error"] == f"GitHub API error: {status}"
    assert len(calls) == 1
    now[0] += 1
    updates.check_for_updates(force=force)
    assert len(calls) == 2
