#!/usr/bin/env python3
#
# tests/test_updates.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Release check of the administration page on top of gillbates-github-release-checker."""

import functools
import json

import pytest
from gillbates_github_release_checker import ReleaseHttpStatusError, fetch_latest_release

from app.admin import updates

_VALID = "https://github.com/Gill-Bates/rct-manager/releases/tag/v1.1.0"


def _release_from(payload: dict):
    def transport(url: str, user_agent: str, /) -> bytes:
        return json.dumps(payload).encode()

    return functools.partial(fetch_latest_release, transport=transport)


@pytest.mark.parametrize("tag", ["garbage", "1.2.3-invalid-junk", "v", ""])
def test_fetch_rejects_an_unparseable_release_tag(tag: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tag GitHub returns that does not parse must not be stored as latest_version."""
    payload = {"tag_name": tag, "html_url": _VALID, "published_at": "2026-10-01T12:00:00Z"}
    monkeypatch.setattr(updates, "fetch_latest_release", _release_from(payload))
    result = updates._fetch()
    assert result["latest_version"] is None
    assert result["update_available"] is False
    assert result["error"].startswith("Invalid release response")


def test_a_newer_release_is_reported_with_its_url(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"tag_name": "v99.0.0", "html_url": _VALID, "published_at": "2026-10-01T12:00:00Z"}
    monkeypatch.setattr(updates, "fetch_latest_release", _release_from(payload))
    result = updates._fetch()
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
    assert updates._fetch()["release_url"] is None


def test_the_current_version_is_not_an_update(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"tag_name": f"v{updates.__version__}"}
    monkeypatch.setattr(updates, "fetch_latest_release", _release_from(payload))
    assert updates._fetch()["update_available"] is False


def test_a_redirect_is_not_followed_and_reported_as_a_status_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """The library transport refuses redirects, so a bounce to an internal host never happens."""

    def transport(url: str, user_agent: str, /) -> bytes:
        raise ReleaseHttpStatusError(302)

    monkeypatch.setattr(updates, "fetch_latest_release", functools.partial(fetch_latest_release, transport=transport))
    assert updates._fetch()["error"] == "GitHub API error: 302"


def test_a_network_failure_is_reported_without_details(monkeypatch: pytest.MonkeyPatch) -> None:
    def transport(url: str, user_agent: str, /) -> bytes:
        raise OSError("connection refused")

    monkeypatch.setattr(updates, "fetch_latest_release", functools.partial(fetch_latest_release, transport=transport))
    assert updates._fetch()["error"] == "Network error while checking releases"
