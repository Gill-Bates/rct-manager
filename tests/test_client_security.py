#!/usr/bin/env python3
#
# tests/test_client_security.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Client-facing security boundaries: source address resolution, request body limit, secrets kept out of the read API."""

import json
import logging
from ipaddress import ip_network
from pathlib import Path
from types import SimpleNamespace

import pytest
from gillbates_rct_protocol.catalog import shipped_registry_path
from gillbates_rct_protocol.catalog.registry import RegistryCatalog
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, Request

from app.api.body_limit import MAX_BODY_BYTES, BodyLimitMiddleware
from app.api.middleware import RequestContextMiddleware
from app.core.errors import ConfigError
from app.security.allowlist import Allowlist
from app.security.client_ip import ClientIpResolver
from tests.api_helpers import make_settings, running_app, write_fixtures

ROOT = Path(__file__).resolve().parents[1]


FIXTURES = Path(__file__).resolve().parent / "fixtures"


SECRET = {
    "name": "wifi_password",
    "object_id": "0x14C0E627",
    "data_type": "t_string",
    "unit": "",
    "value_type": "string",
    "idempotent_write": False,
    "is_action": False,
    "preselected": False,
    "description": "wifi.password",
    "writable": True,
}


def test_shipped_files_do_not_contain_the_wifi_password() -> None:
    catalog = RegistryCatalog.from_file(shipped_registry_path())
    allowed = Allowlist.load(ROOT / "app/security/default_write_allowlist.json", catalog)
    assert "wifi_password" not in {e.name for e in catalog.entries()}
    assert allowed.entry("wifi_password") is None
    assert "wifi_authentication_method" in {
        e.name for e in catalog.entries()
    }  # an algorithm name, no secret


async def test_wifi_password_is_unknown_over_the_read_api() -> None:
    settings = make_settings(
        object_registry_path=shipped_registry_path(),
        write_allowlist_path=ROOT / "app/security/default_write_allowlist.json",
    )
    async with running_app(settings, settle=False) as h:
        single = await h.client.get("/api/v1/devices/main/metrics/wifi_password")
        batch = await h.client.get(
            "/api/v1/devices/main/metrics", params={"names": "wifi_password"}
        )
    assert single.status_code == 404 and single.json()["code"] == "unknown_metric"
    assert batch.status_code == 422


@pytest.mark.parametrize("name", ["wifi_password", "renamed_secret"])
def test_registry_with_the_wifi_password_aborts_the_start(
    tmp_path: Path, name: str
) -> None:
    raw = json.loads((FIXTURES / "objects.json").read_text(encoding="utf-8"))
    raw["entries" if "entries" in raw else "objects"].append({**SECRET, "name": name})
    path = tmp_path / "objects_read.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        RegistryCatalog.from_file(path)
    assert "secret" in exc.value.context["detail"]


def test_allowlist_with_the_wifi_password_aborts_the_start(tmp_path: Path) -> None:
    catalog = RegistryCatalog.from_file(FIXTURES / "objects.json")
    path = tmp_path / "objects_write_allowed.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [{"name": "wifi_password", "data_type": "t_string"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        Allowlist.load(path, catalog)


URL = "/api/v1/devices/main/metrics/battery_soc"


def _settings(tmp_path):
    # Without write support the PUT route does not exist and the body would never be read.
    return make_settings(enable_write_support=True, **write_fixtures(tmp_path))


async def test_oversized_content_length_is_413_before_auth_and_without_reading() -> (
    None
):
    reads = 0

    async def inner(scope, receive, send):  # pragma: no cover - must never run
        raise AssertionError("the application must not be reached")

    async def receive():
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "PUT",
        "path": URL,
        "headers": [(b"content-length", str(MAX_BODY_BYTES + 1).encode())],
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "app": SimpleNamespace(state=SimpleNamespace()),
    }
    await BodyLimitMiddleware(inner)(scope, receive, send)
    assert reads == 0 and sent[0]["status"] == 413


async def test_configured_body_limit_is_named_in_the_rejection_detail() -> None:
    """A configured max_bytes must be reported truthfully, not as the hard-coded default."""

    async def inner(scope, receive, send):  # pragma: no cover - must never run
        raise AssertionError("the application must not be reached")

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    custom = 4 * 1024
    scope = {
        "type": "http",
        "method": "PUT",
        "path": URL,
        "headers": [(b"content-length", str(custom + 1).encode())],
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "app": SimpleNamespace(state=SimpleNamespace()),
    }
    await BodyLimitMiddleware(inner, max_bytes=custom)(scope, receive, send)
    assert sent[0]["status"] == 413
    body = json.loads(
        b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    )
    assert "4 KiB" in body["detail"] and "512 KiB" not in body["detail"]
    assert body["errors"][0]["detail"] == body["detail"]


