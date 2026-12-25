#!/usr/bin/env python3
#
# tests/test_export_pusher.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Push export against a local fake HTTP server (failures stay contained) and line protocol formatting."""

import asyncio
import json
import math
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from gillbates_influxdb_client import InfluxDBClient
from gillbates_questdb_client import (
    QuestDBConfigError,
    QuestDBQueryError,
    QuestDBResponseTooLargeError,
    QuestDBStatementTooLongError,
    QuestDBWriteError,
)
from gillbates_tsdb_sqlite import TS_MAX, InvalidPointError, open_store

from app.core.config import DbType, Settings
from app.export.buffer import MAX_PAYLOAD_BYTES, REPLAY_RECORDS
from app.export.internal import DAY_US, MAX_CAPTURE_SAMPLES, InternalMetricsStore
from app.export.lineprotocol import batches, build_lines
from app.export.pusher import MAX_BACKOFF_SECONDS, PushError, PushExporter, influxdb_config, to_push_error
from app.observability.exporter import MetricsExporter, _labels
from app.observability.stats import ServiceCounters

BASE = {"devices": "wr1=10.0.0.5:8899"}


class _Server:
    def __init__(self, status: int = 204) -> None:
        self.status, self.requests = status, []
        self.location = None
        self.body = b"denied"
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, body: bytes = b"", status: int | None = None) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                outer.requests.append(
                    (
                        self.command,
                        self.path,
                        dict(self.headers),
                        self.rfile.read(length).decode(),
                    )
                )
                self.send_response(status or outer.status)
                self.send_header("Content-Length", str(len(body)))
                if outer.location is not None:
                    self.send_header("Location", outer.location)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                self._answer(outer.body if outer.status >= 400 else b"")

            def do_GET(self) -> None:
                self._answer(json.dumps({"dataset": []}).encode(), 200)

            def log_message(self, *args) -> None:
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _Metrics:
    def collect(self):
        return [("rct_grid_power", {"device": "main"}, 12.5)]


class _Clock:
    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)

    def monotonic(self) -> float:
        return 0.0

    async def sleep(self, seconds: float) -> None:
        return None


@pytest.fixture
def server():
    srv = _Server()
    yield srv
    srv.close()


@pytest.fixture(autouse=True)
def _isolated_buffer_path(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_DB_PATH", str(tmp_path / "rct.db"))


def _exporter(**kwargs) -> tuple[PushExporter, ServiceCounters]:
    stats = ServiceCounters(export_enabled=True)
    return (
        PushExporter(
            Settings(_env_file=None, **BASE, **kwargs), _Metrics(), stats, _Clock()
        ),
        stats,
    )


INFLUX = {
    "db_type": "influxdb_v2",
    "influxdb_token": "tok",
    "influxdb_organization": "my org",
    "influxdb_bucket": "b",
}


async def test_influxdb_write_success(server) -> None:
    exporter, stats = _exporter(**INFLUX, influxdb_hostname=server.url)
    assert await exporter.cycle() == 30
    method, path, headers, body = server.requests[0]
    assert method == "POST" and urlsplit(path).path == "/api/v2/write"
    assert parse_qs(urlsplit(path).query) == {"org": ["my org"], "bucket": ["b"], "precision": ["ns"]}
    assert headers["Authorization"] == "Token tok"
    assert body.startswith("rct,device=main rct_grid_power=12.5 ")
    assert (stats.export_success, stats.export_failures) == (
        1,
        0,
    ) and stats.export_last_success_unix


async def test_the_injected_clock_drives_the_wire_timestamp_and_last_success(
    server,
) -> None:
    """P3: the exporter must take wall-clock time from the injected Clock, not time.time*(), so a
    test clock drives both the on-wire datapoint timestamp and export_last_success_unix.
    """

    class FixedClock:
        moment = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)

        def now(self) -> datetime:
            return self.moment

        def monotonic(self) -> float:
            return 0.0

        async def sleep(self, seconds: float) -> None:
            return None

    clock = FixedClock()
    expected_ns = round(clock.moment.timestamp() * 1_000_000_000)
    stats = ServiceCounters(export_enabled=True)
    exporter = PushExporter(
        Settings(_env_file=None, **BASE, **INFLUX, influxdb_hostname=server.url),
        _Metrics(),
        stats,
        clock,
    )
    assert await exporter.cycle() == 30
    _, _, _, body = server.requests[0]
    assert body.rstrip("\n").endswith(f" {expected_ns}")
    assert stats.export_last_success_unix == clock.moment.timestamp()


async def test_auth_failure_backs_off_without_raising(server) -> None:
    server.status = 401
    exporter, stats = _exporter(**INFLUX, influxdb_hostname=server.url)
    first = await exporter.cycle()
    second = await exporter.cycle()
    assert stats.export_failures == 2 and stats.export_success == 0
    assert first == second == MAX_BACKOFF_SECONDS
    assert len(server.requests) == 2


@pytest.mark.parametrize(
    ("status", "expected_delay"),
    [(400, MAX_BACKOFF_SECONDS), (408, 60), (425, MAX_BACKOFF_SECONDS), (429, 60), (503, 60)],
)
async def test_http_failure_retry_delay(server, status, expected_delay) -> None:
    server.status = status
    exporter, stats = _exporter(**INFLUX, influxdb_hostname=server.url)
    assert await exporter.cycle() == expected_delay
    assert stats.export_failures == 1
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [200, 202])
async def test_unconfirmed_2xx_does_not_record_export_success(server, status) -> None:
    server.status = status
    exporter, stats = _exporter(**INFLUX, influxdb_hostname=server.url)
    assert await exporter.cycle() == MAX_BACKOFF_SECONDS
    assert (stats.export_success, stats.export_failures, stats.export_last_success_unix) == (0, 1, None)
    assert len(server.requests) == 1


