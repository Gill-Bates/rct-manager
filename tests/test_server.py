#!/usr/bin/env python3
#
# tests/test_server.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Server startup and shutdown: process smoke test, signal handling, bind warning, access-log level, docs log line, startup gate and first-start password handover."""

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from gillbates_rct_protocol.catalog.registry import RegistryCatalog
from gillbates_rct_protocol.frames import encode_frame
from gillbates_rct_protocol.stream import StreamParser
from gillbates_rct_protocol.types import Command

import app.__main__ as entry
from app.admin.store import AdminStore
from app.api import server
from app.api.app_factory import create_app
from app.api.middleware import access_log_level
from app.api.server import (
    GracefulServer,
    first_start_banner,
)
from app.gateway.base import DeviceState
from tests.api_helpers import (
    REGISTRY_FIXTURE,
    make_settings,
    running_app,
    wait_settled,
)
from tests.conftest import settings_env_names

ROOT = Path(__file__).resolve().parent.parent


SLOW_DELAY = 1.5


def _free_http_port() -> socket.socket:
    """Reserve a listening socket for the HTTP server to hand to the child (Finding 1).

    uvicorn (through ``asyncio.loop.create_server``) accepts a list of pre-bound sockets, so the
    port the child binds to is exactly the one reserved here: no separate "probe a free port,
    close it, hope nothing else grabs it before the child rebinds" step, which is the race this
    replaces. The socket is passed to the child via its file descriptor (``SO_REUSEADDR`` plus
    ``set_inheritable`` on fork/exec), see ``_BOOT`` and ``RCT_API_BOUND_FD`` in app/__main__.py.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


def _fake_device(
    result: dict, slow_object: int, ready: threading.Event, slow_hit: threading.Event
) -> None:
    from gillbates_rct_protocol.frames import Frame

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        parser = StreamParser()
        while data := await reader.read(4096):
            for frame in parser.feed(data):
                if frame.object_id == slow_object:
                    slow_hit.set()  # the slow request actually reached the device (Finding 2)
                    await asyncio.sleep(SLOW_DELAY)
                payload = struct.pack(">f", 1.5) if frame.object_id != 0 else b""
                writer.write(
                    encode_frame(
                        Frame(
                            Command.RESPONSE,
                            frame.object_id,
                            payload,
                            frame.plant_address,
                        )
                    )
                )
                await writer.drain()

    async def main() -> None:
        # Bind on port 0 directly and read back the actually-assigned port: no separate
        # free-port probe that could race another process for the same port.
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        result["port"] = server.sockets[0].getsockname()[1]
        result["server"] = server
        result["loop"] = asyncio.get_running_loop()
        ready.set()
        with contextlib.suppress(asyncio.CancelledError):
            async with server:
                await server.serve_forever()

    asyncio.run(main())


def _get(url: str, token: str | None = None) -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=headers), timeout=10
        ) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read())


def _wait_for_status(
    base: str, token: str | None, expected: int, deadline: float
) -> dict:
    """Poll ``/health`` until it reports ``expected`` or the deadline passes (Finding 2)."""
    last: tuple[int, dict] | None = None
    while time.monotonic() < deadline:
        try:
            last = _get(f"{base}/health", token)
            if last[0] == expected:
                return last[1]
        except OSError:
            pass
        time.sleep(0.02)
    raise AssertionError(f"/health never reached status {expected}, last seen: {last}")


# OBJECT_REGISTRY_PATH is not operator-settable, so the child swaps in the fixture after loading the settings.
# RCT_API_BOUND_FD, when set, makes the server bind on a socket inherited from the parent instead
# of binding BIND_PORT itself (see app/__main__.py); the harness below relies on this to avoid a
# Avoid a bind-probe-then-rebind race for the HTTP port.
_BOOT = (
    "import sys, pathlib, app.__main__ as m; path = pathlib.Path(sys.argv.pop(1)); load = m.load_settings; "
    "m.load_settings = lambda f: load(f).model_copy(update={'object_registry_path': path, "
    "'write_allowlist_path': path.with_name('objects_write_allowed.json')}); "
    "sys.exit(m.main(sys.argv[1:]))"
)


def test_sigterm_drains_answers_503_and_exits_cleanly(tmp_path) -> None:
    slow = (
        RegistryCatalog.from_file(make_settings().object_registry_path)
        .object_entry("battery_soc")
        .object_id
    )
    device_ready = threading.Event()
    slow_hit = threading.Event()
    device_result: dict = {}
    device_thread = threading.Thread(
        target=_fake_device,
        args=(device_result, slow, device_ready, slow_hit),
        daemon=True,
    )
    device_thread.start()
    store: AdminStore | None = None
    proc: subprocess.Popen | None = None
    http_sock = _free_http_port()
    try:
        assert device_ready.wait(5)
        device_port = device_result["port"]
        http_port = http_sock.getsockname()[1]
        env_file = tmp_path / "settings.env"
        secret = "k" * 48
        env_file.write_text(
            f"BIND_PORT={http_port}\nADMIN_DB_PATH={tmp_path / 'rct.db'}\nHMAC_SECRET={secret}\n",
            encoding="utf-8",
        )
        env_file.chmod(0o600)
        # Devices and tokens are GUI-only, so seed the admin database the way the GUI would.
        store = AdminStore(tmp_path / "rct.db", secret)
        password = store.initialize()
        assert store.change_password(password, "a much stronger password")
        token = store.create_token("smoke", "read", None)[1]
        store.put(
            "operator_settings",
            {
                "devices": [
                    {"device_id": "main", "host": "127.0.0.1", "port": device_port}
                ]
            },
        )
        store.close()
        store = None  # the child owns the database file from here on
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _BOOT,
                str(REGISTRY_FIXTURE),
                "serve",
                "--env-file",
                str(env_file),
            ],
            cwd=ROOT,
            env={
                **{
                    k: v
                    for k, v in os.environ.items()
                    if k not in set(settings_env_names())
                },
                "RCT_API_BOUND_FD": str(http_sock.fileno()),
            },
            pass_fds=(http_sock.fileno(),),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        base = f"http://127.0.0.1:{http_port}"
        for _ in range(100):
            try:
                if _get(f"{base}/health", token)[0] == 200:
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise AssertionError("server did not start")
        in_flight: list[int] = []
        worker = threading.Thread(
            target=lambda: in_flight.append(
                _get(
                    f"{base}/api/v1/devices/main/metrics/battery_soc?fresh=true", token
                )[0]
            )
        )
        worker.start()
        # Wait for the slow frame to actually reach the fake device before sending SIGTERM, instead
        # instead of guessing with a fixed sleep.
        assert slow_hit.wait(5), "the slow request never reached the fake device"
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        body = _wait_for_status(base, token, 503, time.monotonic() + 5)
        assert body["code"] == "not_ready"
        assert _get(f"{base}/api/v1/devices/main/metrics/grid_power", token)[0] == 503
        worker.join(10)
        assert in_flight == [200]  # the running transaction was finished, not cut off
        assert proc.wait(15) == 0
        assert time.monotonic() - started < 20  # SHUTDOWN_GRACE_SECONDS default
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        if store is not None:
            store.close()
        http_sock.close()
        server = device_result.get("server")
        loop = device_result.get("loop")
        if server is not None and loop is not None:
            loop.call_soon_threadsafe(server.close)
        device_thread.join(5)


@pytest.mark.parametrize(
    ("method", "path", "status", "level"),
    [
        ("GET", "/admin/static/css/admin.css", 200, logging.DEBUG),
        ("GET", "/login", 200, logging.DEBUG),
        ("GET", "/", 303, logging.DEBUG),
        ("GET", "/ui/dashboard", 200, logging.DEBUG),
        ("GET", "/admin/api/session", 200, logging.DEBUG),
        ("GET", "/admin/api/devices", 200, logging.DEBUG),
        ("POST", "/admin/api/login", 200, logging.INFO),
        ("POST", "/admin/api/logout", 200, logging.INFO),
        ("POST", "/admin/api/change-password", 200, logging.INFO),
        ("PUT", "/admin/api/settings", 200, logging.INFO),
        ("DELETE", "/admin/api/tokens/abc", 200, logging.INFO),
        # Auto-refreshed read-only previews are GUI polls: DEBUG on success, still escalating on failure.
        ("POST", "/admin/api/energy/spot-market/preview", 200, logging.DEBUG),
        ("POST", "/admin/api/energy/weather/preview", 200, logging.DEBUG),
        ("POST", "/admin/api/energy/weather/preview", 422, logging.WARNING),
        ("POST", "/admin/api/energy/spot-market/preview", 502, logging.ERROR),
        ("GET", "/api/v1/devices", 200, logging.INFO),
        ("GET", "/metrics", 200, logging.DEBUG),
        ("GET", "/metrics", 401, logging.WARNING),
        # A successful liveness poll is DEBUG (fires every few seconds); a failing one still escalates
        # (503 during shutdown/not-ready is >= 500, so it classifies as ERROR before the path check).
        ("GET", "/health", 200, logging.DEBUG),
        ("GET", "/health", 503, logging.ERROR),
        ("POST", "/admin/api/login", 401, logging.WARNING),
        ("GET", "/admin/static/missing.js", 404, logging.WARNING),
        ("GET", "/api/v1/devices", 500, logging.ERROR),
        # Dispatch not configured is an expected steady state for the GUI's energy poll.
        ("GET", "/admin/api/energy/devices", 503, logging.DEBUG),
        ("GET", "/admin/api/energy/devices", 500, logging.ERROR),
    ],
)
def test_access_log_level(method, path, status, level):
    assert access_log_level(method, path, status) == level


def _settings(address: str) -> SimpleNamespace:
    return SimpleNamespace(bind_address=address, bind_port=8000)


def test_warns_on_loopback_in_container(monkeypatch, caplog) -> None:
    # IPv4 and IPv6 loopback hit the same is_loopback branch; one address covers it.
    monkeypatch.setattr(server, "_in_container", lambda: True)
    with caplog.at_level(logging.WARNING, logger=server.log.name):
        server.warn_if_loopback_in_container(_settings("127.0.0.1"))
    assert any(
        "loopback" in r.getMessage() and "0.0.0.0" in r.getMessage()
        for r in caplog.records
    )
    assert any("behind reverse proxy" in r.getMessage() for r in caplog.records)


def test_silent_for_wildcard_bind_in_container(monkeypatch, caplog) -> None:
    monkeypatch.setattr(server, "_in_container", lambda: True)
    with caplog.at_level(logging.WARNING, logger=server.log.name):
        server.warn_if_loopback_in_container(_settings("0.0.0.0"))
    assert not caplog.records


def test_silent_for_loopback_outside_container(monkeypatch, caplog) -> None:
    monkeypatch.setattr(server, "_in_container", lambda: False)
    with caplog.at_level(logging.WARNING, logger=server.log.name):
        server.warn_if_loopback_in_container(_settings("127.0.0.1"))
    assert not caplog.records


def test_marker_variable_marks_container(monkeypatch) -> None:
    monkeypatch.setenv("RCT_API_CONTAINER", "1")
    assert server._in_container()


def _container_ip_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("Container IP")
    ]


def test_startup_log_shows_container_ip_in_a_container(monkeypatch, caplog) -> None:
    monkeypatch.setattr(entry, "_in_container", lambda: True)
    monkeypatch.setattr(entry, "_container_ip", lambda: "172.17.0.5")
    with caplog.at_level(logging.INFO, logger=entry.log.name):
        entry._log_container_ip()
    assert _container_ip_lines(caplog) == ["Container IP: 172.17.0.5"]


def test_startup_log_reports_unknown_when_container_ip_detection_fails(
    monkeypatch, caplog
) -> None:
    monkeypatch.setattr(entry, "_in_container", lambda: True)
    monkeypatch.setattr(entry, "_container_ip", lambda: None)
    with caplog.at_level(logging.INFO, logger=entry.log.name):
        entry._log_container_ip()
    assert _container_ip_lines(caplog) == ["Container IP: unknown"]


def test_startup_log_omits_container_ip_outside_a_container(
    monkeypatch, caplog
) -> None:
    monkeypatch.setattr(entry, "_in_container", lambda: False)
    monkeypatch.setattr(entry, "_container_ip", lambda: "172.17.0.5")
    with caplog.at_level(logging.INFO, logger=entry.log.name):
        entry._log_container_ip()
    assert _container_ip_lines(caplog) == []


def _docs_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("API documentation")
    ]


@pytest.mark.parametrize(
    ("address", "url"),
    [("127.0.0.1", "http://127.0.0.1:8123/docs"), ("::1", "http://[::1]:8123/docs")],
)
def test_enabled_docs_log_their_url(
    caplog: pytest.LogCaptureFixture, address: str, url: str
) -> None:
    with caplog.at_level(logging.INFO, logger="app.api.app_factory"):
        create_app(
            make_settings(docs_public=True, bind_address=address, bind_port=8123)
        )
    assert _docs_lines(caplog) == [f"API documentation: {url} (OpenAPI: /openapi.json)"]


def test_disabled_docs_say_so(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="app.api.app_factory"):
        create_app(make_settings(docs_public=False))
    assert _docs_lines(caplog) == ["API documentation disabled (DOCS_PUBLIC=false)"]


def test_early_signal_is_remembered_and_starts_drain_in_serve(monkeypatch) -> None:
    server = GracefulServer(
        uvicorn.Config(lambda *a: None), SimpleNamespace(shutdown=None)
    )
    server.handle_exit(signal.SIGTERM, None)
    assert server._early_signal and not server._drain_requested

    started: list[bool] = []
    monkeypatch.setattr(server, "_start_drain", lambda: started.append(True))

    async def fake_serve(self, sockets=None) -> None:
        return None

    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    import asyncio

    asyncio.run(server.serve())
    assert started == [True] and server._drain_requested


NEW_PASSWORD = "a much stronger password"


def _gate_settings(tmp_path):
    return make_settings(hmac_secret="s" * 48, admin_db_path=tmp_path / "rct.db")


def _states(app):
    runtime = app.state.runtime
    return {runtime.gateway.device_status(d).state for d in runtime.devices}


@pytest.mark.asyncio
async def test_jobs_wait_for_password_change_then_start(tmp_path, caplog, monkeypatch):
    from app.api import app_factory

    spot_started = asyncio.Event()
    solar_started = asyncio.Event()

    async def spot_loop(*args, **kwargs):
        spot_started.set()
        await asyncio.Future()

    async def solar_loop(*args, **kwargs):
        solar_started.set()
        await asyncio.Future()

    monkeypatch.setattr(app_factory, "run_spot_market_refresh_loop", spot_loop)
    monkeypatch.setattr(app_factory, "run_solar_refresh_loop", solar_loop)
    settings = _gate_settings(tmp_path)
    caplog.set_level(logging.WARNING)
    async with running_app(settings, settle=False, authorize=False) as harness:
        password = harness.app.state.first_start_password
        # The lifespan gate (app_factory._await_password_change) decides whether to start the
        # heartbeat/periodic/refresh tasks synchronously, before the context manager above ever
        # yields: the warning log line and the STARTING state are both already settled by this
        # point, not something a fixed sleep could prove any more reliably (minor note).
        assert _states(harness.app) == {
            DeviceState.STARTING
        }  # no heartbeat while the bootstrap password stands
        assert not spot_started.is_set() and not solar_started.is_set()
        assert (
            "Initial admin password not changed yet! Log in and change your password "
            "to start the application's background tasks."
        ) in caplog.text
        assert (
            await harness.client.get("/login")
        ).status_code == 200  # the admin UI stays reachable
        assert harness.app.state.admin_store.change_password(password, NEW_PASSWORD)
        await wait_settled(harness.app, timeout=8)
        await asyncio.wait_for(
            asyncio.gather(spot_started.wait(), solar_started.wait()), timeout=8
        )
        assert DeviceState.STARTING not in _states(harness.app)


@pytest.mark.asyncio
async def test_later_start_with_changed_password_runs_jobs_immediately(
    tmp_path, caplog
):
    settings = _gate_settings(tmp_path)
    async with running_app(settings, settle=False, authorize=False) as first:
        password = first.app.state.first_start_password
        assert first.app.state.admin_store.change_password(password, NEW_PASSWORD)
    caplog.set_level(logging.WARNING)
    caplog.clear()
    async with running_app(
        settings, authorize=False
    ) as second:  # settle=True: heartbeat ran at once
        assert DeviceState.STARTING not in _states(second.app)
    assert "Initial admin password not changed yet" not in caplog.text


def _startup_resources(monkeypatch):
    from app.api import app_factory
    from app.core.clock import SystemClock

    events = []
    workers = []

    async def idle():
        await asyncio.Future()

    def start_serializer():
        workers.append(asyncio.create_task(idle()))

    async def stop_serializer():
        events.append("serializer stopped")
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        return 0

    async def drain():
        events.append("store threads drained")

    async def close_endpoint():
        events.append("endpoint closed")

    serializer = SimpleNamespace(
        start=start_serializer,
        stop=stop_serializer,
        stop_accepting=lambda: events.append("serializer not accepting"),
        drain=drain,
    )
    endpoint = SimpleNamespace(start=idle, close=close_endpoint, abort=lambda: events.append("endpoint aborted"))
    parts = app_factory._Parts(endpoints=[endpoint], serializers=[serializer])
    clock = SystemClock()
    runtime = SimpleNamespace(
        tasks=[],
        devices={},
        energy=None,
        clock=clock,
        shutting_down=lambda: False,
        shutdown=app_factory.ShutdownCoordinator(
            clock,
            grace_seconds=5,
            periodic_reserve_seconds=1,
            serializers=[serializer],
            periodic=[],
            endpoints=[endpoint],
        ),
    )
    store = SimpleNamespace(
        password_change_pending=lambda: False,
        close=lambda: events.append("admin store closed"),
    )
    hub = app_factory.EventHub()
    app_factory.register_tsdb_log_type(hub)
    app = SimpleNamespace(
        state=SimpleNamespace(
            admin_store=store,
            dispatch_store=SimpleNamespace(close=lambda: events.append("dispatch store closed")),
            event_hub=hub,
        )
    )
    monkeypatch.setattr(app_factory, "drain_store_threads", drain)
    lifespan = app_factory._lifespan(runtime, parts, SimpleNamespace(), None)
    return SimpleNamespace(
        app=app,
        runtime=runtime,
        store=store,
        hub=hub,
        serializer=serializer,
        workers=workers,
        events=events,
        lifespan=lifespan,
    )


def _assert_startup_closed(resources, handlers):
    assert logging.getLogger().handlers == handlers
    assert resources.hub._closed
    assert resources.hub._loop is None
    assert resources.workers and all(task.done() for task in resources.workers)
    assert all(task.done() for task in resources.runtime.tasks)
    assert "serializer stopped" in resources.events
    assert "endpoint closed" in resources.events
    assert resources.events[-3:] == ["store threads drained", "admin store closed", "dispatch store closed"]


@pytest.mark.parametrize("stage", ["serializer", "password", "jobs"])
async def test_startup_failure_closes_acquired_resources(monkeypatch, stage):
    resources = _startup_resources(monkeypatch)
    handlers = list(logging.getLogger().handlers)
    failure = RuntimeError("startup failed")

    def fail():
        if stage == "serializer":
            resources.workers.append(asyncio.create_task(asyncio.Event().wait()))
        else:
            assert len(logging.getLogger().handlers) == len(handlers) + 1
        raise failure

    if stage == "serializer":
        resources.serializer.start = fail
    elif stage == "password":
        resources.store.password_change_pending = fail
    else:
        resources.app.state.consumption_historian = SimpleNamespace(run=fail)
    async with asyncio.timeout(5):
        with pytest.raises(RuntimeError, match="startup failed") as raised:
            async with resources.lifespan(resources.app):
                pytest.fail("startup unexpectedly succeeded")
    assert raised.value is failure
    _assert_startup_closed(resources, handlers)


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_startup_cancellation_closes_acquired_resources(monkeypatch, cleanup_fails, caplog):
    resources = _startup_resources(monkeypatch)
    handlers = list(logging.getLogger().handlers)
    entered = asyncio.Event()
    from app.api import app_factory

    original_store_thread = app_factory.store_thread
    if cleanup_fails:
        close_dispatch = resources.app.state.dispatch_store.close

        def fail_close():
            close_dispatch()
            raise OSError("dispatch close failed")

        resources.app.state.dispatch_store.close = fail_close

    async def store_thread(func, *args, **kwargs):
        if func is resources.store.password_change_pending:
            assert len(logging.getLogger().handlers) == len(handlers) + 1
            entered.set()
            await asyncio.Future()
        return await original_store_thread(func, *args, **kwargs)

    monkeypatch.setattr(app_factory, "store_thread", store_thread)

    async def startup():
        async with resources.lifespan(resources.app):
            pytest.fail("startup unexpectedly succeeded")

    task = asyncio.create_task(startup())
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        _assert_startup_closed(resources, handlers)
        if cleanup_fails:
            assert "preserving the original exception" in caplog.text
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("stage", ["drain", "admin", "dispatch"])
async def test_startup_error_survives_failed_cleanup(monkeypatch, stage, caplog):
    from app.api import app_factory

    resources = _startup_resources(monkeypatch)
    handlers = list(logging.getLogger().handlers)
    failure = RuntimeError("startup failed")

    def fail_start():
        raise failure

    def fail_close():
        resources.events.append(f"{stage} cleanup failed")
        raise OSError("cleanup failed")

    resources.store.password_change_pending = fail_start
    if stage == "drain":

        async def fail_drain():
            fail_close()

        monkeypatch.setattr(app_factory, "drain_store_threads", fail_drain)
    elif stage == "admin":
        resources.store.close = fail_close
    else:
        resources.app.state.dispatch_store.close = fail_close
    async with asyncio.timeout(5):
        with pytest.raises(RuntimeError, match="startup failed") as raised:
            async with resources.lifespan(resources.app):
                pytest.fail("startup unexpectedly succeeded")
    assert raised.value is failure
    assert logging.getLogger().handlers == handlers
    assert resources.hub._closed
    assert all(task.done() for task in resources.workers + resources.runtime.tasks)
    assert f"{stage} cleanup failed" in resources.events
    assert resources.events[-1] == ("dispatch cleanup failed" if stage == "dispatch" else "dispatch store closed")
    assert "preserving the original exception" in caplog.text


async def test_cleanup_error_without_startup_failure_remains_visible(monkeypatch):
    resources = _startup_resources(monkeypatch)
    handlers = list(logging.getLogger().handlers)
    failure = OSError("dispatch close failed")
    close_dispatch = resources.app.state.dispatch_store.close

    def fail_close():
        close_dispatch()
        raise failure

    resources.app.state.dispatch_store.close = fail_close
    resources.store.password_change_pending = lambda: True
    async with asyncio.timeout(5):
        with pytest.raises(OSError, match="dispatch close failed") as raised:
            async with resources.lifespan(resources.app):
                pass
    assert raised.value is failure
    _assert_startup_closed(resources, handlers)


async def test_shutdown_failure_still_closes_tasks_and_stores(monkeypatch):
    resources = _startup_resources(monkeypatch)
    handlers = list(logging.getLogger().handlers)
    failure = RuntimeError("shutdown failed")

    async def fail_shutdown():
        raise failure

    resources.runtime.shutdown.run = fail_shutdown
    resources.store.password_change_pending = lambda: True
    async with asyncio.timeout(5):
        with pytest.raises(RuntimeError, match="shutdown failed") as raised:
            async with resources.lifespan(resources.app):
                pass
    assert raised.value is failure
    _assert_startup_closed(resources, handlers)


BOOTSTRAP_PASSWORD = "Xk7-pw29"


async def test_first_start_password_is_printed_to_the_console(
    tmp_path, capsys, monkeypatch
) -> None:
    """The one-time bootstrap password is shown directly in the startup banner on stdout; no
    password file is created anymore. Console persistence (systemd/Docker/Kubernetes) is an
    accepted operator tradeoff."""
    settings = make_settings(admin_db_path=tmp_path / "data" / "rct.db")
    app = SimpleNamespace(
        state=SimpleNamespace(
            first_start_password=BOOTSTRAP_PASSWORD,
            runtime=SimpleNamespace(settings=settings),
        )
    )

    async def no_listener(self, sockets=None) -> None:
        return None

    # The banner is printed from serve() before uvicorn binds the socket, so stub only the base serve.
    monkeypatch.setattr(uvicorn.Server, "serve", no_listener)
    server = GracefulServer(uvicorn.Config(app), None)
    await server.serve()

    printed = capsys.readouterr().out
    assert BOOTSTRAP_PASSWORD in printed and "FIRST START" in printed
    assert not (settings.admin_db_path.parent / "initial-admin-password").exists()


def test_saved_authentication_opt_out_warns_after_factory_loading(tmp_path, caplog):
    settings = _gate_settings(tmp_path)
    store = AdminStore(settings.admin_db_path, "s" * 48)
    store.initialize()
    store.put("operator_settings", {"auth_required": False})
    store.close()
    with caplog.at_level(logging.WARNING, logger="app.core.config"):
        app = create_app(settings)
    try:
        warnings = [record for record in caplog.records if "authentication is DISABLED" in record.getMessage()]
        assert len(warnings) == 1
        assert app.state.runtime.settings.auth_required is False
    finally:
        app.state.admin_store.close()


def test_failed_application_assembly_closes_store_and_preserves_primary_error(tmp_path, monkeypatch):
    from app.api import app_factory

    stores = []
    failure = RuntimeError("graph assembly failed")
    real_store = AdminStore

    def store(*args):
        result = real_store(*args)
        stores.append(result)
        return result

    def fail_build(*args):
        raise failure

    monkeypatch.setattr(app_factory, "AdminStore", store)
    monkeypatch.setattr(app_factory, "_build", fail_build)
    with pytest.raises(RuntimeError) as raised:
        create_app(_gate_settings(tmp_path))
    assert raised.value is failure
    assert len(stores) == 1 and stores[0]._touch_pool._shutdown


async def test_startup_teardown_cancels_queued_background_restart(monkeypatch):
    from app.api.restart import BackgroundRestart

    resources = _startup_resources(monkeypatch)
    resources.store.password_change_pending = lambda: True
    calls = []
    restart = BackgroundRestart(lambda: calls.append(True), debounce=0, min_interval=0, last_restart=0)
    resources.app.state.background_restart = restart
    async with resources.lifespan(resources.app):
        restart.request("listener", asyncio.get_running_loop())
    await asyncio.sleep(0)
    assert not calls and restart._handle is None
    assert restart.request("late listener", asyncio.get_running_loop()) is False


async def test_shutdown_without_a_coordinator_still_exits():
    instance = GracefulServer(uvicorn.Config(lambda *args: None), SimpleNamespace(shutdown=None))
    instance.request_restart()
    assert instance.should_exit and instance._drained and instance.restart_requested


async def test_signal_handlers_are_restored_when_serving_fails():
    instance = GracefulServer(uvicorn.Config(lambda *args: None), SimpleNamespace(shutdown=None))
    original = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    with pytest.raises(RuntimeError, match="listener failed"), instance.capture_signals():
        assert all(signal.getsignal(sig) != original[sig] for sig in original)
        raise RuntimeError("listener failed")
    assert {sig: signal.getsignal(sig) for sig in original} == original


@pytest.mark.parametrize("returns", [False, True])
async def test_export_watchdog_recovers_after_failure_and_stops_without_restart(monkeypatch, returns):
    from gillbates_watchdog import AlertKind, ServiceState, ServiceSupervisor, SupervisionPolicy

    from app.api import app_factory
    from app.export import pusher
    from tests.conftest import ManualClock

    clock = ManualClock()
    degraded, restarted, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    starts = 0

    class Exporter:
        def __init__(self, *args):
            pass

        async def run(self):
            nonlocal starts
            starts += 1
            if starts == 1:
                if returns:
                    return
                raise RuntimeError("export failed")
            restarted.set()
            try:
                await asyncio.Future()
            finally:
                cleaned.set()

    def supervisor(**kwargs):
        return ServiceSupervisor(
            SupervisionPolicy(crash_limit=1, degraded_retry=1, jitter=0),
            notifier=lambda alert: degraded.set() if alert.kind is AlertKind.DEGRADED else None,
            **kwargs,
        )

    monkeypatch.setattr(pusher, "PushExporter", Exporter)
    monkeypatch.setattr(app_factory, "ServiceSupervisor", supervisor)
    runtime = SimpleNamespace(clock=clock, settings=object(), shutdown=None, export_supervisor=None)
    parts = app_factory._Parts(exporter=object())
    task = asyncio.create_task(app_factory._export_loop(runtime, parts))
    try:
        async with asyncio.timeout(5):
            await degraded.wait()
            owner = runtime.export_supervisor
            status = owner.snapshot()["metrics-export"]
            assert status.state is ServiceState.DEGRADED and status.crashes_total == 1
            assert status.last_exception_type == ("ServiceExitedError" if returns else "RuntimeError")
            assert not parts.service.export_enabled
            clock.advance(1)
            await restarted.wait()
            assert parts.service.export_enabled and starts == 2
            server = GracefulServer(uvicorn.Config(lambda *args: None), runtime)
            server.request_restart()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cleaned.is_set() and not parts.service.export_enabled
            assert owner.snapshot()["metrics-export"].state is ServiceState.STOPPED
            assert runtime.export_supervisor is None and starts == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_export_cancellation_waits_for_cleanup_before_releasing_ownership(monkeypatch):
    from gillbates_watchdog import ServiceState

    from app.api import app_factory
    from app.core.clock import SystemClock
    from app.export import pusher

    started, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Exporter:
        def __init__(self, *args):
            pass

        async def run(self):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release.wait()

    monkeypatch.setattr(pusher, "PushExporter", Exporter)
    runtime = SimpleNamespace(clock=SystemClock(), settings=object(), export_supervisor=None)
    parts = app_factory._Parts(exporter=object())
    task = asyncio.create_task(app_factory._export_loop(runtime, parts))
    try:
        async with asyncio.timeout(5):
            await started.wait()
            owner = runtime.export_supervisor
            task.cancel()
            await cleaning.wait()
            assert not task.done() and runtime.export_supervisor is owner
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert runtime.export_supervisor is None and not parts.service.export_enabled
            assert owner.snapshot()["metrics-export"].state is ServiceState.STOPPED
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("signal_requested", [False, True])
async def test_shutdown_blocks_export_queued_before_its_first_execution(monkeypatch, signal_requested):
    from app.api import app_factory
    from app.core.clock import SystemClock
    from app.export import pusher

    starts = []

    class Exporter:
        def __init__(self, *args):
            starts.append(True)

        async def run(self):
            raise RuntimeError("export must not start during shutdown")

    monkeypatch.setattr(pusher, "PushExporter", Exporter)
    runtime = SimpleNamespace(clock=SystemClock(), settings=object(), shutdown=None, export_supervisor=None)
    parts = app_factory._Parts(exporter=object())
    task = asyncio.create_task(app_factory._export_loop(runtime, parts))
    instance = GracefulServer(uvicorn.Config(lambda *args: None), runtime)
    if signal_requested:
        instance._loop = asyncio.get_running_loop()
        instance.handle_exit(signal.SIGTERM, None)
    else:
        instance.request_restart()
    try:
        await asyncio.sleep(0)
        assert not starts and task.done()
        await task
        assert runtime.export_supervisor is None and not parts.service.export_enabled
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cancelled_password_read_is_drained_before_store_close(monkeypatch):
    resources = _startup_resources(monkeypatch)
    entered, released = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    reads = 0

    def password_pending():
        nonlocal reads
        reads += 1
        if reads > 1:
            loop.call_soon_threadsafe(entered.set)
            assert released.wait(5), "password reader was not released"
            resources.events.append("password read finished")
        return True

    async def drain():
        from app.admin.store_threads import drain_store_threads

        released.set()
        await drain_store_threads()
        resources.events.append("store threads drained")

    from app.api import app_factory

    resources.store.password_change_pending = password_pending
    monkeypatch.setattr(app_factory, "drain_store_threads", drain)
    try:
        async with asyncio.timeout(10):
            async with resources.lifespan(resources.app):
                await entered.wait()
        assert resources.events.index("password read finished") < resources.events.index("admin store closed")
    finally:
        released.set()


async def test_cancelled_dispatch_build_joins_and_closes_unpublished_store(tmp_path, monkeypatch):
    from app.api import app_factory

    settings = _gate_settings(tmp_path).model_copy(update={"enable_write_support": False})
    async with running_app(settings, settle=False, authorize=False) as harness:
        entered, released = asyncio.Event(), threading.Event()
        closed = []
        loop = asyncio.get_running_loop()
        bundle = SimpleNamespace(store=SimpleNamespace(close=lambda: closed.append(True)))

        def build(*args):
            loop.call_soon_threadsafe(entered.set)
            assert released.wait(5), "dispatch builder was not released"
            return bundle

        monkeypatch.setattr(app_factory, "_create_dispatch", build)
        harness.runtime.settings = harness.runtime.settings.model_copy(update={"enable_write_support": True})
        task = asyncio.create_task(harness.app.state.enable_dispatch())
        try:
            async with asyncio.timeout(10):
                await entered.wait()
                task.cancel()
                released.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert closed == [True]
            assert harness.runtime.dispatch is None and harness.app.state.dispatch_store is None
        finally:
            released.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("loader", ["_load_spotmarket_config", "_load_weather_config"])
@pytest.mark.parametrize("stored", [None, {"provider": "invalid"}, ValueError("unreadable settings")])
def test_domain_configuration_loaders_keep_independent_default_fallbacks(loader, stored, caplog):
    from app.api import app_factory

    def get(key):
        if isinstance(stored, ValueError):
            raise stored
        return stored

    load = getattr(app_factory, loader)
    assert load(SimpleNamespace(get=get)) == load(None)
    assert bool(caplog.records) is (stored is not None)


def test_first_start_banner_prints_the_password_and_the_url() -> None:
    text = first_start_banner(make_settings(bind_port=8123), BOOTSTRAP_PASSWORD)
    assert BOOTSTRAP_PASSWORD in text  # the password itself is now shown on the console
    assert "FIRST START" in text and "Admin user:" in text
    assert "change this password" in text and "http://127.0.0.1:8123/" in text
    assert text.startswith("\n=") and text.endswith("=\n")


def test_first_start_banner_shows_container_ip_in_a_container(monkeypatch) -> None:
    monkeypatch.setattr(server, "_in_container", lambda: True)
    monkeypatch.setattr(server, "_container_ip", lambda: "172.17.0.5")
    settings = make_settings(
        bind_address="0.0.0.0", bind_port=8123, allow_non_loopback_bind=True
    )
    text = first_start_banner(settings, BOOTSTRAP_PASSWORD)
    assert "http://172.17.0.5:8123/" in text and "127.0.0.1" not in text
    assert BOOTSTRAP_PASSWORD in text and "FIRST START" in text


def test_first_start_banner_keeps_bind_host_outside_a_container(monkeypatch) -> None:
    monkeypatch.setattr(server, "_in_container", lambda: False)
    monkeypatch.setattr(server, "_container_ip", lambda: "172.17.0.5")
    settings = make_settings(
        bind_address="0.0.0.0", bind_port=8123, allow_non_loopback_bind=True
    )
    text = first_start_banner(settings, BOOTSTRAP_PASSWORD)
    assert "http://0.0.0.0:8123/" in text and "172.17.0.5" not in text


def test_first_start_banner_falls_back_when_container_ip_detection_fails(
    monkeypatch,
) -> None:
    monkeypatch.setattr(server, "_in_container", lambda: True)
    monkeypatch.setattr(server, "_container_ip", lambda: None)
    text = first_start_banner(
        make_settings(bind_address="127.0.0.1", bind_port=8123), BOOTSTRAP_PASSWORD
    )
    assert "http://127.0.0.1:8123/" in text  # falls back to the bind host, never raises


def test_first_start_banner_keeps_specific_bind_address_in_a_container(
    monkeypatch,
) -> None:
    monkeypatch.setattr(server, "_in_container", lambda: True)
    monkeypatch.setattr(server, "_container_ip", lambda: "172.17.0.5")
    settings = make_settings(
        bind_address="10.1.2.3", bind_port=8123, allow_non_loopback_bind=True
    )
    text = first_start_banner(settings, BOOTSTRAP_PASSWORD)
    assert "http://10.1.2.3:8123/" in text and "172.17.0.5" not in text