async def test_oversized_declared_body_without_token_is_413_not_401(tmp_path) -> None:
    async with running_app(_settings(tmp_path), authorize=False) as h:
        response = await h.client.put(URL, content=b"x" * (MAX_BODY_BYTES + 1))
    assert response.status_code == 413
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == "invalid_request"
    assert body["errors"][0]["parameter"] == "body"
    assert (
        response.headers["x-request-id"]
        and body["correlation_id"] == response.headers["x-request-id"]
    )


async def test_oversized_chunked_body_is_413(tmp_path, caplog) -> None:
    async def chunks():
        for _ in range(MAX_BODY_BYTES // 65536 + 2):
            yield b"x" * 65536

    async with running_app(_settings(tmp_path), authorize=False) as h:
        response = await h.client.put(URL, content=chunks())
    assert response.status_code == 413 and response.json()["code"] == "invalid_request"
    assert not any(record.levelno >= logging.ERROR and record.name == "app.access" for record in caplog.records)


@pytest.mark.parametrize("consumer", ["body", "stream"])
async def test_streaming_body_limit_completes_one_413_without_a_false_abort(consumer, caplog):
    async def inner(scope, receive, send):
        request = Request(scope, receive)
        if consumer == "body":
            await request.body()
        else:
            async for _ in request.stream():
                pass
        await send({"type": "http.response.start", "status": 200, "headers": []})

    chunks = iter([b"123", b"456"])

    async def receive():
        return {"type": "http.request", "body": next(chunks), "more_body": True}

    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "PUT",
        "path": URL,
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "app": SimpleNamespace(state=SimpleNamespace()),
    }
    with caplog.at_level(logging.DEBUG, logger="app.access"):
        await RequestContextMiddleware(BodyLimitMiddleware(inner, max_bytes=4))(scope, receive, send)
    assert [message["status"] for message in sent if message["type"] == "http.response.start"] == [413]
    assert sent[-1]["type"] == "http.response.body" and not sent[-1].get("more_body", False)
    assert json.loads(sent[-1]["body"])["code"] == "invalid_request"
    record = next(record for record in caplog.records if hasattr(record, "response_aborted"))
    assert record.status == 413 and not record.response_aborted and record.levelno == logging.WARNING


async def test_body_limit_does_not_swallow_a_real_client_disconnect():
    async def inner(scope, receive, send):
        await Request(scope, receive).body()

    async def receive():
        return {"type": "http.disconnect"}

    with pytest.raises(ClientDisconnect):
        await BodyLimitMiddleware(inner)({"type": "http", "headers": []}, receive, _noop)


async def test_body_limit_never_sends_a_second_status_after_streaming_response_started(caplog):
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await Request(scope, receive).body()

    async def receive():
        return {"type": "http.request", "body": b"oversized", "more_body": False}

    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "PUT",
        "path": URL,
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "app": SimpleNamespace(state=SimpleNamespace()),
    }
    with pytest.raises(ClientDisconnect):
        await RequestContextMiddleware(BodyLimitMiddleware(inner, max_bytes=4))(scope, receive, send)
    assert [message["status"] for message in sent if message["type"] == "http.response.start"] == [200]
    assert any(getattr(record, "response_aborted", False) for record in caplog.records)


async def test_large_legal_body_passes_the_limit(tmp_path) -> None:
    body = json.dumps({"value": "a" * (MAX_BODY_BYTES - 64)}).encode()
    assert len(body) < MAX_BODY_BYTES
    async with running_app(_settings(tmp_path), authorize=False) as h:
        response = await h.client.put(
            URL, content=body, headers={"Content-Type": "application/json"}
        )
    assert response.status_code == 401  # reached the authentication layer


def test_a_spoofed_forwarded_header_from_an_untrusted_peer_cannot_change_the_identity() -> (
    None
):
    """The rate-limit identity is the direct peer, never an attacker-controlled header, unless the
    peer is itself a configured trusted proxy. A client that is not in trusted_proxies cannot move
    its identity by sending X-Forwarded-For, so it cannot evade or impersonate a rate-limit bucket.
    """
    resolver = ClientIpResolver([ip_network("10.0.0.0/8")], "X-Forwarded-For")
    # The peer 203.0.113.5 is NOT a trusted proxy; its forged header names someone else entirely.
    headers = Headers({"X-Forwarded-For": "198.51.100.7"})
    assert (
        resolver.resolve("203.0.113.5", headers) == "203.0.113.5"
    )  # the peer, not the spoof
    # Even a header naming a trusted-proxy address does not help an untrusted peer.
    headers = Headers({"X-Forwarded-For": "10.0.0.9"})
    assert resolver.resolve("203.0.113.5", headers) == "203.0.113.5"


