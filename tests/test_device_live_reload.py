#!/usr/bin/env python3
#
# tests/test_device_live_reload.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Device/inverter list live-reload: PUT /admin/api/settings with a changed devices list applies
to the running gateway/transport/scheduling graph immediately, without an application restart, and
without leaking connections or background tasks across repeated add/remove cycles."""

import asyncio
import contextlib
import socket
from collections.abc import AsyncIterator
from unittest.mock import patch

import pytest

from app.admin.battery_diagnostics import BatteryDiagnosticsRecorder
from app.admin.store import AdminStore
from app.config import DeviceEntry, TransportMode
from app.errors import ConfigError, UnknownDevice
from app.gateway.base import DeviceState
from app.security.tokens import TokenStore
from app.transport.endpoint import EndpointState
from tests.api_helpers import (
    HOST,
    PORT,
    WRITE_TOKEN,
    admin_session_headers,
    make_settings,
    running_app,
)

NEW_HOST = "192.0.2.78"
NEW_PORT = 48900
HEADERS = {"Authorization": f"Bearer {WRITE_TOKEN}"}


@contextlib.asynccontextmanager
async def _prepare_real_store(settings) -> AsyncIterator[AdminStore]:
    """Change the password and mint a write token on the *real* admin store (``settings.admin_db_path``),
    the one ``/admin/api/settings`` actually authenticates bearer tokens against (via ``_store()``);
    ``running_app()`` builds its own, separate store for session/token handling in its own temporary
    directory, which the admin API's bearer-token path never looks at.

    Mirrors ``running_app()``'s pattern: the store is closed in a ``finally`` block so no
    background write (the PAT last-used thread pool) can outlive the test.
    """
    store = AdminStore(settings.admin_db_path, "s" * 48)
    try:
        assert store.change_password(store.initialize(), "a much stronger password")
        with patch("app.admin.store.generate_pat", side_effect=[WRITE_TOKEN]):
            store.create_token("write test token", "read/write", None)
        yield store
    finally:
        store.close()


async def _settled_state(h, device_id: str, timeout: float = 5.0) -> DeviceState:
    """Poll until the device leaves STARTING; raises UnknownDevice itself if the id is unknown."""
    async with asyncio.timeout(timeout):
        while True:
            state = h.runtime.gateway.device_status(device_id).state
            if state is not DeviceState.STARTING:
                return state
            await asyncio.sleep(0.02)


async def test_adding_a_device_takes_effect_without_a_restart(tmp_path):
    settings = make_settings(
        hmac_secret="s" * 48,
        admin_db_path=tmp_path / "rct.db",
        devices=[DeviceEntry(device_id="main", host=HOST, port=PORT)],
    )
    async with _prepare_real_store(settings) as store, running_app(settings) as h:
        HEADERS = await admin_session_headers(h.client, "a much stronger password")
        h.app.state.security.tokens = TokenStore(
            auth_required=settings.auth_required, admin_store=store
        )
        current = (await h.client.get("/admin/api/settings", headers=HEADERS)).json()[
            "settings"
        ]["devices"]

        response = await h.client.put(
            "/admin/api/settings",
            headers=HEADERS,
            json={"devices": [*current, {"host": NEW_HOST, "port": NEW_PORT}]},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert "restart_required" not in body
        assert "devices" in body["live"]
        devices = body["settings"]["devices"]
        assert len(devices) == 2
        new_id = devices[-1]["device_id"]
        assert new_id in h.runtime.devices

        # Reachable through runtime.gateway within this same test process: no application restart.
        state = await _settled_state(h, new_id)
        assert state in (DeviceState.OK, DeviceState.DEGRADED)


async def test_removing_a_device_takes_effect_without_a_restart_and_closes_its_connection(
    tmp_path,
):
    settings = make_settings(
        hmac_secret="s" * 48,
        admin_db_path=tmp_path / "rct.db",
        devices=[
            DeviceEntry(device_id="main", host=HOST, port=PORT),
            DeviceEntry(device_id="extra", host=NEW_HOST, port=NEW_PORT),
        ],
    )
    async with _prepare_real_store(settings) as store, running_app(settings) as h:
        HEADERS = await admin_session_headers(h.client, "a much stronger password")
        h.app.state.security.tokens = TokenStore(
            auth_required=settings.auth_required, admin_store=store
        )
        removed_endpoint = h.runtime.gateway._devices["extra"].endpoint
        current = (await h.client.get("/admin/api/settings", headers=HEADERS)).json()[
            "settings"
        ]["devices"]
        kept = [d for d in current if d["device_id"] != "extra"]

        response = await h.client.put(
            "/admin/api/settings", headers=HEADERS, json={"devices": kept}
        )
        assert response.status_code == 200, response.text
        assert "restart_required" not in response.json()

        assert removed_endpoint.state is EndpointState.DISCONNECTED
        assert "extra" not in h.runtime.devices
        with pytest.raises(UnknownDevice):
            h.runtime.gateway.device_status("extra")


async def test_readdressed_device_relearns_available_pv_strings(tmp_path):
    settings = make_settings(
        hmac_secret="s" * 48,
        admin_db_path=tmp_path / "rct.db",
        devices=[DeviceEntry(device_id="main", host=HOST, port=PORT)],
    )
    async with _prepare_real_store(settings) as store, running_app(settings) as h:
        headers = await admin_session_headers(h.client, "a much stronger password")
        h.app.state.security.tokens = TokenStore(
            auth_required=settings.auth_required, admin_store=store
        )
        cache = h.runtime.gateway._cache
        clock = h.runtime.clock

        def sample(name: str, value: float) -> None:
            cache.put(
                ("main", name),
                value,
                measured_at=clock.now(),
                received_monotonic=clock.monotonic(),
                origin="transaction",
            )

        sample("solar_a_power", 1500.0)
        sample("solar_b_power", 900.0)
        assert h.runtime.energy_readings.readings("main").pv_power_w.stale is False
        current = (await h.client.get("/admin/api/settings", headers=headers)).json()[
            "settings"
        ]["devices"]
        reset = BatteryDiagnosticsRecorder.reset_device
        with patch.object(BatteryDiagnosticsRecorder, "reset_device", autospec=True, side_effect=reset) as reset_spy:
            response = await h.client.put(
                "/admin/api/settings",
                headers=headers,
                json={"devices": [{**current[0], "host": NEW_HOST, "port": NEW_PORT}]},
            )
        assert response.status_code == 200, response.text
        assert [call.args[1] for call in reset_spy.call_args_list] == ["main"]
        sample("solar_a_power", 1200.0)
        pv = h.runtime.energy_readings.readings("main").pv_power_w
        assert pv.value == 1200.0
        assert pv.stale is False


async def test_repeated_add_remove_cycle_does_not_leak_tasks_or_connections(tmp_path):
    """Two full add-then-remove cycles must leave the task count and open-connection count exactly
    where a single steady-state device leaves them — the concrete leak check the feature requires.
    """
    settings = make_settings(
        hmac_secret="s" * 48,
        admin_db_path=tmp_path / "rct.db",
        devices=[DeviceEntry(device_id="main", host=HOST, port=PORT)],
    )
    async with _prepare_real_store(settings) as store, running_app(settings) as h:
        HEADERS = await admin_session_headers(h.client, "a much stronger password")
        h.app.state.security.tokens = TokenStore(
            auth_required=settings.auth_required, admin_store=store
        )
        baseline_tasks = len(h.runtime.tasks)
        baseline_open = h.net.open_now

        async def cycle() -> None:
            current = (
                await h.client.get("/admin/api/settings", headers=HEADERS)
            ).json()["settings"]["devices"]
            added = await h.client.put(
                "/admin/api/settings",
                headers=HEADERS,
                json={"devices": [*current, {"host": NEW_HOST, "port": NEW_PORT}]},
            )
            assert added.status_code == 200, added.text
            devices = added.json()["settings"]["devices"]
            new_id = devices[-1]["device_id"]
            await _settled_state(h, new_id)

            kept = [d for d in devices if d["device_id"] != new_id]
            removed = await h.client.put(
                "/admin/api/settings", headers=HEADERS, json={"devices": kept}
            )
            assert removed.status_code == 200, removed.text

        await cycle()
        assert (
            len(h.runtime.tasks) == baseline_tasks
        ), "task count grew after one add/remove cycle"
        assert (
            h.net.open_now == baseline_open
        ), "open connection count grew after one add/remove cycle"

        await cycle()
        assert (
            len(h.runtime.tasks) == baseline_tasks
        ), "task count grew after a second add/remove cycle"
        assert (
            h.net.open_now == baseline_open
        ), "open connection count grew after a second add/remove cycle"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _inbound_settings(tmp_path, **overrides):
    return make_settings(
        hmac_secret="s" * 48,
        admin_db_path=tmp_path / "rct.db",
        history_ledger_db_path=tmp_path / "rct-history.db",
        transport_mode="inbound",
        inbound_bind_address="127.0.0.1",
        inbound_port=_free_port(),
        inbound_allowed_peers=["127.0.0.0/8"],
        devices=[DeviceEntry(device_id="main", host="127.0.0.1", port=PORT)],
        **{"db_type": "questdb", "questdb_hostname": "localhost", **overrides},
    )


async def test_inbound_app_listens_attaches_the_peer_and_never_dials(tmp_path):
    settings = _inbound_settings(tmp_path)
    async with running_app(settings, settle=False) as h:
        listener = h.app.state.inbound_listener
        assert listener is not None and listener.listening
        endpoint = h.runtime.gateway._devices["main"].endpoint
        _, writer = await asyncio.open_connection(*listener.bind)
        async with asyncio.timeout(2):
            while endpoint.connection_epoch != 1:
                await asyncio.sleep(0.01)
        assert h.net.connects == 0
        writer.close()


async def test_boot_repairs_a_persisted_gateway_without_a_tsdb_setting(tmp_path, caplog):
    store = AdminStore(tmp_path / "rct.db", "s" * 48)
    store.initialize()
    store.put(
        "operator_settings",
        {"transport_mode": "inbound", "inbound_allowed_peers": ["127.0.0.0/8"], "inbound_port": _free_port()},
    )
    store.close()
    settings = make_settings(
        hmac_secret="s" * 48, admin_db_path=tmp_path / "rct.db", history_ledger_db_path=tmp_path / "rct-history.db"
    )
    with caplog.at_level("ERROR", logger="app.api.app_factory"):
        async with running_app(settings, settle=False) as h:
            assert h.app.state.inbound_listener is None
            assert h.app.state.runtime.settings.transport_mode is TransportMode.OUTBOUND
            persisted = h.app.state.admin_store.get("operator_settings")
            assert persisted["transport_mode"] == "outbound"
    assert any("no TSDB setting" in r.getMessage() for r in caplog.records)
async def test_inbound_bind_failure_aborts_the_startup(tmp_path):
    settings = _inbound_settings(tmp_path)
    async with await asyncio.start_server(
        lambda r, w: None, "127.0.0.1", settings.inbound_port
    ):
        with pytest.raises(ConfigError, match="inbound_bind_failed"):
            async with running_app(settings, settle=False):
                pass


async def test_outbound_app_starts_no_listener(tmp_path):
    settings = make_settings(hmac_secret="s" * 48, admin_db_path=tmp_path / "rct.db")
    async with running_app(settings, settle=False) as h:
        assert h.app.state.inbound_listener is None
        assert h.app.state.inbound_registry is None


async def test_device_list_change_retargets_the_inbound_registry(tmp_path):
    settings = _inbound_settings(tmp_path)
    async with running_app(settings, settle=False) as h:
        registry = h.app.state.inbound_registry
        listener = h.app.state.inbound_listener
        h.runtime.settings = settings.model_copy(
            update={
                "devices": [DeviceEntry(device_id="main", host="127.0.0.2", port=PORT)]
            }
        )
        await h.app.state.reconfigure_devices()
        endpoint = h.runtime.gateway._devices["main"].endpoint
        _, stale = await asyncio.open_connection(*listener.bind)
        _, current = await asyncio.open_connection(
            *listener.bind, local_addr=("127.0.0.2", 0)
        )
        async with asyncio.timeout(2):
            while endpoint.connection_epoch != 1:
                await asyncio.sleep(0.01)
        assert registry.counters["rejected_peer"] == 1
        stale.close()
        current.close()
async def test_inbound_receive_only_runs_no_device_job_and_sends_nothing(tmp_path):
    settings = _inbound_settings(
        tmp_path, enable_write_support=True, enable_periodic_reads=True
    )
    assert settings.enable_write_support is False  # inbound never enables writes
    async with running_app(settings, settle=False) as h:
        listener = h.app.state.inbound_listener
        binding = h.runtime.gateway._devices["main"]
        _, writer = await asyncio.open_connection(*listener.bind)
        async with asyncio.timeout(2):
            while binding.endpoint.connection_epoch != 1:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        assert binding.periodic is None  # receive_only registers nothing
        assert h.net.connects == 0
        assert h.net.writes == 0
        assert binding.endpoint.counters.transactions == 0
        writer.close()
async def test_event_export_wires_the_sink_and_flushes_the_spool_on_shutdown(tmp_path):
    settings = make_settings(
        hmac_secret="s" * 48,
        admin_db_path=tmp_path / "rct.db",
        history_ledger_db_path=tmp_path / "rct-history.db",
        db_type="influxdb_v2",
        influxdb_hostname="http://127.0.0.1:1",
        influxdb_token="t",
        influxdb_organization="o",
        influxdb_bucket="b",
        event_export_enabled=True,
        event_spool_enabled=True,
    )
    async with running_app(settings, settle=False) as h:
        sink = h.runtime.gateway._sample_sink
        metric = h.runtime.catalog.preselected()[0]
        sink.sample("main", metric, 1.0, h.runtime.clock.now())
    from app.export.events import EventSpool

    assert EventSpool(tmp_path / "rct-events.db").count == 1


async def test_history_sync_is_wired_only_when_enabled(tmp_path):
    options = {
        "hmac_secret": "s" * 48,
        "admin_db_path": tmp_path / "rct.db",
        "history_ledger_db_path": tmp_path / "rct-history.db",
        "db_type": "influxdb_v2",
        "influxdb_hostname": "http://127.0.0.1:1",
        "influxdb_token": "t",
        "influxdb_organization": "o",
        "influxdb_bucket": "b",
    }
    async with running_app(make_settings(**options), settle=False) as h:
        assert getattr(h.app.state, "history_scheduler", None) is None
    options.update(history_sync_enabled=True, influxdb_history_bucket="h")
    async with running_app(make_settings(**options), settle=False) as h:
        assert h.app.state.history_scheduler is not None
        assert h.app.state.history_engine is not None
        assert h.app.state.inbound_status.history is h.app.state.history_reporter
    assert (tmp_path / "rct-history.db").exists()