@pytest.mark.parametrize("status", [302, 307])
async def test_redirect_never_forwards_credentials(server, status) -> None:
    destination = _Server()
    try:
        server.status = status
        server.location = destination.url + "/api/v2/write"
        exporter, stats = _exporter(**INFLUX, influxdb_hostname=server.url)
        assert await exporter.cycle() == MAX_BACKOFF_SECONDS
        assert stats.export_failures == 1 and stats.export_success == 0
        assert len(server.requests) == 1
        assert destination.requests == []
    finally:
        destination.close()


@pytest.mark.parametrize("status", [400, 401, 404, 503])
async def test_response_cannot_echo_credentials_into_logs(server, status, caplog) -> None:
    server.status = status
    server.body = b"Token tok\r\nforged log entry"
    exporter, stats = _exporter(**INFLUX, influxdb_hostname=server.url)
    await exporter.cycle()
    assert stats.export_failures == 1
    assert f"HTTP {status}" in caplog.text
    assert "tok" not in caplog.text and "forged log entry" not in caplog.text


@pytest.mark.parametrize(
    ("hostname", "options", "https", "verify"),
    [
        ("http://influx.example:8086", {"influxdb_allow_plaintext_credentials": True}, False, True),
        ("https://influx.example", {"influxdb_verify_tls": False}, True, False),
        ("https://influx.example", {}, True, True),
    ],
)
def test_existing_explicit_transport_modes_are_preserved(hostname, options, https, verify) -> None:
    settings = Settings(_env_file=None, **BASE, **INFLUX, influxdb_hostname=hostname, **options)
    config = influxdb_config(settings)
    assert config.base_url == settings.export_endpoint().base_url
    assert config.https is https and config.verify_certificate is verify
    assert config.httpx_timeout().connect == config.httpx_timeout().read == 10


@pytest.mark.parametrize("failure", [False, True])
async def test_worker_closes_transport_on_success_and_failure(monkeypatch, failure, caplog) -> None:
    transports = []

    class Transport(httpx2.BaseTransport):
        closed = False
        requests = 0

        def handle_request(self, request):
            self.requests += 1
            if failure:
                raise httpx2.ConnectError("Token tok\nconnection failed", request=request)
            return httpx2.Response(204)

        def close(self):
            self.closed = True

    class Client(InfluxDBClient):
        def __init__(self, config, **kwargs):
            transport = Transport()
            transports.append(transport)
            super().__init__(config, transport=transport, **kwargs)

    monkeypatch.setattr("app.export.pusher.InfluxDBClient", Client)
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    assert await exporter.cycle() == (60 if failure else 30)
    assert (stats.export_success, stats.export_failures) == (int(not failure), int(failure))
    assert len(transports) == 1 and transports[0].closed and transports[0].requests == 1
    assert "tok" not in caplog.text


async def test_cancelled_worker_closes_its_own_client_before_replacement_finishes(monkeypatch) -> None:
    started, release, closed = threading.Event(), threading.Event(), threading.Event()
    requests = []
    transports = []

    class Transport(httpx2.BaseTransport):
        def __init__(self):
            self.first = not transports
            transports.append(self)

        def handle_request(self, request):
            requests.append(request)
            if len(requests) == 1:
                started.set()
                if not release.wait(5):
                    raise TimeoutError("test worker was not released")
            return httpx2.Response(204)

        def close(self):
            if self.first:
                closed.set()

    class Client(InfluxDBClient):
        def __init__(self, config, **kwargs):
            super().__init__(config, transport=Transport(), **kwargs)

    monkeypatch.setattr("app.export.pusher.InfluxDBClient", Client)
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")

    class ManyMetrics:
        def collect(self):
            return [("rct_grid_power", {"device": str(i)}, 12.5) for i in range(501)]

    exporter._exporter = ManyMetrics()
    original = exporter._push_lines
    stops = []

    def send(lines, stop):
        stops.append(stop)
        return original(lines, stop)

    monkeypatch.setattr(exporter, "_push_lines", send)
    task = asyncio.create_task(exporter.cycle())
    try:
        assert await asyncio.to_thread(started.wait, 5), "worker did not start"
        task.cancel()
        await _until(lambda: stops[0].is_set())
        assert not task.done(), "cancellation returned before its network worker finished"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set(), "cancelled task returned before its client closed"
        assert len(requests) == 1
        replacement, replacement_stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
        assert await replacement.cycle() == 30
        assert replacement_stats.export_success == 3
        assert await asyncio.to_thread(closed.wait, 5), "cancelled worker did not close"
        assert (stats.export_success, stats.export_failures, stats.export_last_success_unix) == (0, 0, None)
        assert len(requests) == 4
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_server_down_does_not_crash() -> None:
    srv = _Server()
    url = srv.url
    srv.close()
    exporter, stats = _exporter(**INFLUX, influxdb_hostname=url)
    assert await exporter.cycle() > 30
    assert stats.export_failures == 1


@pytest.fixture
def client_transport(monkeypatch):
    requests = []
    response = {"status": 204}

    def handle(request):
        requests.append(request)
        return httpx2.Response(response["status"], text=response.get("body", ""))

    class Client(InfluxDBClient):
        def __init__(self, config, **kwargs):
            super().__init__(config, transport=httpx2.MockTransport(handle), **kwargs)

    monkeypatch.setattr("app.export.pusher.InfluxDBClient", Client)
    return requests, response


async def test_outage_replays_three_captures_fifo_after_exporter_recreation(client_transport) -> None:
    from tests.conftest import ManualClock

    requests, response = client_transport
    response["status"] = 503
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    clock = exporter._clock = ManualClock()
    expected = []
    for _ in range(3):
        expected.append(f"rct,device=main rct_grid_power=12.5 {round(clock.now().timestamp() * 1_000_000_000)}\n")
        assert await exporter.cycle() >= 60
        clock.advance(30)
    assert stats.export_buffer_records == 3 and stats.export_buffer_available
    assert stats.export_buffer_bytes == sum(len(body) for body in expected)
    with open_store(exporter._outbox.path) as store:
        assert [record.payload.decode() for record in store.read_records()] == expected
        assert store.record_stats().dropped_total == 0
    replacement, restored = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    replacement._exporter.collect = list
    response["status"] = 204
    requests.clear()
    assert await replacement.cycle() == 30
    assert [request.content.decode() for request in requests] == expected
    assert restored.export_buffer_records == 0 and restored.export_success == 3