def test_a_configured_forwarded_header_is_ignored_when_no_proxy_is_trusted() -> None:
    """With no trusted_proxies configured every peer is untrusted, so the header is never consulted
    and the identity stays the direct peer.
    """
    resolver = ClientIpResolver([], "X-Forwarded-For")
    headers = Headers({"X-Forwarded-For": "198.51.100.7"})
    assert resolver.resolve("203.0.113.5", headers) == "203.0.113.5"


def test_two_forwarding_header_lines_are_joined_in_order() -> None:
    resolver = ClientIpResolver([ip_network("10.0.0.0/8")], "X-Forwarded-For")
    headers = Headers(
        raw=[(b"x-forwarded-for", b"203.0.113.9"), (b"x-forwarded-for", b"10.1.1.1")]
    )
    assert (
        resolver.resolve("10.0.0.1", headers) == "203.0.113.9"
    )  # the first line is not lost


@pytest.mark.parametrize("hop", ["[203.0.113.9", "203.0.113.9]", "[[203.0.113.9]]"])
def test_malformed_bracketed_forwarded_hop_uses_unknown_bucket(hop: str) -> None:
    resolver = ClientIpResolver([ip_network("10.0.0.0/8")], "X-Forwarded-For")
    headers = Headers({"X-Forwarded-For": hop})
    assert resolver.resolve("10.0.0.1", headers) == "unknown"


def test_fully_trusted_forwarding_chain_yields_the_leftmost_hop() -> None:
    """P3: a chain entirely inside trusted_proxies must not collapse to the immediate peer."""
    resolver = ClientIpResolver([ip_network("10.0.0.0/24")], "X-Forwarded-For")
    headers = Headers(raw=[(b"x-forwarded-for", b"10.0.0.10, 10.0.0.2")])
    assert resolver.resolve("10.0.0.3", headers) == "10.0.0.10"


def test_partially_trusted_forwarding_chain_yields_the_first_untrusted_hop() -> None:
    """Existing behavior must survive the fully-trusted fix: the untrusted hop closest to the origin wins."""
    resolver = ClientIpResolver([ip_network("10.0.0.0/24")], "X-Forwarded-For")
    headers = Headers(raw=[(b"x-forwarded-for", b"203.0.113.9, 10.0.0.2")])
    assert resolver.resolve("10.0.0.3", headers) == "203.0.113.9"


async def test_access_log_marks_a_response_aborted_after_the_status_was_sent(
    caplog,
) -> None:
    """P3-5: once http.response.start sent a 2xx the wire status cannot change, but if the app then
    fails mid-body the request did not succeed. The access log must record that at ERROR with
    response_aborted=True while preserving the already-sent status, so an aborted 200 is not read as
    a clean success."""

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("stream broke after the status line")

    async def receive():  # pragma: no cover - not awaited in this path
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/devices",
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "app": SimpleNamespace(state=SimpleNamespace()),
    }
    with (
        caplog.at_level(logging.DEBUG, logger="app.access"),
        pytest.raises(RuntimeError),
    ):
        await RequestContextMiddleware(inner)(scope, receive, send)

    assert sent[0]["status"] == 200  # the wire status is preserved
    record = next(
        r
        for r in caplog.records
        if r.name == "app.access" and hasattr(r, "response_aborted")
    )
    assert record.levelno == logging.ERROR
    assert record.response_aborted is True
    assert record.status == 200


async def test_access_log_level_is_unchanged_for_a_clean_response(caplog) -> None:
    """The abort path must not disturb the normal classification: a 200 that completes is logged at
    its usual level (DEBUG for a plain API GET here) with response_aborted=False."""

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def receive():  # pragma: no cover - not awaited in this path
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/health",
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "server": ("test", 80),
        "app": SimpleNamespace(state=SimpleNamespace()),
    }
    with caplog.at_level(logging.DEBUG, logger="app.access"):
        await RequestContextMiddleware(inner)(scope, receive, lambda _m: _noop())

    record = next(
        r
        for r in caplog.records
        if r.name == "app.access" and hasattr(r, "response_aborted")
    )
    assert (
        record.levelno == logging.DEBUG
        and record.response_aborted is False
        and record.status == 200
    )


async def _noop() -> None:
    return None
