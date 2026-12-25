#!/usr/bin/env python3
#
# tests/test_settings_live_apply.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Every saved setting takes effect on its own: live in place, or by a debounced background re-exec."""

import asyncio
import contextlib
import logging
import socket
from types import SimpleNamespace

import pytest
import uvicorn

import app.__main__ as entry
from app.admin.store import AdminStore
from app.api import server
from app.api.app_factory import create_app
from app.api.restart import BackgroundRestart, _current_listener_holds, in_container, probe_listener
from app.core.errors import ReconfigurationBuildError
from tests.api_helpers import admin_session_headers, make_settings, running_app

PASSWORD = "a much stronger password"


@pytest.fixture(autouse=True)
def _restore_root_log_level():
    level = logging.getLogger().level
    yield
    logging.getLogger().setLevel(level)


@contextlib.asynccontextmanager
async def _admin(tmp_path, **overrides):
    settings = make_settings(hmac_secret="s" * 48, admin_db_path=tmp_path / "rct.db", **overrides)
    store = AdminStore(settings.admin_db_path, "s" * 48)
    try:
        assert store.change_password(store.initialize(), PASSWORD)  # jobs start without the password gate
    finally:
        store.close()
    async with running_app(settings, authorize=False) as h:
        yield h, await admin_session_headers(h.client, PASSWORD)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _fake_restarter(app, calls: list[str], *, debounce: float = 0.2):
    old = app.state.background_restart
    app.state.background_restart = BackgroundRestart(
        lambda: calls.append("restart"), needed=old._needed, debounce=debounce, min_interval=0, last_restart=0
    )


async def _put(h, headers, body):
    return await h.client.put("/admin/api/settings", headers=headers, json=body)