async def test_a_new_process_drains_persisted_records_with_original_timestamp(server) -> None:
    server.status = 503
    exporter, _ = _exporter(**INFLUX, influxdb_hostname=server.url)
    assert await exporter.cycle() == 60
    expected = server.requests[0][3]
    server.status = 204
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-c",
            (
                "import asyncio, sys; from tests.test_export_pusher import _exporter, INFLUX; "
                "e, s = _exporter(**INFLUX, influxdb_hostname=sys.argv[1]); e._exporter.collect = list; "
                "asyncio.run(e.cycle()); assert s.export_success == 1 and s.export_buffer_records == 0"
            ),
            server.url,
        ],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert server.requests[-1][3] == expected
    with open_store(exporter._outbox.path) as store:
        assert store.record_stats().rows == 0


def test_exporter_replacement_does_not_report_the_previous_target_status() -> None:
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    stats.export_buffer_available = True
    stats.export_buffer_records = 3
    stats.export_buffer_bytes = 999
    stats.export_last_success_unix = 123
    PushExporter(exporter._settings, _Metrics(), stats, _Clock())
    assert stats.export_buffer_available is None and stats.export_last_success_unix is None
    assert stats.export_buffer_records == stats.export_buffer_bytes == 0


async def test_partial_replay_acknowledges_only_confirmed_prefix(client_transport) -> None:
    requests, response = client_transport
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    exporter._exporter.collect = lambda: [("rct_grid_power", {"device": str(i)}, 1.0) for i in range(501)]
    original = exporter._push_lines

    def send(lines, stop):
        response["status"] = 204 if not requests else 503
        original(lines, stop)

    exporter._push_lines = send
    assert await exporter.cycle() == 60
    assert stats.export_success == 1 and stats.export_buffer_records == 1
    with open_store(exporter._outbox.path) as store:
        remaining = store.read_records()
        assert len(remaining) == 1 and remaining[0].payload == requests[1].content
    exporter._exporter.collect = list
    exporter._push_lines = original
    response["status"] = 204
    assert await exporter.cycle() == 30
    assert requests[-1].content == remaining[0].payload
    assert stats.export_buffer_records == 0 and stats.export_success == 2


async def test_partial_write_preserves_entire_original_record_in_quarantine(client_transport) -> None:
    requests, response = client_transport
    response.update(status=400, body="partial write: field type conflict")
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    exporter._exporter.collect = lambda: [("rct_grid_power", {"device": str(i)}, 1.0) for i in range(2)]
    assert await exporter.cycle() == 30
    assert stats.export_buffer_records == 0 and stats.export_success == 0 and stats.export_failures == 1
    with open_store(exporter._outbox.rejected_path) as store:
        assert [record.payload for record in store.read_records()] == [requests[0].content]
        assert store.record_stats().dropped_total == 0
    exporter._exporter.collect = list
    response["status"] = 204
    assert await exporter.cycle() == 30
    assert len(requests) == 1 and stats.export_success == 0


@pytest.mark.parametrize(
    ("status", "body"),
    [(400, "points beyond retention policy"), (400, "unable to parse"), (413, "too large")],
)
async def test_quarantine_unblocks_recent_metrics_without_losing_rejected_payload(monkeypatch, status, body) -> None:
    requests = []

    def handle(request):
        requests.append(request)
        return httpx2.Response(status if len(requests) == 1 else 204, text=body)

    class Client(InfluxDBClient):
        def __init__(self, config, **kwargs):
            super().__init__(config, transport=httpx2.MockTransport(handle), **kwargs)

    monkeypatch.setattr("app.export.pusher.InfluxDBClient", Client)
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    old, recent = b"rct value=1.0 123\n", b"rct value=2.0 456\n"
    exporter._outbox.enqueue([])
    with open_store(exporter._outbox.path) as store:
        store.enqueue_records([old, recent])
    exporter._exporter.collect = list
    assert await exporter.cycle() == 30
    assert [request.content for request in requests] == [old, recent]
    assert stats.export_success == 1 and stats.export_failures == 1 and stats.export_buffer_records == 0
    assert exporter.rejected_status.rows == 1 and exporter.rejected_status.payload_bytes == len(old)
    assert stats.export_buffer_rejected_records == 1 and stats.export_buffer_rejected_bytes == len(old)
    with open_store(exporter._outbox.rejected_path) as store:
        assert [record.payload for record in store.read_records()] == [old]
        assert store.record_stats().dropped_total == 0
    with open_store(exporter._outbox.path) as store:
        assert store.record_stats().rows == store.record_stats().dropped_total == 0


@pytest.mark.parametrize("status", [200, 202, 302, 400, 401, 403, 404, 422])
async def test_recoverable_target_and_unclassified_errors_hold_active_head(client_transport, status) -> None:
    requests, response = client_transport
    response["status"] = status
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    assert await exporter.cycle() == MAX_BACKOFF_SECONDS
    assert stats.export_success == 0 and stats.export_buffer_records == 1
    assert exporter.rejected_status.rows == 0
    with open_store(exporter._outbox.path) as store:
        assert store.read_records()[0].payload == requests[0].content


