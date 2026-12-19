#!/usr/bin/env python3
#
# tests/test_export_pusher.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Push export against a local fake HTTP server (failures stay contained) and line protocol formatting."""

import json
import math
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx2
import pytest
from gillbates_questdb_client import (
    QuestDBConfigError,
    QuestDBQueryError,
    QuestDBResponseTooLargeError,
    QuestDBStatementTooLongError,
    QuestDBWriteError,
)

from app.config import Settings
from app.export.lineprotocol import batches, build_lines, escape_key, escape_measurement
from app.export.pusher import MAX_BACKOFF_SECONDS, PushError, PushExporter, Target, to_push_error
from app.observability.exporter import MetricsExporter, _labels
from app.observability.stats import ServiceCounters

BASE = {"devices": "wr1=10.0.0.5:8899"}


class _Server:
    def __init__(self, status: int = 204) -> None:
        self.status, self.requests = status, []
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
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                self._answer(b"denied" if outer.status >= 400 else b"")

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
    assert method == "POST" and path.startswith(
        "/api/v2/write?org=my%20org&bucket=b&precision=ns"
    )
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


@pytest.mark.parametrize(
    ("status", "expected_delay"), [(400, MAX_BACKOFF_SECONDS), (429, 60)]
)
async def test_http_failure_retry_delay(server, status, expected_delay) -> None:
    server.status = status
    exporter, stats = _exporter(**INFLUX, influxdb_hostname=server.url)
    assert await exporter.cycle() == expected_delay
    assert stats.export_failures == 1


async def test_server_down_does_not_crash() -> None:
    srv = _Server()
    url = srv.url
    srv.close()
    exporter, stats = _exporter(**INFLUX, influxdb_hostname=url)
    assert await exporter.cycle() > 30
    assert stats.export_failures == 1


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


async def test_rollup_health_is_rechecked_after_the_recheck_window(server) -> None:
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
    exporter._provisioner.run = lambda *, ensure=True: runs.append(clock.t) or True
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


def test_escaping() -> None:
    assert escape_measurement("my table,x") == "my\\ table\\,x"
    assert escape_key("a b,c=d") == "a\\ b\\,c\\=d"
    assert "\n" not in escape_key("a\nb")
    assert escape_key("a\\") == "a\\\\"
    assert escape_measurement("m\\ x") == "m\\\\\\ x"
    assert build_lines([("m", {"t": "a\\"}, 1.0)], "r", 1) == ["r,t=a\\\\ m=1.0 1"]


def test_groups_fields_by_tag_set_and_writes_floats() -> None:
    samples = [
        ("rct_grid_power", {"device": "main"}, 5.0),
        ("rct_battery_soc", {"device": "main"}, 0.5),
        ("rct_api_requests_total", {}, 7.0),
        ("rct_state", {"device": "main", "state": "on x"}, 1.0),
        ("bad", {"device": "main"}, math.nan),
        ("inf", {"device": "main"}, math.inf),
    ]
    lines = build_lines(samples, "rct", 42)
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

    target = Target.from_settings(
        Settings(
            _env_file=None, **BASE, **INFLUX, influxdb_hostname="http://127.0.0.1:8086"
        )
    )
    assert "precision=ns" in target.write_path


def test_empty_tag_values_are_dropped_and_batches_split() -> None:
    assert build_lines([("m", {"device": ""}, 1.0)], "t", 1) == ["t m=1.0 1"]
    chunks = batches([f"l{i}" for i in range(5)], size=2)
    assert chunks == ["l0\nl1\n", "l2\nl3\n", "l4\n"]


def test_labels_keep_pairs_for_the_exporter() -> None:
    assert _labels(device="a").pairs == {"device": "a"}
    assert _labels() == ""
    assert MetricsExporter.collect is not None