async def test_log_level_is_environment_only_and_rejected_by_settings_api(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        previous = logging.getLogger().level
        view = (await h.client.get("/admin/api/settings")).json()
        assert "log_level" not in view["settings"]
        assert "log_level" not in view["live"]
        for level in ("DEBUG", "INFO", "WARNING", "ERROR", "LOUD"):
            rejected = await _put(h, headers, {"log_level": level})
            assert rejected.status_code == 400
        assert logging.getLogger().level == previous
        assert h.app.state.runtime.settings.log_level == "INFO"
        assert "log_level" not in h.app.state.admin_store.get("operator_settings")


def test_environment_log_level_wins_over_file_and_saved_gui_value(tmp_path, monkeypatch):
    env_file = tmp_path / "settings.env"
    env_file.write_text("LOG_LEVEL=WARNING\n")
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.setenv("HMAC_SECRET", "s" * 48)
    monkeypatch.setenv("ADMIN_DB_PATH", str(tmp_path / "rct.db"))
    store = AdminStore(tmp_path / "rct.db", "s" * 48)
    store.initialize()
    store.put("operator_settings", {"log_level": "INVALID", "docs_public": True})
    store.close()

    settings = entry._load(env_file)
    assert settings.log_level == "ERROR"
    app = create_app(settings)
    assert app.state.runtime.settings.log_level == "ERROR"
    assert logging.getLogger().level == logging.ERROR
    assert app.state.runtime.settings.docs_public is True
    assert "log_level" not in app.state.admin_store.get("operator_settings")
    app.state.admin_store.close()

    monkeypatch.delenv("LOG_LEVEL")
    assert entry._load(env_file).log_level == "WARNING"
    env_file.write_text("")
    assert entry._load(env_file).log_level == "INFO"


async def test_saving_other_settings_cannot_reapply_a_stored_log_level(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        saved = h.app.state.admin_store.get("operator_settings")
        h.app.state.admin_store.put("operator_settings", {**saved, "log_level": "DEBUG"})
        previous = logging.getLogger().level
        response = await _put(h, headers, {"docs_public": True})
        assert response.status_code == 200
        assert h.app.state.runtime.settings.log_level == "INFO"
        assert h.app.state.admin_desired_settings.log_level == "INFO"
        assert logging.getLogger().level == previous
        assert "log_level" not in h.app.state.admin_store.get("operator_settings")


async def test_proxy_trust_swaps_the_client_ip_resolver_atomically(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        before = h.app.state.security.client_ip
        assert before.resolve("203.0.113.9", {"x-forwarded-for": "198.51.100.7"}) == "203.0.113.9"
        saved = await _put(h, headers, {"trusted_proxies": ["203.0.113.0/24"], "forwarded_header": "X-Forwarded-For"})
        assert saved.status_code == 200 and saved.json()["applying"] is False
        after = h.app.state.security.client_ip
        assert after is not before
        assert after.resolve("203.0.113.9", {"x-forwarded-for": "198.51.100.7"}) == "198.51.100.7"
        # A header without any trusted proxy is refused as a whole; the running resolver stays.
        refused = await _put(h, headers, {"trusted_proxies": [], "forwarded_header": "X-Forwarded-For"})
        assert refused.status_code == 400
        assert h.app.state.security.client_ip is after


async def test_changed_metric_selection_rebuilds_collection_and_failure_restores_the_old_one(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        view = (await h.client.get("/admin/api/parameters")).json()
        numeric = [p["name"] for p in view["available"] if p["exportable"]]
        original = view["exposed_names"]
        wanted = [name for name in numeric if name not in original][:2]
        rebuilds: list[str] = []

        async def rebuilt() -> None:
            rebuilds.append("ok")

        h.app.state.reconfigure_devices = rebuilt
        body = {"exposed_names": wanted, "write_names": []}
        saved = await h.client.put("/admin/api/parameters", headers=headers, json=body)
        assert saved.status_code == 200 and "restart_required" not in saved.json()
        assert rebuilds == ["ok"] and h.app.state.admin_store.get("exposed_names") == wanted
        same = await h.client.put("/admin/api/parameters", headers=headers, json=body)
        assert same.status_code == 200 and rebuilds == ["ok"]  # an unchanged selection rebuilds nothing

        async def refused() -> None:
            raise ReconfigurationBuildError("boom")

        h.app.state.reconfigure_devices = refused
        failed = await h.client.put(
            "/admin/api/parameters", headers=headers, json={"exposed_names": original, "write_names": []}
        )
        assert failed.status_code == 409
        assert h.app.state.admin_store.get("exposed_names") == wanted  # saved back: store matches collector


async def test_failed_write_enable_still_applies_export_and_device_changes(tmp_path, monkeypatch):
    from app.admin import api
    from app.core.errors import ConfigError

    async with _admin(tmp_path) as (h, headers):
        calls = []

        def failed_enable(*args):
            raise ConfigError("bad allowlist")

        monkeypatch.setattr(api, "_enable_write_support", failed_enable)
        monkeypatch.setattr(api, "_restart_export", lambda request: calls.append("export"))
        monkeypatch.setattr(api, "_reconfigure_devices", lambda *args: calls.append("devices"))
        response = await _put(h, headers, {"enable_write_support": True, "db_type": "questdb",
                                           "questdb_hostname": "localhost", "devices": []})
        assert response.status_code == 409
        assert calls == ["export", "devices"]
        assert h.app.state.runtime.settings.enable_write_support is False
        assert h.app.state.admin_desired_settings.db_type == "questdb"


async def test_stale_inverter_snapshot_cannot_overwrite_another_change(tmp_path, monkeypatch):
    from app.admin import api

    async with _admin(tmp_path) as (h, headers):
        monkeypatch.setattr(api, "_reconfigure_devices", lambda *args: None)
        before = (await h.client.get("/admin/api/settings")).json()["settings"]["devices"]
        added = {"device_id": "other", "host": "192.0.2.50", "port": 8899}
        first = await _put(h, headers, {"devices": [*before, added], "devices_before": before})
        assert first.status_code == 200
        assert "devices_before" not in h.app.state.admin_store.get("operator_settings")
        stale = await _put(h, headers, {"devices": [], "devices_before": before})
        assert stale.status_code == 409
        assert h.app.state.admin_desired_settings.devices[-1].device_id == "other"
        current = first.json()["settings"]["devices"]
        accepted = await _put(h, headers, {"devices": [added], "devices_before": current})
        assert accepted.status_code == 200


async def test_late_rejected_metric_selection_restores_the_previous_selection(tmp_path, monkeypatch):
    from app.admin import api

    async with _admin(tmp_path) as (h, headers):
        original = h.app.state.admin_store.get("exposed_names")
        if original is None:
            original = (await h.client.get("/admin/api/parameters")).json()["exposed_names"]
        entered, release, reverted = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def rejected():
            entered.set()
            await release.wait()
            raise ReconfigurationBuildError("bad selection")

        h.app.state.reconfigure_devices = rejected
        monkeypatch.setattr(api, "_RECONFIGURE_TIMEOUT_SECONDS", 0.02)
        response = await h.client.put("/admin/api/parameters", headers=headers,
                                      json={"exposed_names": [], "write_names": []})
        assert response.status_code == 504
        await entered.wait()
        store = h.app.state.admin_store
        put = store.put

        def observe_put(key, value):
            put(key, value)
            if key == "exposed_names" and value == original:
                h.app.state.loop.call_soon_threadsafe(reverted.set)

        monkeypatch.setattr(store, "put", observe_put)
        release.set()
        await asyncio.wait_for(reverted.wait(), 5)
        assert store.get("exposed_names") == original


async def test_listener_change_restarts_once_in_the_background(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        calls: list[str] = []
        _fake_restarter(h.app, calls)
        first, second = _free_port(), _free_port()
        saved = await _put(h, headers, {"bind_port": first})
        assert saved.status_code == 200 and saved.json()["applying"] is True
        assert (await _put(h, headers, {"bind_port": second})).json()["applying"] is True
        assert calls == []  # debounced: nothing happens inside the request
        await asyncio.sleep(0.6)
        assert calls == ["restart"]  # two quick changes, one restart
        assert h.app.state.admin_desired_settings.bind_port == second


async def test_only_listener_settings_trigger_a_restart(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        calls: list[str] = []
        _fake_restarter(h.app, calls, debounce=0.05)
        for body in ({"docs_public": False}, {"trusted_proxies": ["192.0.2.0/24"]}):
            response = await _put(h, headers, body)
            assert response.status_code == 200 and response.json()["applying"] is False
        await asyncio.sleep(0.3)
        assert calls == []


async def test_outbound_tsdb_changes_never_restart(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        calls: list[str] = []
        _fake_restarter(h.app, calls, debounce=0.05)
        body = {"db_type": "questdb", "questdb_hostname": "localhost"}
        assert (await _put(h, headers, body)).json()["applying"] is False
        assert (await _put(h, headers, {"db_type": None})).json()["applying"] is False
        await asyncio.sleep(0.3)
        assert calls == []


async def test_reverting_the_listener_before_the_timer_fires_cancels_the_restart(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        calls: list[str] = []
        _fake_restarter(h.app, calls)
        running = h.app.state.runtime.settings.bind_port
        assert (await _put(h, headers, {"bind_port": _free_port()})).json()["applying"] is True
        assert (await _put(h, headers, {"bind_port": running})).json()["applying"] is False
        await asyncio.sleep(0.6)
        assert calls == []


async def test_unbindable_listener_is_refused_and_nothing_changes(tmp_path):
    async with _admin(tmp_path) as (h, headers):
        calls: list[str] = []
        _fake_restarter(h.app, calls, debounce=0.05)
        before = h.app.state.admin_desired_settings
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            busy = taken.getsockname()[1]
            refused = await _put(h, headers, {"bind_port": busy})
        assert refused.status_code == 409 and "previous listener stays active" in refused.json()["detail"]
        assert h.app.state.admin_desired_settings == before
        assert h.app.state.admin_store.get("operator_settings").get("bind_port") != busy
        await asyncio.sleep(0.2)
        assert calls == []


async def test_settings_view_tells_the_ui_whether_the_service_runs_in_a_container(tmp_path, monkeypatch):
    async with _admin(tmp_path) as (h, _headers):
        monkeypatch.setattr("app.admin.api.in_container", lambda: False)
        assert (await h.client.get("/admin/api/settings")).json()["in_container"] is False
        monkeypatch.setattr("app.admin.api.in_container", lambda: True)
        assert (await h.client.get("/admin/api/settings")).json()["in_container"] is True


@pytest.mark.parametrize(("env", "marker", "expected"), [("1", False, True), ("", True, True), ("", False, False)])
def test_container_detection_uses_the_image_flag_or_a_runtime_marker(monkeypatch, env, marker, expected):
    monkeypatch.setenv("RCT_API_CONTAINER", env)
    monkeypatch.setattr("os.path.exists", lambda path: marker and path == "/.dockerenv")
    assert in_container() is expected


def test_probe_tolerates_the_own_port_and_refuses_a_foreign_address():
    with socket.socket() as own:
        own.bind(("127.0.0.1", 0))
        own.listen()
        port = own.getsockname()[1]
        # Same address, unchanged port: the busy port is the service's own listener.
        assert probe_listener("127.0.0.1", port, port_unchanged=True, current_address="127.0.0.1") is None
        assert probe_listener("127.0.0.1", port, port_unchanged=False, current_address="127.0.0.1") is not None
        # A wildcard current listener covers the whole port, so EADDRINUSE there is still our own.
        assert probe_listener("127.0.0.1", port, port_unchanged=True, current_address="0.0.0.0") is None
    assert "cannot listen" in probe_listener("203.0.113.77", 40000, port_unchanged=True, current_address="203.0.113.77")


def test_current_listener_holds_only_a_covering_bind():
    # Same specific address or a wildcard current listener covers an EADDRINUSE on the unchanged port.
    assert _current_listener_holds("127.0.0.1", "127.0.0.1", port_unchanged=True) is True
    assert _current_listener_holds("192.168.1.5", "0.0.0.0", port_unchanged=True) is True
    assert _current_listener_holds("::1", "::", port_unchanged=True) is True
    # Two different specific addresses on the same port: the busy address belongs to another
    # process, not the current listener — this is the P2-3 case that must stay an error.
    assert _current_listener_holds("192.168.1.5", "127.0.0.1", port_unchanged=True) is False
    # A changed port is never covered by the current listener.
    assert _current_listener_holds("127.0.0.1", "127.0.0.1", port_unchanged=False) is False
    assert _current_listener_holds("127.0.0.1", "::", port_unchanged=True) is False


def test_wildcard_probe_does_not_hide_a_foreign_listener_on_another_address():
    with socket.socket() as own, socket.socket() as foreign:
        own.bind(("127.0.0.1", 0))
        own.listen()
        port = own.getsockname()[1]
        foreign.bind(("127.0.0.2", port))
        foreign.listen()
        assert probe_listener("0.0.0.0", port, port_unchanged=True, current_address="127.0.0.1") is not None


async def test_restart_guard_clamps_a_backwards_wall_clock(monkeypatch):
    loop = asyncio.get_running_loop()
    delays = []
    original = loop.call_later

    def call_later(delay, callback, *args, **kwargs):
        delays.append(delay)
        return original(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", call_later)
    restart = BackgroundRestart(lambda: None, last_restart=1000, wall_clock=lambda: 100, min_interval=30)
    try:
        restart._arm("listener")
        assert delays == [30]
    finally:
        restart.cancel()


async def test_background_restart_keeps_a_minimum_distance_after_a_restart():
    calls: list[str] = []
    loop = asyncio.get_running_loop()
    restart = BackgroundRestart(
        lambda: calls.append("restart"), debounce=0.01, min_interval=1.0, last_restart=100.0, wall_clock=lambda: 100.7
    )
    restart.request("listener", loop)
    await asyncio.sleep(0.15)
    assert calls == []  # a restart right after a restart waits out the guard instead of looping
    restart.cancel()


def test_restart_hands_the_inverters_back_before_the_process_is_replaced(monkeypatch):
    order: list[str] = []

    async def shutdown() -> int:
        order.append("handback")
        return 0

    app = SimpleNamespace(state=SimpleNamespace(runtime=SimpleNamespace(shutdown=SimpleNamespace(run=shutdown))))

    async def fake_serve(self, sockets=None) -> None:
        app.state.server_restart()  # what the background restarter calls on the event loop
        await self._drain
        order.append("listener closed")

    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    monkeypatch.setattr(server, "_reexec", lambda: order.append("re-exec"))
    settings = make_settings()
    assert server.run_server(app, settings) == 0
    assert order == ["handback", "listener closed", "re-exec"]


def test_failed_reexec_exits_nonzero_so_the_supervisor_restarts(monkeypatch):
    app = SimpleNamespace(state=SimpleNamespace(runtime=SimpleNamespace(shutdown=None)))

    async def fake_serve(self, sockets=None) -> None:
        self.restart_requested = True

    def broken() -> None:
        raise OSError("exec failed")

    monkeypatch.setattr(uvicorn.Server, "serve", fake_serve)
    monkeypatch.setattr(server, "_reexec", broken)
    assert server.run_server(app, make_settings()) == 1