@pytest.mark.parametrize("failure", ["quarantine", "acknowledge"])
async def test_failed_quarantine_copy_or_active_ack_never_loses_payload(client_transport, monkeypatch, failure) -> None:
    from app.export.buffer import MetricsBufferError

    requests, response = client_transport
    response.update(status=400, body="points beyond retention policy")
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    original_open = exporter._outbox._open
    original_ack = exporter._outbox.acknowledge
    assert await exporter._capture()

    def fail_open(path=None):
        if path == exporter._outbox.rejected_path:
            raise OSError("disk full")
        return original_open(path)

    def fail_ack(seq):
        raise MetricsBufferError("metrics buffer acknowledgement failed")

    monkeypatch.setattr(
        exporter._outbox,
        "_open" if failure == "quarantine" else "acknowledge",
        fail_open if failure == "quarantine" else fail_ack,
    )
    assert await exporter._drain() == 60
    assert stats.export_buffer_available is False and stats.export_success == 0
    with open_store(exporter._outbox.path) as store:
        assert [record.payload for record in store.read_records()] == [requests[0].content]
    monkeypatch.setattr(exporter._outbox, "_open", original_open)
    monkeypatch.setattr(exporter._outbox, "acknowledge", original_ack)
    exporter._exporter.collect = list
    assert await exporter.cycle() == 30
    with open_store(exporter._outbox.rejected_path) as store:
        records = store.read_records()
        assert len(records) == (1 if failure == "quarantine" else 2)
        assert all(record.payload == requests[0].content for record in records)
        assert store.record_stats().dropped_total == 0
    assert stats.export_buffer_records == 0


async def test_failed_quarantine_status_cannot_mark_buffer_available(client_transport, monkeypatch) -> None:
    from app.export.buffer import MetricsBufferError

    requests, _ = client_transport
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")

    def fail():
        raise MetricsBufferError("rejected metrics status is unavailable")

    monkeypatch.setattr(exporter._outbox, "rejected_stats", fail)
    stats.export_buffer_rejected_records = 2
    stats.export_buffer_rejected_bytes = 99
    assert await exporter.cycle() == 60
    assert stats.export_buffer_available is False and requests == []
    assert (stats.export_buffer_rejected_records, stats.export_buffer_rejected_bytes) == (2, 99)
    with open_store(exporter._outbox.path) as store:
        assert store.record_stats().rows == 1


async def test_failed_acknowledgement_retains_confirmed_payload(client_transport, monkeypatch) -> None:
    from app.export.buffer import MetricsBufferError

    requests, _ = client_transport
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    original = exporter._outbox.acknowledge

    def fail(seq):
        raise MetricsBufferError("metrics buffer acknowledgement failed")

    monkeypatch.setattr(exporter._outbox, "acknowledge", fail)
    assert await exporter.cycle() == 60
    assert len(requests) == 1 and stats.export_buffer_records == 1
    assert stats.export_buffer_available is False
    monkeypatch.setattr(exporter._outbox, "acknowledge", original)
    exporter._exporter.collect = list
    assert await exporter.cycle() == 30
    assert requests[0].content == requests[1].content
    assert stats.export_buffer_records == 0


async def test_token_rotation_preserves_queue_but_target_changes_do_not_drain_it(client_transport) -> None:
    requests, response = client_transport
    response["status"] = 401
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    assert await exporter.cycle() == MAX_BACKOFF_SECONDS
    assert stats.export_buffer_records == 1
    rotated, recovered = _exporter(**{**INFLUX, "influxdb_token": "rotated"}, influxdb_hostname="http://localhost:8086")
    assert rotated._outbox.path == exporter._outbox.path
    for options in ({"influxdb_bucket": "other"}, {"influxdb_hostname": "http://localhost:9000"}):
        changed, _ = _exporter(**{**INFLUX, "influxdb_hostname": "http://localhost:8086", **options})
        assert changed._outbox.path != exporter._outbox.path
        changed._exporter.collect = list
        before = len(requests)
        assert await changed.cycle() == 30
        assert len(requests) == before
    rotated._exporter.collect = list
    response["status"] = 204
    assert await rotated.cycle() == 30
    assert requests[-1].headers["Authorization"] == "Token rotated"
    assert recovered.export_success == 1 and recovered.export_buffer_records == 0


async def test_failed_persistence_never_sends_and_keeps_last_known_counts(client_transport, monkeypatch) -> None:
    requests, _ = client_transport
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    assert await exporter._capture()
    known = (stats.export_buffer_records, stats.export_buffer_bytes)

    def fail():
        raise OSError("disk full")

    monkeypatch.setattr(exporter._outbox, "_open", fail)
    assert await exporter.cycle() == 60
    assert requests == [] and stats.export_buffer_available is False
    assert (stats.export_buffer_records, stats.export_buffer_bytes) == known
    assert stats.export_success == 0


async def test_large_payloads_split_at_lines_without_dropping_and_replay_is_bounded(client_transport) -> None:
    requests, _ = client_transport
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    lines = [f"rct,device={'x' * 150000}{i} value=1.0 123" for i in range(REPLAY_RECORDS + 2)]
    exporter._outbox.enqueue(lines)
    exporter._exporter.collect = list
    assert await exporter.cycle() == 1
    assert len(requests) == REPLAY_RECORDS and stats.export_buffer_records == 2
    assert all(len(request.content) <= MAX_PAYLOAD_BYTES for request in requests)
    assert await exporter.cycle() == 30
    assert b"".join(request.content for request in requests) == ("\n".join(lines) + "\n").encode()
    assert stats.export_buffer_records == 0


async def test_oversized_single_line_is_not_truncated_or_sent(client_transport) -> None:
    requests, _ = client_transport
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    exporter._exporter.collect = lambda: [("rct_grid_power", {"device": "x" * MAX_PAYLOAD_BYTES}, 1.0)]
    assert await exporter.cycle() == 60
    assert stats.export_buffer_available is False and stats.export_failures == 1
    assert requests == []


async def _until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(wait(), 5)


@pytest.mark.parametrize("capture_failure", ["oversized", "exception"])
async def test_startup_replays_backlog_even_when_every_new_capture_fails(client_transport, capture_failure) -> None:
    from tests.conftest import ManualClock

    requests, _ = client_transport
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086", metrics_export_interval_seconds=5)
    clock = exporter._clock = ManualClock()
    old = b"rct value=1.0 123\n"
    exporter._outbox.enqueue([])
    with open_store(exporter._outbox.path) as store:
        store.enqueue_records([old])
    captures = []

    def collect():
        captures.append(clock.monotonic())
        if capture_failure == "exception":
            raise ValueError("collection unavailable")
        return [("rct_grid_power", {"device": "x" * MAX_PAYLOAD_BYTES}, 1.0)]

    exporter._exporter.collect = collect
    task = asyncio.create_task(exporter.run())
    try:
        await _until(lambda: stats.export_success == 1 and len(clock._sleepers) >= 2)
        assert [request.content for request in requests] == [old]
        assert len(captures) == 1
        clock.advance(5)
        await _until(lambda: len(captures) == 2 and len(clock._sleepers) >= 2)
        # A record arriving after an idle startup drain is retried without a successful capture signal.
        with open_store(exporter._outbox.path) as store:
            store.enqueue_records([b"rct value=2.0 456\n"])
        clock.advance(10)
        await _until(lambda: stats.export_success == 2)
        assert requests[-1].content == b"rct value=2.0 456\n"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("slow", [False, True])
async def test_sampling_continues_during_network_delay_and_backoff(monkeypatch, slow) -> None:
    from tests.conftest import ManualClock

    started, release = threading.Event(), threading.Event()
    requests = []

    def handle(request):
        requests.append(request)
        started.set()
        if slow and not release.wait(5):
            raise TimeoutError("network test was not released")
        return httpx2.Response(503)

    class Client(InfluxDBClient):
        def __init__(self, config, **kwargs):
            super().__init__(config, transport=httpx2.MockTransport(handle), **kwargs)

    monkeypatch.setattr("app.export.pusher.InfluxDBClient", Client)
    exporter, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086", metrics_export_interval_seconds=5)
    clock = exporter._clock = ManualClock()
    task = asyncio.create_task(exporter.run())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await _until(lambda: len(clock._sleepers) >= (1 if slow else 2))
        clock.advance(5)
        await _until(lambda: stats.export_buffer_records == 2)
        assert len(requests) == 1
        clock.advance(5)
        await _until(lambda: stats.export_buffer_records == 3)
        assert len(requests) <= (1 if slow else 2) and stats.export_success == 0
        task.cancel()
        await asyncio.sleep(0)
        if slow:
            assert not task.done(), "cancellation must join the active network worker"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        with open_store(exporter._outbox.path) as store:
            assert len(store.read_records()) == 3
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_questdb_basic_auth_and_provisioning(server) -> None:
    exporter, stats = _exporter(
        db_type="questdb",
        questdb_hostname=server.url,
        questdb_username="u",
        questdb_password="p",
        questdb_retention_days=0,
    )
    assert await exporter.cycle() == 30
    posts = [r for r in server.requests if r[0] == "POST"]
    assert posts[0][1].split("?")[0] == "/write" and posts[0][2]["Authorization"].startswith("Basic ")
    assert any(
        "CREATE+TABLE" in r[1] or "CREATE%20TABLE" in r[1]
        for r in server.requests
        if r[0] == "GET"
    )
    assert stats.export_success == 1


async def test_rejected_provisioning_does_not_taint_a_stored_write(server) -> None:
    exporter, stats = _exporter(db_type="questdb", questdb_hostname=server.url)
    calls = []

    def reject(*, ensure: bool = True) -> bool:
        calls.append(ensure)
        raise PushError("QuestDB rejected SQL: nope", retryable=False)

    exporter._provisioner.run = reject
    assert await exporter.cycle() == 30
    assert await exporter.cycle() == 30  # still inside the provisioning backoff
    assert (stats.export_success, stats.export_failures) == (2, 0)
    assert calls == [False]


@pytest.mark.parametrize(
    ("status", "retryable"),
    [(302, False), (400, False), (404, False), (408, True), (413, False), (429, True), (431, False), (503, True)],
)
def test_questdb_http_statuses_map_onto_the_retry_decision(status, retryable) -> None:
    response = httpx2.Response(status, request=httpx2.Request("GET", "http://questdb:9000/exec"))
    error = to_push_error(httpx2.HTTPStatusError("status", request=response.request, response=response))
    assert error.retryable is retryable
    write_error = to_push_error(QuestDBWriteError("write", status_code=status))
    assert write_error.retryable is retryable


def test_questdb_failures_that_repetition_cannot_fix_are_not_retryable() -> None:
    assert not to_push_error(QuestDBQueryError("syntax error")).retryable
    assert not to_push_error(QuestDBConfigError("denied")).retryable
    assert not to_push_error(QuestDBStatementTooLongError("too long")).retryable
    assert not to_push_error(QuestDBResponseTooLargeError("too large")).retryable
    assert to_push_error(httpx2.ConnectError("refused")).retryable
    assert to_push_error(httpx2.ReadTimeout("slow")).retryable


async def test_provisioning_runs_once_per_column_set(server) -> None:
    exporter, _ = _exporter(db_type="questdb", questdb_hostname=server.url)
    runs = []
    exporter._provisioner.run = lambda *, ensure=True: runs.append(ensure) or True
    for _ in range(3):
        await exporter.cycle()
    assert len(runs) == 1  # within one recheck window and with the column set unchanged


@pytest.mark.parametrize("ready", [True, False])
async def test_rollup_health_is_rechecked_after_the_recheck_window(server, ready: bool) -> None:
    """P2: the rollup must keep being health-checked after it is provisioned. Once the recheck
    window elapses, _provision re-invokes the provisioner even though the column set is unchanged,
    so a view that later turns invalid or stops refreshing is noticed while the short raw TTL runs.
    """

    class AdvancingClock:
        def __init__(self) -> None:
            self.t = 0.0

        def now(self) -> datetime:
            return datetime(2026, 1, 1, tzinfo=UTC)

        def monotonic(self) -> float:
            return self.t

        async def sleep(self, seconds: float) -> None:
            return None

    from app.export.pusher import PROVISION_RECHECK_SECONDS

    clock = AdvancingClock()
    stats = ServiceCounters(export_enabled=True)
    exporter = PushExporter(
        Settings(
            _env_file=None, **BASE, db_type="questdb", questdb_hostname=server.url
        ),
        _Metrics(),
        stats,
        clock,
    )
    runs = []
    exporter._provisioner.run = lambda *, ensure=True: runs.append(clock.t) or ready
    await exporter.cycle()
    await exporter.cycle()  # same instant, unchanged columns: throttled
    assert len(runs) == 1
    clock.t += PROVISION_RECHECK_SECONDS + 1.0
    await exporter.cycle()  # window elapsed: health is re-checked
    assert len(runs) == 2


async def test_an_empty_export_counts_as_neither_a_success_nor_a_last_success() -> None:
    """build_lines() can legitimately return [] (no samples, or all non-finite). A cycle that wrote
    nothing must advance neither export_success nor export_last_success_unix — otherwise the TSDB
    status shows a recent successful export when not a byte reached the database. Both the counter
    and the timestamp are guarded on the same "at least one line sent" condition.
    """

    class _NoSamples:
        def collect(self):
            return []

    stats = ServiceCounters(export_enabled=True)
    exporter = PushExporter(
        Settings(
            _env_file=None, **BASE, **INFLUX, influxdb_hostname="http://127.0.0.1:0"
        ),
        _NoSamples(),
        stats,
        _Clock(),
    )
    assert await exporter.cycle() == 30  # the cycle itself ran without error
    assert (
        stats.export_success == 0
    )  # nothing was written, so no successful export is counted
    assert stats.export_failures == 0  # and it is not a failure either
    assert stats.export_last_success_unix is None


async def test_collect_runs_on_the_event_loop_thread(server) -> None:
    seen: list[int] = []

    class Recording(_Metrics):
        def collect(self):
            seen.append(threading.get_ident())
            return super().collect()

    stats = ServiceCounters(export_enabled=True)
    settings = Settings(_env_file=None, **BASE, **INFLUX, influxdb_hostname=server.url)
    exporter = PushExporter(settings, Recording(), stats, _Clock())
    assert await exporter.cycle() == 30
    assert seen == [threading.get_ident()]


@pytest.mark.parametrize("db_type", [DbType.INFLUXDB_V2, DbType.QUESTDB])
def test_escaping(db_type) -> None:
    assert build_lines([("a b,c=d", {"t": "on x,y=z"}, 1.0)], "my table,x", 1, db_type=db_type) == [
        "my\\ table\\,x,t=on\\ x\\,y\\=z a\\ b\\,c\\=d=1.0 1"
    ]
    assert build_lines([("m", {"t": "a\\b"}, 1.0)], "r", 1, db_type=db_type) == [
        "r,t=a\\\\b m=1.0 1" if db_type is DbType.QUESTDB else "r,t=a\\b m=1.0 1"
    ]
    if db_type is DbType.QUESTDB:
        assert build_lines([("m", {"t": "a\\"}, 1.0)], "r", 1, db_type=db_type) == ["r,t=a\\\\ m=1.0 1"]
        with pytest.raises(ValueError):
            build_lines([("m", {"t": "a\nb"}, 1.0)], "r", 1, db_type=db_type)
    else:
        assert build_lines([("m", {"t": "a\nb"}, 1.0)], "r", 1) == ["r,t=a\\ b m=1.0 1"]
        with pytest.raises(ValueError):
            build_lines([("m", {"t": "a\\"}, 1.0)], "r", 1)
    with pytest.raises(ValueError):
        build_lines([("m", {}, 1.0)], "m\\ x", 1, db_type=db_type)
    with pytest.raises(ValueError):
        build_lines(
            [("a\nb", {}, 1.0), ("a b" if db_type is DbType.INFLUXDB_V2 else "a\\nb", {}, 2.0)],
            "r",
            1,
            db_type=db_type,
        )


@pytest.mark.parametrize("db_type", [DbType.INFLUXDB_V2, DbType.QUESTDB])
async def test_capture_persists_backend_specific_labels_before_delivery(db_type) -> None:
    options = (
        {**INFLUX, "influxdb_hostname": "localhost"}
        if db_type is DbType.INFLUXDB_V2
        else {"db_type": "questdb", "questdb_hostname": "localhost"}
    )
    exporter, stats = _exporter(**options)
    exporter._exporter.collect = lambda: [("power", {"device": "a\\b"}, 5)]
    assert await exporter._capture()
    label = "a\\b" if db_type is DbType.INFLUXDB_V2 else "a\\\\b"
    timestamp = round(exporter._clock.now().timestamp() * 1_000_000_000)
    with open_store(exporter._outbox.path) as store:
        assert [record.payload for record in store.read_records()] == [
            f"rct,device={label} power=5.0 {timestamp}\n".encode()
        ]
    assert stats.export_success == 0 and stats.export_buffer_records == 1


@pytest.mark.parametrize("db_type", [DbType.INFLUXDB_V2, DbType.QUESTDB])
def test_groups_fields_by_tag_set_and_writes_floats(db_type) -> None:
    samples = [
        ("rct_grid_power", {"device": "main"}, 5),
        ("rct_battery_soc", {"device": "main"}, 0.5),
        ("rct_api_requests_total", {}, 7.0),
        ("rct_state", {"device": "main", "state": "on x"}, 1.0),
        ("bad", {"device": "main"}, math.nan),
        ("inf", {"device": "main"}, math.inf),
    ]
    lines = build_lines(samples, "rct", 42, db_type=db_type)
    assert lines == [
        "rct rct_api_requests_total=7.0 42",
        "rct,device=main rct_battery_soc=0.5,rct_grid_power=5.0 42",
        "rct,device=main,state=on\\ x rct_state=1.0 42",
    ]


def test_wire_timestamp_is_the_supplied_utc_epoch_ns_at_declared_precision() -> None:
    """FR-7: the metric timestamp on the wire is the caller-supplied epoch-ns integer (never
    server-assigned), and the InfluxDB v2 write path declares ``precision=ns`` so that integer is
    read as nanoseconds. ``pusher.cycle`` supplies the injected ``Clock.now()`` epoch (UTC,
    TZ-independent) converted to nanoseconds.
    """
    stamp = 1234567890123456789  # full-width epoch nanoseconds
    lines = build_lines([("rct_grid_power", {"device": "main"}, 5.0)], "rct", stamp)
    assert lines and all(line.endswith(f" {stamp}") for line in lines)

    config = influxdb_config(Settings(_env_file=None, **BASE, **INFLUX, influxdb_hostname="http://127.0.0.1:8086"))
    assert config.write_params()["precision"] == "ns"


def test_empty_tag_values_are_dropped_and_batches_split() -> None:
    assert build_lines([("m", {"device": ""}, 1.0)], "t", 1) == ["t m=1.0 1"]
    chunks = batches([f"l{i}" for i in range(5)], size=2)
    assert chunks == ["l0\nl1\n", "l2\nl3\n", "l4\n"]
    assert batches([]) == []
    assert batches(["", "l0", " ", "l1"], size=1) == ["l0\n", "l1\n"]
    with pytest.raises(ValueError):
        batches(["l0"], size=0)


def test_labels_keep_pairs_for_the_exporter() -> None:
    assert _labels(device="a").pairs == {"device": "a"}
    assert _labels() == ""
    assert MetricsExporter.collect is not None


async def test_internal_capture_persists_queryable_history_without_http_or_fifo(monkeypatch, tmp_path) -> None:
    def forbidden(*args, **kwargs):
        pytest.fail("Internal must not create external clients or a delivery FIFO")

    for name in ("InfluxDBClient", "questdb_client", "MetricsBuffer"):
        monkeypatch.setattr(f"app.export.pusher.{name}", forbidden)
    exporter, stats = _exporter()
    assert await exporter.cycle() == 30
    store = InternalMetricsStore(exporter._settings)
    assert store.path == tmp_path / "metrics-internal.db"
    timestamp = round(exporter._clock.now().timestamp() * 1_000_000)
    assert store.read("rct_grid_power", {"device": "main"}, timestamp, timestamp + 1) == [(timestamp, 12.5)]
    replacement = InternalMetricsStore(exporter._settings)
    assert replacement.read("rct_grid_power", {"device": "main"}, timestamp, timestamp + 1) == [(timestamp, 12.5)]
    assert stats.internal_available is True and stats.internal_series == stats.internal_buffer_points == 1
    assert stats.export_success == 1 and stats.export_last_success_unix == exporter._clock.now().timestamp()
    assert stats.export_buffer_available is None and not (tmp_path / "metrics-buffer").exists()
    with open_store(store.path, read_only=True, create=False) as raw:
        assert raw.record_stats().rows == raw.stats().outbox_rows == 0


def test_internal_identity_is_label_order_independent_and_bounded(tmp_path) -> None:
    store = InternalMetricsStore(Settings(_env_file=None, admin_db_path=tmp_path / "rct.db"))
    name = "rct_" + "x" * 400
    first = {"device": "a", "endpoint": "long" * 200}
    second = {"endpoint": "long" * 200, "device": "a"}
    written, status = store.write([(name, first, 1.0), (name, {**first, "device": "b"}, 2.0)], DAY_US)
    assert written.accepted == status.series == 2
    assert store.read(name, second, DAY_US, DAY_US + 1) == [(DAY_US, 1.0)]
    assert store.read(name, {**first, "device": "b"}, DAY_US, DAY_US + 1) == [(DAY_US, 2.0)]
    assert store.read("unknown", {}, 0, DAY_US + 1) == []
    with open_store(store.path, read_only=True, create=False) as raw:
        assert all(len(series.name) <= 255 for series in raw.list_series())
        assert raw.stats().series == 2


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_internal_invalid_numeric_capture_rolls_back_all_series(tmp_path, value) -> None:
    store = InternalMetricsStore(Settings(_env_file=None, admin_db_path=tmp_path / "rct.db"))
    with pytest.raises(InvalidPointError, match="finite"):
        store.write([("valid", {}, 1.0), ("invalid", {}, value)], DAY_US)
    with open_store(store.path, read_only=True, create=False) as raw:
        assert raw.stats().series == raw.stats().buffer_points == 0


def test_internal_compressed_history_retention_and_idempotent_timestamp(tmp_path) -> None:
    settings = Settings(_env_file=None, admin_db_path=tmp_path / "rct.db", internal_retention_days=1)
    store = InternalMetricsStore(settings)
    store.write([("power", {}, 1.0)], DAY_US)
    store.write([("power", {}, 2.0)], DAY_US)
    assert store.read("power", {}, 0, TS_MAX + 1) == [(DAY_US, 2.0)]
    _, compressed = store.write([("power", {}, 3.0)], 2 * DAY_US)
    assert compressed.chunks == 1
    assert store.read("power", {}, 0, TS_MAX + 1, limit=1) == [(DAY_US, 2.0)]
    replacement = InternalMetricsStore(settings)
    _, retained = replacement.write([("power", {}, 4.0)], 4 * DAY_US)
    assert retained.raw_floor_us == 3 * DAY_US
    assert replacement.read("power", {}, 0, TS_MAX + 1) == [(4 * DAY_US, 4.0)]


@pytest.mark.parametrize("limit", [0, 10_001, True])
def test_internal_read_bounds_do_not_create_store(tmp_path, limit) -> None:
    store = InternalMetricsStore(Settings(_env_file=None, admin_db_path=tmp_path / "rct.db"))
    with pytest.raises(ValueError, match="limit"):
        store.read("power", {}, 0, 1, limit=limit)
    assert not store.path.exists()


async def test_internal_failure_keeps_known_status_without_false_success(monkeypatch, caplog) -> None:
    exporter, stats = _exporter()
    assert await exporter.cycle() == 30
    known = (stats.internal_series, stats.internal_buffer_points, stats.export_last_success_unix)

    def fail(*args):
        raise OSError("secret-token\nforged entry")

    monkeypatch.setattr(exporter._internal, "write", fail)
    assert await exporter.cycle() == 60
    assert stats.internal_available is False
    assert stats.export_success == stats.export_failures == 1
    assert known == (stats.internal_series, stats.internal_buffer_points, stats.export_last_success_unix)
    assert "secret-token" not in caplog.text and "forged entry" not in caplog.text


async def test_internal_empty_capture_reports_availability_but_not_success() -> None:
    exporter, stats = _exporter()
    exporter._exporter.collect = list
    assert await exporter.cycle() == 30
    assert stats.internal_available is True and stats.internal_series == stats.internal_buffer_points == 0
    assert stats.export_success == stats.export_failures == 0 and stats.export_last_success_unix is None


async def test_internal_run_captures_on_interval_and_never_drains(monkeypatch, clock) -> None:
    exporter, stats = _exporter(metrics_export_interval_seconds=5)
    exporter._clock = clock

    async def forbidden():
        pytest.fail("Internal must never start the foreign drain loop")

    monkeypatch.setattr(exporter, "_drain", forbidden)
    task = asyncio.create_task(exporter.run())
    try:
        await _until(lambda: stats.export_success == 1 and len(clock._sleepers) == 1)
        clock.advance(5)
        await _until(lambda: stats.export_success == 2 and len(clock._sleepers) == 1)
        points = exporter._internal.read("rct_grid_power", {"device": "main"}, 0, TS_MAX + 1)
        assert len(points) == 2 and points[1].ts - points[0].ts == 5_000_000
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_external_acknowledgement_never_deletes_internal_history(client_transport) -> None:
    internal, _ = _exporter()
    assert await internal.cycle() == 30
    external, stats = _exporter(**INFLUX, influxdb_hostname="http://localhost:8086")
    assert await external.cycle() == 30
    assert stats.export_buffer_records == 0 and stats.internal_available is None
    assert external._internal is None
    assert internal._internal.read("rct_grid_power", {"device": "main"}, 0, TS_MAX + 1)


def test_internal_oversized_capture_does_not_create_store(tmp_path) -> None:
    store = InternalMetricsStore(Settings(_env_file=None, admin_db_path=tmp_path / "rct.db"))
    with pytest.raises(ValueError, match="sample limit"):
        store.write((("power", {}, 1.0) for _ in range(MAX_CAPTURE_SAMPLES + 1)), DAY_US)
    assert not store.path.exists()


async def test_internal_history_is_readable_in_a_fresh_process(tmp_path) -> None:
    exporter, _ = _exporter()
    assert await exporter.cycle() == 30
    result = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-c",
            (
                "from app.core.config import Settings; from app.export.internal import InternalMetricsStore; "
                "from gillbates_tsdb_sqlite import TS_MAX; import sys; "
                "store = InternalMetricsStore(Settings(_env_file=None, admin_db_path=sys.argv[1])); "
                "points = store.read('rct_grid_power', {'device':'main'}, 0, TS_MAX+1); "
                "assert len(points)==1 and points[0].value==12.5"
            ),
            str(tmp_path / "rct.db"),
        ],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr


async def test_internal_cancellation_joins_storage_worker_before_return(monkeypatch) -> None:
    exporter, stats = _exporter()
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = exporter._internal.write
    stops = []

    def write(samples, timestamp):
        started.set()
        try:
            if not release.wait(5):
                raise TimeoutError("storage worker was not released")
            return original(samples, timestamp)
        finally:
            finished.set()

    original_worker = exporter._persist_internal

    def persist(samples, timestamp, stop):
        stops.append(stop)
        return original_worker(samples, timestamp, stop)

    monkeypatch.setattr(exporter._internal, "write", write)
    monkeypatch.setattr(exporter, "_persist_internal", persist)
    task = asyncio.create_task(exporter.cycle())
    try:
        assert await asyncio.to_thread(started.wait, 5), "storage worker did not start"
        task.cancel()
        await _until(lambda: stops[0].is_set())
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
        assert exporter._internal.read("rct_grid_power", {"device": "main"}, 0, TS_MAX + 1)
        assert stats.export_success == 0 and stats.export_last_success_unix is None
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_internal_failure_closes_owned_store_and_rolls_back(monkeypatch, tmp_path) -> None:
    opened = []

    def tracked(*args, **kwargs):
        raw = open_store(*args, **kwargs)
        opened.append(raw)
        return raw

    monkeypatch.setattr("app.export.internal.open_store", tracked)
    store = InternalMetricsStore(Settings(_env_file=None, admin_db_path=tmp_path / "rct.db"))
    with pytest.raises(InvalidPointError):
        store.write([("power", {}, math.nan)], DAY_US)
    assert len(opened) == 1 and opened[0].closed
    store.write([("power", {}, 1.0)], DAY_US)
    assert all(raw.closed for raw in opened)


@pytest.mark.parametrize(("start", "end"), [(-1, 1), (1, 1), (2, 1), (True, 2), (0, TS_MAX + 2)])
def test_internal_invalid_read_range_does_not_create_store(tmp_path, start, end) -> None:
    store = InternalMetricsStore(Settings(_env_file=None, admin_db_path=tmp_path / "rct.db"))
    with pytest.raises(ValueError, match="range"):
        store.read("power", {}, start, end)
    assert not store.path.exists()
