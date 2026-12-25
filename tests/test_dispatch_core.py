#!/usr/bin/env python3
#
# tests/test_dispatch_core.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Battery dispatch strategies, persistence and state-machine safety invariants."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.errors import DeviceApiError
from app.dispatch.capabilities import (
    CapabilityName,
    CapabilityRecord,
    CapabilityRegistry,
    CapabilityStatus,
)
from app.dispatch.controller import (
    DispatchController,
    DispatchRejected,
    ReconfigurationRejected,
)
from app.dispatch.gating import should_write
from app.dispatch.live_limit import ChargePowerLimit
from app.dispatch.models import (
    ControlTelemetry,
    DeviceControlSnapshot,
    DeviceLimits,
    DispatchCommand,
    DispatchConfig,
    DispatchIntent,
    DispatchMode,
    DispatchRecord,
    DispatchRecordCorrupt,
    DispatchState,
    PowerDirection,
    PowerSetpoint,
    StopReason,
)
from app.dispatch.soc_policy import SocTargetPolicyRegistry
from app.dispatch.store import DispatchStore
from app.dispatch.strategy import calculate_setpoint
from app.gateway.base import WriteOutcome
from app.gateway.conventions import RctSocTargetConvention
from tests.conftest import ManualClock


def telemetry(*, soc: float = 50, grid: float = 1200, battery: float = 0) -> ControlTelemetry:
    return ControlTelemetry(
        soc,
        0,
        "device",
        grid,
        0,
        "device",
        PowerSetpoint(PowerDirection.DISCHARGE, battery) if battery else PowerSetpoint(),
        0,
        "device",
        1200,
        0,
    )


def test_discharge_strategy_tracks_grid_import_without_export() -> None:
    config = DispatchConfig(grid_import_reserve_w=100, grid_control_deadband_w=200)
    setpoint = calculate_setpoint(
        DispatchMode.DISCHARGE_TO_LOAD,
        telemetry(grid=1200),
        target_soc_percent=20,
        max_power_w=5000,
        config=config,
        last=PowerSetpoint(),
    )
    assert setpoint == PowerSetpoint(PowerDirection.DISCHARGE, 1100)
    within_deadband = calculate_setpoint(
        DispatchMode.DISCHARGE_TO_LOAD,
        telemetry(grid=150),
        target_soc_percent=20,
        max_power_w=5000,
        config=config,
        last=setpoint,
    )
    assert within_deadband == setpoint
    at_zero_import = calculate_setpoint(
        DispatchMode.DISCHARGE_TO_LOAD,
        telemetry(grid=0),
        target_soc_percent=20,
        max_power_w=5000,
        config=config,
        last=setpoint,
    )
    assert at_zero_import == PowerSetpoint(PowerDirection.DISCHARGE, 1000)
    no_export = calculate_setpoint(
        DispatchMode.DISCHARGE_TO_LOAD,
        telemetry(grid=-50),
        target_soc_percent=20,
        max_power_w=5000,
        config=config,
        last=setpoint,
    )
    assert no_export.watts == 950


def test_charge_strategy_stops_at_target() -> None:
    assert calculate_setpoint(
        DispatchMode.CHARGE_FROM_GRID,
        telemetry(soc=80),
        target_soc_percent=80,
        max_power_w=3000,
        config=DispatchConfig(),
        last=PowerSetpoint(PowerDirection.CHARGE, 3000),
    ) == PowerSetpoint()


def test_dispatch_store_is_full_sync_and_round_trips(tmp_path: Path) -> None:
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    record = DispatchRecord("main", state=DispatchState.PRECHECK)
    store.put(record)
    loaded = store.get("main")
    assert loaded is not None and loaded.state is DispatchState.PRECHECK
    with store.connect() as db:
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_dispatch_store_rejected_put_does_not_mutate_the_caller_record_or_clobber(tmp_path: Path) -> None:
    """A rejected (stale) put() must leave the caller's object untouched, so a naive retry of the
    SAME object cannot later pass the CAS check and overwrite data a concurrent writer committed.
    """
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    stale = DispatchRecord("main", state=DispatchState.PRECHECK)
    store.put(stale)  # version 0 -> 1
    assert stale.record_version == 1

    # A concurrent writer loads its own copy and advances it independently (version 1 -> 2).
    newer = store.get("main")
    assert newer is not None
    newer.state = DispatchState.CHARGING
    newer.intent = DispatchIntent(
        operation_id="concurrent-writer",
        mode=DispatchMode.CHARGE_FROM_GRID,
        target_soc_percent=80.0,
        max_power_w=2000.0,
        max_power_w_requested=2000.0,
        valid_until=datetime(2026, 10, 6, 13, 0, tzinfo=UTC),
        valid_until_requested=datetime(2026, 10, 6, 13, 0, tzinfo=UTC),
        created_at=datetime(2026, 10, 6, 12, 0, tzinfo=UTC),
    )
    # CHARGING is a hardware-touching state, so the record must carry a snapshot to round-trip
    # through get()/from_dict() (the P2-04 snapshot invariant); this test exercises the CAS check.
    newer.snapshot = DeviceControlSnapshot(PowerSetpoint(), 0.5, 0, False, datetime(2026, 10, 6, 12, 0, tzinfo=UTC))
    store.put(newer)
    assert newer.record_version == 2

    # The original caller still holds its object at version 1 and retries the same put().
    with pytest.raises(RuntimeError, match="stale dispatch record"):
        store.put(stale)
    assert stale.record_version == 1  # unchanged by the rejected attempt

    # The concurrent writer's data must survive: a second put() of the same (still-stale) object
    # must keep failing instead of ever being accepted after the bump the bug used to apply early.
    with pytest.raises(RuntimeError, match="stale dispatch record"):
        store.put(stale)
    assert stale.record_version == 1
    current = store.get("main")
    assert current is not None
    assert current.state is DispatchState.CHARGING
    assert current.record_version == 2


# A dispatch_operations blob whose payload carries only the keys the earliest writer emitted: it
# knows none of the keys later packages added. This is a persisted-blob-shape tolerance case (like
# the snapshot field tolerance), not a schema version — the row lives in the current table and
# recover()/from_dict() must still read it rather than raise on a key it does not find.
_V1_ROW = {
    "device_id": "main",
    "state": "charging",
    "intent": {
        "operation_id": "1f2e3d4c",
        "mode": "charge_from_grid",
        "target_soc_percent": 80.0,
        "max_power_w": 3000.0,
        "max_power_w_requested": 4000.0,
        "valid_until": "2026-10-06T13:00:00+00:00",
        "valid_until_requested": "2026-10-06T14:00:00+00:00",
        "created_at": "2026-10-06T12:00:00+00:00",
    },
    "snapshot": {
        "battery_setpoint": {"direction": "none", "watts": 0.0},
        "soc_target_ratio": 0.5,
        "soc_strategy_code": 4,
        "grid_charge_enabled": False,
        "read_at": "2026-10-06T12:00:00+00:00",
        "all_fresh": True,
    },
    "last_commanded": {"direction": "charge", "watts": 2000.0},
    "last_write_at": "2026-10-06T12:00:05+00:00",
    "stop_reason": None,
    "fault_code": None,
    "restore_required": False,
    "plan": [{"name": "setpoint", "status": "confirmed"}],
    "record_version": 7,
}


def database_with_legacy_shaped_row(path: Path, secret: str, row: dict | None = None) -> DispatchStore:
    """A current dispatch database, optionally holding one row whose blob has the minimal legacy
    key set written directly (not through ``put()``), so a read must tolerate the missing keys."""
    store = DispatchStore(path, secret)
    store.initialize()
    if row is not None:
        with store.connect() as db:
            db.execute(
                """INSERT INTO dispatch_operations(device_id,state,restore_required,updated_at,
                       record_version,encrypted)
                   VALUES(?,?,?,?,?,?)""",
                (
                    row["device_id"],
                    row["state"],
                    int(row["restore_required"]),
                    "2026-10-06T12:00:05+00:00",
                    row["record_version"],
                    store._encrypt(row["device_id"], row),
                ),
            )
    return store


def test_fresh_dispatch_store_creates_the_current_baseline_schema(tmp_path: Path) -> None:
    """A freshly initialized database has exactly the current tables and columns, with no migration
    version marker and no legacy `armed` column; initialize() is idempotent across restarts."""
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    with store.connect() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {
            "dispatch_operations", "dispatch_capabilities", "dispatch_device_config",
            "energy_manager_state", "dispatch_soc_target_policy",
        } <= tables
        energy_columns = {row["name"] for row in db.execute("PRAGMA table_info(energy_manager_state)")}
        assert "mode" in energy_columns
        assert "armed" not in energy_columns
        # The migration version marker is gone: nothing bumps user_version, so it stays 0.
        assert int(db.execute("PRAGMA user_version").fetchone()[0]) == 0
    store.initialize()  # idempotent: a second start must not fail on the existing tables


def test_an_incompatible_old_dispatch_table_fails_instead_of_migrating(tmp_path: Path) -> None:
    """An on-disk table that is not the current baseline (an old dev database) must fail clearly at
    schema setup rather than being silently upgraded."""
    path = tmp_path / "dispatch.db"
    store = DispatchStore(path, "s" * 48)
    with store.connect() as db:
        db.executescript(
            "CREATE TABLE energy_manager_state (device_id TEXT PRIMARY KEY,"
            " armed INTEGER NOT NULL CHECK(armed IN (0,1)), encrypted BLOB NOT NULL) STRICT;"
        )
    with pytest.raises(ValueError, match="does not match the current schema"):
        store.initialize()


def test_dispatch_store_round_trips_capabilities_and_device_configs(tmp_path: Path) -> None:
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    record = CapabilityRecord(
        device_id="main",
        name=CapabilityName.WRITE_PATH,
        status=CapabilityStatus.VERIFIED,
        soc_strategy_external_code=2,
        enum_byte_width=1,
        bool_byte_width=1,
        write_frame_layout_verified=True,
        apply_sequence_verified=True,
        sequence_order_relevant=True,
        verified_device_model="RCT-Power-Storage-DC",
        verified_firmware="1.0.0",
        verified_at=datetime(2026, 10, 6, 12, 0, tzinfo=UTC),
        verified_by="tester",
        note="verified on site",  # required non-blank evidence for a VERIFIED WRITE_PATH (P3-4)
    )
    store.put_capability(record)
    store.put_capability(CapabilityRecord("slave1", CapabilityName.GRID_POWER_SIGN))
    assert sorted(store.get_capabilities(), key=lambda r: r.device_id) == [record, CapabilityRecord("slave1", CapabilityName.GRID_POWER_SIGN)]

    store.put_device_config("main", DeviceLimits(3000, 5000, engineering_mode=True))
    store.put_device_config("main", DeviceLimits(2000, 4000))  # upsert, not a second row
    assert store.get_device_configs() == {"main": DeviceLimits(2000, 4000, engineering_mode=False)}


def test_p2_8_usable_capacity_is_persisted_per_device(tmp_path: Path) -> None:
    """P2-8: usable battery capacity travels per device with the device's dispatch limits and
    round-trips through the authenticated blob. Two devices keep their own distinct capacity, and a
    device stored without one reads back as unset (None) so the Dry-Run plan fails closed."""
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    store.put_device_config("main", DeviceLimits(2000, 4000, usable_capacity_wh=8_000.0))
    store.put_device_config("slave1", DeviceLimits(3000, 5000, usable_capacity_wh=20_000.0))
    store.put_device_config("nocap", DeviceLimits(1000, 2000))
    configs = store.get_device_configs()
    assert configs["main"].usable_capacity_wh == pytest.approx(8_000.0)
    assert configs["slave1"].usable_capacity_wh == pytest.approx(20_000.0)
    assert configs["nocap"].usable_capacity_wh is None


def _seed_settings(**overrides):
    from tests.api_helpers import make_settings

    base = {"dispatch_max_charge_power_w": 3000.0, "dispatch_max_discharge_power_w": 5000.0}
    base.update(overrides)
    return make_settings(**base)


def test_p2_8_seed_migrates_legacy_global_capacity_once_per_device() -> None:
    """P2-8 backward-compat (migration): the legacy global DISPATCH_USABLE_BATTERY_CAPACITY_WH seeds
    a device that has NO per-device capacity yet; a device that already carries its own capacity
    keeps it (the per-device value wins and the global is never applied on top of it)."""
    from app.api.app_factory import _seed_limits

    settings = _seed_settings(dispatch_usable_battery_capacity_wh=9600.0)
    # "slave1" already has its own, different capacity set; "main" has none yet.
    stored = {"slave1": DeviceLimits(3000, 5000, usable_capacity_wh=20_000.0)}
    seeded = _seed_limits(settings, stored)
    assert seeded["main"].usable_capacity_wh == pytest.approx(9600.0)  # seeded from legacy global
    assert seeded["slave1"].usable_capacity_wh == pytest.approx(20_000.0)  # per-device value wins


def test_p2_8_without_legacy_global_a_device_without_capacity_stays_unset() -> None:
    """No legacy global and no per-device value: the device stays without a capacity and later fails
    closed to battery_state_unavailable. The global is never guessed into existence."""
    from app.api.app_factory import _seed_limits

    settings = _seed_settings(dispatch_usable_battery_capacity_wh=None)
    seeded = _seed_limits(settings, {})
    assert seeded["main"].usable_capacity_wh is None
    assert seeded["slave1"].usable_capacity_wh is None


def test_engineering_mode_cleartext_flipped_against_the_blob_reads_as_off(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """P2-01: engineering_mode is authoritative from the authenticated blob. Flipping only the
    cleartext column 0->1 (no Fernet key) must not release dispatch onto unverified hardware — the
    integrity cross-check skips the row, so it reads as engineering mode off."""
    path = tmp_path / "dispatch.db"
    store = DispatchStore(path, "s" * 48)
    store.initialize()
    store.put_device_config("main", DeviceLimits(2000, 4000, engineering_mode=False))
    with store.connect() as db:
        db.execute("UPDATE dispatch_device_config SET engineering_mode=1 WHERE device_id='main'")
    with caplog.at_level("ERROR"):
        assert store.get_device_configs() == {}
    assert "engineering mode stays off" in caplog.text


def test_a_pre_mirror_device_config_row_reads_as_engineering_off_then_reauthenticates(tmp_path: Path) -> None:
    """P2-01 migration: a device-config blob written before engineering_mode was mirrored carries
    no authenticated flag, so the row reads fail closed (engineering mode off) until the next
    trusted put_device_config() re-writes the blob with the mirror."""
    path = tmp_path / "dispatch.db"
    store = DispatchStore(path, "s" * 48)
    store.initialize()
    legacy_blob = store._encrypt("main", {"max_charge_power_w": 2000.0, "max_discharge_power_w": 4000.0})
    with store.connect() as db:
        db.execute(
            "INSERT INTO dispatch_device_config(device_id,engineering_mode,encrypted) VALUES(?,?,?)",
            ("main", 1, legacy_blob),  # cleartext claims engineering mode, blob has no mirror
        )
    assert store.get_device_configs() == {}  # fail closed: the unauthenticated claim is not trusted
    store.put_device_config("main", DeviceLimits(2000, 4000, engineering_mode=True))
    assert store.get_device_configs() == {"main": DeviceLimits(2000, 4000, engineering_mode=True)}


def test_reset_identity_bound_state_keeps_the_power_limits_when_engineering_mode_was_on(
    tmp_path: Path,
) -> None:
    """P3: the reset promises to preserve the power limits (a site property) while clearing the
    identity-bound engineering switch. engineering_mode is authoritative in the authenticated blob,
    so clearing only the cleartext column would make the next read discard the whole row and lose
    the limits. The reset must rewrite both representations, leaving the row readable with the same
    limits and engineering mode off."""
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    store.put_device_config("main", DeviceLimits(2000, 4000, engineering_mode=True))

    store.reset_identity_bound_state(["main"])

    # The row survives and reads back with its limits intact and engineering mode cleared: no
    # integrity mismatch, so nothing is discarded.
    assert store.get_device_configs() == {"main": DeviceLimits(2000, 4000, engineering_mode=False)}
    with store.connect() as db:
        assert db.execute("SELECT engineering_mode FROM dispatch_device_config").fetchone()[0] == 0


def test_reset_identity_bound_state_is_idempotent_and_a_no_op_without_a_config_row(tmp_path: Path) -> None:
    """A device with no stored config row is reset without creating one; resetting a device that is
    already off keeps its limits readable."""
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    store.put_device_config("main", DeviceLimits(2000, 4000, engineering_mode=False))

    store.reset_identity_bound_state(["main", "absent"])

    assert store.get_device_configs() == {"main": DeviceLimits(2000, 4000, engineering_mode=False)}


def test_dispatch_store_status_and_engineering_mode_stay_readable_without_the_secret(tmp_path: Path) -> None:
    """Whether a device is released, and whether it runs in engineering mode, must be visible even
    when the service is down or HMAC_SECRET was rotated."""
    path = tmp_path / "dispatch.db"
    store = DispatchStore(path, "s" * 48)
    store.initialize()
    store.put_capability(
        CapabilityRecord(
            "main",
            CapabilityName.WRITE_PATH,
            status=CapabilityStatus.VERIFIED,
            soc_strategy_external_code=1,
            enum_byte_width=1,
            bool_byte_width=1,
            write_frame_layout_verified=True,
            apply_sequence_verified=True,
            note="verified on site",  # required non-blank evidence for a VERIFIED WRITE_PATH (P3-4)
        )
    )
    store.put_device_config("main", DeviceLimits(3000, 5000, engineering_mode=True))
    other = DispatchStore(path, "r" * 48)
    with other.connect() as db:
        assert db.execute("SELECT status FROM dispatch_capabilities").fetchone()[0] == "verified"
        assert db.execute("SELECT engineering_mode FROM dispatch_device_config").fetchone()[0] == 1
    # An undecryptable row is skipped (reads as unverified), never released.
    assert other.get_capabilities() == []


def test_dispatch_store_detects_a_capability_blob_moved_to_another_row(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The payload is bound to device_id/name, so a copied blob cannot release a second device."""
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    store.put_capability(
        CapabilityRecord(
            "main",
            CapabilityName.WRITE_PATH,
            status=CapabilityStatus.VERIFIED,
            soc_strategy_external_code=1,
            enum_byte_width=1,
            bool_byte_width=1,
            write_frame_layout_verified=True,
            apply_sequence_verified=True,
            note="verified on site",  # required non-blank evidence for a VERIFIED WRITE_PATH (P3-4)
        )
    )
    with store.connect() as db:
        blob = db.execute("SELECT encrypted FROM dispatch_capabilities").fetchone()[0]
        db.execute(
            "INSERT INTO dispatch_capabilities(device_id,name,status,encrypted) VALUES(?,?,?,?)",
            ("slave1", CapabilityName.WRITE_PATH.value, "verified", blob),
        )
    # The copied blob fails its integrity check: the second device is not released and the
    # row is reported, while the genuine row stays readable.
    with caplog.at_level("ERROR", logger="app.dispatch.store"):
        records = store.get_capabilities()
    assert [r.device_id for r in records] == ["main"]
    assert "of device slave1 is unreadable" in caplog.text


class _NoBarrier:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc) -> None:
        return None


class FakeDispatchGateway:
    def restore_barrier(self, device_id: str):
        return _NoBarrier()

    def __init__(self, clock: ManualClock, *, soc_target_policies: SocTargetPolicyRegistry | None = None) -> None:
        self.clock = clock
        self.calls: list[tuple] = []
        self.fail_restore = False
        self.fail_internal = False
        # The same registry instance the controller writes to, exactly as in production.
        self.soc_target_policies = soc_target_policies or SocTargetPolicyRegistry()

    def outcome(self, name: str, value=0) -> WriteOutcome:
        return WriteOutcome(name, value, value, True, False, self.clock.now())

    async def read_soc(self, device_id: str) -> float:
        self.calls.append(("read_soc", device_id))
        return 50

    async def read_control_telemetry(self, device_id: str) -> ControlTelemetry:
        self.calls.append(("telemetry", device_id))
        return telemetry()

    async def read_snapshot(self, device_id: str) -> DeviceControlSnapshot:
        self.calls.append(("snapshot", device_id))
        return DeviceControlSnapshot(PowerSetpoint(), 0.5, 0, False, self.clock.now())

    async def apply_setpoint(self, device_id: str, setpoint: PowerSetpoint) -> WriteOutcome:
        self.calls.append(("setpoint", setpoint.direction, setpoint.watts))
        return self.outcome("power", setpoint.watts)

    async def apply_soc_target(
        self,
        device_id: str,
        *,
        dispatch_mode: DispatchMode,
        stop_target_percent: float,
        soc_percent: float,
    ) -> WriteOutcome:
        # The fake stands in for the RCT adapter, so it records what the adapter would write: the
        # derived register ratio, never the business stop goal it was handed.
        policy = self.soc_target_policies.policy(device_id)
        ratio = RctSocTargetConvention(policy.mode, policy.below_margin_percent).register_ratio(
            dispatch_mode, stop_target_percent=stop_target_percent, soc_percent=soc_percent
        )
        self.calls.append(("soc_target", ratio))
        return self.outcome("soc", ratio)

    async def apply_control_mode(self, device_id: str, *, external: bool) -> WriteOutcome:
        self.calls.append(("control", external))
        return self.outcome("control", external)

    async def apply_internal_strategy(self, device_id: str) -> None:
        self.calls.append(("internal", device_id))
        if self.fail_internal:
            raise DeviceApiError("device_unreachable")

    async def apply_grid_charge(self, device_id: str, *, enabled: bool) -> WriteOutcome:
        self.calls.append(("grid_charge", enabled))
        return self.outcome("grid", enabled)

    async def restore(self, device_id: str, snapshot: DeviceControlSnapshot, step: int) -> WriteOutcome:
        self.calls.append(("restore", step))
        if self.fail_restore:
            raise DeviceApiError("device_unreachable")
        return self.outcome(f"restore-{step}")

    def required_metric_names(self) -> tuple[str, ...]:
        return ()


def verified_registry(*device_ids: str, external_code: int = 1) -> CapabilityRegistry:
    """Every gated capability of ``device_ids`` verified: a test that drives hardware has to say so.

    Only the named devices are released — an unnamed device stays blocked, which is what makes the
    per-device nature of the gate observable in the tests below.
    """
    return CapabilityRegistry(
        CapabilityRecord(
            device_id=device_id,
            name=name,
            status=CapabilityStatus.VERIFIED,
            soc_strategy_external_code=external_code if name is CapabilityName.WRITE_PATH else None,
            enum_byte_width=1,
            bool_byte_width=1,
            write_frame_layout_verified=True,
            apply_sequence_verified=True,
            sequence_order_relevant=True,
            export_limit_zero_blocks_export=True,
            verified_device_model="RCT-Power-Storage-DC",
            verified_firmware="1.0.0",
            verified_by="tester",
        )
        for device_id in device_ids
        for name in CapabilityName
    )


def controller_with_store(
    store: DispatchStore,
    clock: ManualClock,
    gateway: FakeDispatchGateway,
    *,
    capabilities: CapabilityRegistry | None = None,
    limits: dict[str, DeviceLimits] | None = None,
    config: DispatchConfig | None = None,
    live_charge_limit: object | None = None,
) -> DispatchController:
    return DispatchController(
        gateway,
        store,
        clock,
        config or DispatchConfig(),
        limits if limits is not None else {"main": DeviceLimits(3000, 5000)},
        capabilities=capabilities if capabilities is not None else verified_registry("main"),
        soc_target_policies=gateway.soc_target_policies,
        live_charge_limit=live_charge_limit,
    )


def controller(tmp_path: Path, clock: ManualClock, gateway: FakeDispatchGateway, **kwargs) -> DispatchController:
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    return controller_with_store(store, clock, gateway, **kwargs)


async def test_a_version_1_row_without_the_new_keys_recovers_through_the_old_restore_sequence(
    tmp_path: Path,
) -> None:
    """AK-22/E-10: the first recover() after the update must restore, not raise on a missing key."""
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    store = database_with_legacy_shaped_row(tmp_path / "dispatch.db", "s" * 48, _V1_ROW)
    dispatch = controller_with_store(store, clock, gateway)
    await dispatch.recover()
    assert [call for call in gateway.calls if call[0] == "restore"] == [
        ("restore", 0),
        ("restore", 1),
        ("restore", 2),
        ("restore", 3),
    ]
    assert (await dispatch.status("main")).state is DispatchState.IDLE


async def test_charge_apply_and_cancel_restores_snapshot(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    status = await dispatch.submit(
        "main",
        DispatchCommand(
            DispatchMode.CHARGE_FROM_GRID,
            80,
            4000,
            clock.now() + timedelta(hours=1),
        ),
    )
    assert status.state is DispatchState.CHARGING
    assert status.max_power_w == 3000
    assert gateway.calls[:6] == [
        ("read_soc", "main"),
        ("snapshot", "main"),
        ("telemetry", "main"),
        ("control", True),
        ("soc_target", 0.8),
        ("grid_charge", True),
    ]
    stopped = await dispatch.cancel("main")
    assert stopped.state is DispatchState.IDLE
    assert stopped.restore_required is False
    assert [call for call in gateway.calls if call[0] == "restore"] == [
        ("restore", 0),
        ("restore", 1),
        ("restore", 2),
        ("restore", 3),
    ]


async def test_failed_restore_never_becomes_idle(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(
            DispatchMode.DISCHARGE_TO_LOAD,
            20,
            2000,
            clock.now() + timedelta(hours=1),
        ),
    )
    gateway.fail_restore = True
    status = await dispatch.cancel("main")
    assert status.state is DispatchState.FAULT_RESTORE_PENDING
    assert status.restore_required is True


async def test_replace_keeps_snapshot_and_clears_grid_charge_for_discharge(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    first = await dispatch.submit(
        "main",
        DispatchCommand(
            DispatchMode.CHARGE_FROM_GRID,
            80,
            2000,
            clock.now() + timedelta(hours=1),
        ),
    )
    gateway.calls.clear()
    replaced = await dispatch.submit(
        "main",
        DispatchCommand(
            DispatchMode.DISCHARGE_TO_LOAD,
            20,
            2000,
            clock.now() + timedelta(hours=2),
            expected_operation_id=first.operation_id,
        ),
    )
    assert replaced.replaced is True
    assert replaced.operation_id != first.operation_id
    assert ("snapshot", "main") not in gateway.calls
    assert ("grid_charge", False) in gateway.calls


async def test_already_reached_replace_restores_running_operation(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    first = await dispatch.submit(
        "main",
        DispatchCommand(
            DispatchMode.DISCHARGE_TO_LOAD,
            20,
            2000,
            clock.now() + timedelta(hours=1),
        ),
    )

    async def reached_soc(device_id: str) -> float:
        return 90

    gateway.read_soc = reached_soc  # type: ignore[method-assign]
    stopped = await dispatch.submit(
        "main",
        DispatchCommand(
            DispatchMode.CHARGE_FROM_GRID,
            80,
            2000,
            clock.now() + timedelta(hours=2),
            expected_operation_id=first.operation_id,
        ),
    )
    assert stopped.state is DispatchState.IDLE
    assert stopped.stop_reason is not None and stopped.stop_reason.value == "target_reached"
    assert any(call[0] == "restore" for call in gateway.calls)


async def test_expired_recovery_restores_instead_of_reapplying(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(
            DispatchMode.DISCHARGE_TO_LOAD,
            20,
            2000,
            clock.now() + timedelta(minutes=1),
        ),
    )
    gateway.calls.clear()
    clock.advance(120)
    await dispatch.recover()
    assert not any(call[0] == "control" for call in gateway.calls)
    assert any(call[0] == "restore" for call in gateway.calls)


async def test_shutdown_restores_before_transport_teardown(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(
            DispatchMode.CHARGE_FROM_GRID,
            80,
            2000,
            clock.now() + timedelta(hours=1),
        ),
    )
    gateway.calls.clear()
    await dispatch.shutdown_restore()
    assert (await dispatch.status("main")).state is DispatchState.IDLE
    assert any(call[0] == "restore" for call in gateway.calls)


@pytest.mark.parametrize("watts", [-1, -0.01])
def test_power_setpoint_rejects_negative_magnitude(watts: float) -> None:
    with pytest.raises(ValueError):
        PowerSetpoint(PowerDirection.CHARGE, watts)


async def test_force_restore_or_raise_is_a_noop_when_nothing_is_active(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.force_restore_or_raise("main")  # no intent, no restore_required: must not raise
    assert gateway.calls == []


async def test_force_restore_or_raise_restores_an_active_dispatch(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    await dispatch.force_restore_or_raise("main")
    status = await dispatch.status("main")
    assert status.state is DispatchState.IDLE
    assert status.restore_required is False
    assert status.stop_reason is StopReason.DEVICE_RECONFIGURED


async def test_force_restore_or_raise_raises_and_leaves_the_record_in_fault_when_restore_fails(
    tmp_path: Path,
) -> None:
    """This is the P0 safety invariant: a reconfiguration must abort, not swap the graph, when the
    affected device cannot be cleanly restored first."""
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    gateway.fail_restore = True
    with pytest.raises(ReconfigurationRejected) as excinfo:
        await dispatch.force_restore_or_raise("main")
    assert excinfo.value.device_id == "main"
    status = await dispatch.status("main")
    assert status.state is DispatchState.FAULT_RESTORE_PENDING
    assert status.restore_required is True  # the old dispatch state must stay intact, not be dropped


def test_set_limits_replaces_the_live_dict(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    new_limits = {"extra": DeviceLimits(1000, 1000)}
    dispatch.set_limits(new_limits)
    assert dispatch._limits is new_limits




async def test_fault_restore_pending_retries_automatically_once_eligible(tmp_path: Path) -> None:
    """Before the fix: a device that fails one restore attempt stays in FAULT_RESTORE_PENDING
    forever, until an operator explicitly calls cancel()/submit() again. tick() must now retry it
    on its own once ``next_restore_at`` has passed.
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    gateway.fail_restore = True
    stuck = await dispatch.cancel("main")
    assert stuck.state is DispatchState.FAULT_RESTORE_PENDING

    gateway.fail_restore = False
    clock.advance(1)  # next_restore_at was set to the failure time; any advance clears it
    status = await dispatch.tick("main")
    assert status.state is DispatchState.IDLE
    assert status.restore_required is False


async def test_status_never_triggers_a_restore_retry_as_a_side_effect(tmp_path: Path) -> None:
    """status() must stay a pure read; only tick() may act on an eligible retry."""
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    gateway.fail_restore = True
    await dispatch.cancel("main")
    gateway.fail_restore = False
    gateway.calls.clear()
    status = await dispatch.status("main")
    assert status.state is DispatchState.FAULT_RESTORE_PENDING
    assert gateway.calls == []




async def test_tick_recovers_a_stuck_precheck_without_a_snapshot(tmp_path: Path) -> None:
    """P2-03: submit() persists the intent as PRECHECK before read_snapshot(); if that read raises
    there is no cleanup path, so the record stays PRECHECK and its TTL is never processed. tick()
    must now include PRECHECK in its recovery branch. For PRECHECK+snapshot=None _restore_guarded()
    resets to IDLE without a hardware restore (nothing was written yet)."""
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    stuck = DispatchRecord(
        "main",
        state=DispatchState.PRECHECK,
        intent=DispatchIntent(
            operation_id="op-1",
            mode=DispatchMode.CHARGE_FROM_GRID,
            target_soc_percent=80.0,
            max_power_w=2000.0,
            max_power_w_requested=2000.0,
            valid_until=clock.now() + timedelta(hours=1),
            valid_until_requested=clock.now() + timedelta(hours=1),
            created_at=clock.now(),
        ),
    )  # snapshot=None: the crash window right after the first durable-intent write
    store.put(stuck)
    dispatch = controller_with_store(store, clock, gateway)
    status = await dispatch.tick("main")
    assert status.state is DispatchState.IDLE
    # Nothing was written before the stall, so recovery must not drive any hardware restore.
    assert gateway.calls == []




async def test_recover_restores_a_defensively_constructed_precheck_with_snapshot_record(
    tmp_path: Path,
) -> None:
    """submit()'s current write order never leaves PRECHECK with a snapshot already set, so this
    exercises recover()'s defensive branch directly rather than a reachable crash window.
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    record = DispatchRecord(
        "main",
        state=DispatchState.PRECHECK,
        intent=DispatchIntent(
            operation_id="op-1",
            mode=DispatchMode.CHARGE_FROM_GRID,
            target_soc_percent=80.0,
            max_power_w=2000.0,
            max_power_w_requested=2000.0,
            valid_until=clock.now() + timedelta(hours=1),
            valid_until_requested=clock.now() + timedelta(hours=1),
            created_at=clock.now(),
        ),
        snapshot=DeviceControlSnapshot(PowerSetpoint(), 0.5, 1, False, clock.now(), all_fresh=True),
        restore_required=True,
    )
    store.put(record)
    dispatch = controller_with_store(store, clock, gateway)
    await dispatch.recover()
    assert any(call[0] == "restore" for call in gateway.calls)
    assert (await dispatch.status("main")).state is DispatchState.IDLE



async def test_submit_rejects_a_new_dispatch_when_the_fresh_snapshot_read_is_stale(
    tmp_path: Path,
) -> None:
    """A snapshot read with all_fresh=False must not become the basis of a new dispatch: the
    half-written intent is cleaned up via _restore() and the caller sees dispatch_snapshot_stale,
    with the record ending back in IDLE and no setpoint applied.
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)

    async def stale_snapshot(device_id: str) -> DeviceControlSnapshot:
        gateway.calls.append(("snapshot", device_id))
        return DeviceControlSnapshot(PowerSetpoint(), 0.5, 0, False, clock.now(), all_fresh=False)

    gateway.read_snapshot = stale_snapshot  # type: ignore[method-assign]

    with pytest.raises(DispatchRejected, match="dispatch_snapshot_stale"):
        await dispatch.submit(
            "main",
            DispatchCommand(
                DispatchMode.CHARGE_FROM_GRID,
                80,
                2000,
                clock.now() + timedelta(hours=1),
            ),
        )

    # _apply() never ran: no control/soc_target/grid_charge writes from the intended operation.
    assert not any(call[0] in ("control", "soc_target", "grid_charge") for call in gateway.calls)
    # The only setpoint write permitted is _restore()'s own safety stop-to-zero, never a hazard
    # setpoint derived from the (never computed) intent.
    assert all(
        call[1:] == (PowerDirection.NONE, 0.0) for call in gateway.calls if call[0] == "setpoint"
    )
    status = await dispatch.status("main")
    assert status.state is DispatchState.IDLE
    assert status.restore_required is False


async def test_guard_raw_write_refuses_when_dispatch_owns_the_device(tmp_path: Path) -> None:
    """A raw write to a control register must be refused while dispatch controls the device, and the
    ownership check happens under the per-device lock so it is atomic with the write.
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    with pytest.raises(DispatchRejected, match="dispatch_register_locked"):
        async with dispatch.guard_raw_write("main"):
            raise AssertionError("the guarded write must never run while dispatch owns the device")


async def test_guard_raw_write_holds_the_lock_so_a_submit_cannot_interleave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOCTOU: the ownership check and the raw write are one critical section. While a raw write runs
    inside guard_raw_write (device idle, so it is permitted), a concurrent submit() for the same
    device must block on the per-device lock until the write's block exits — it cannot start and
    interleave its control-mode/setpoint writes with the raw write.
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    # This checks lock ordering, not the latency of the eleven FULL-sync apply commits.
    saved: DispatchRecord | None = None

    async def get(device_id: str) -> DispatchRecord:
        return deepcopy(saved) if saved is not None else DispatchRecord(device_id)

    async def put(record: DispatchRecord) -> None:
        nonlocal saved
        if saved is not None and saved.record_version != record.record_version:
            raise RuntimeError("stale dispatch record")
        saved = deepcopy(record)
        saved.record_version += 1
        record.record_version = saved.record_version

    monkeypatch.setattr(dispatch, "_get", get)
    monkeypatch.setattr(dispatch, "_put", put)
    inside = asyncio.Event()
    release = asyncio.Event()
    submitting = asyncio.Event()
    lock = dispatch._lock("main")
    acquire = lock.acquire

    async def acquire_lock() -> bool:
        if lock.locked():
            submitting.set()
        return await acquire()

    monkeypatch.setattr(lock, "acquire", acquire_lock)

    async def raw_write() -> None:
        async with dispatch.guard_raw_write("main"):  # device is idle: permitted
            inside.set()
            await release.wait()  # hold the lock across the "write"

    writer = asyncio.create_task(raw_write())
    submit = None
    try:
        await asyncio.wait_for(inside.wait(), 2)
        submit = asyncio.create_task(
            dispatch.submit(
                "main", DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1))
            )
        )
        # Observe submit at the actual lock acquisition, not after an arbitrary scheduler yield.
        await asyncio.wait_for(submitting.wait(), 2)
        assert not submit.done()
        assert not any(call[0] in ("control", "setpoint", "soc_target", "grid_charge") for call in gateway.calls)
        release.set()
        await writer
        status = await asyncio.wait_for(submit, 2)
        assert status.state is DispatchState.CHARGING  # the submit proceeds once the lock is free
    finally:
        release.set()
        tasks = [writer] if submit is None else [writer, submit]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_submit_refuses_the_first_setpoint_when_control_telemetry_is_stale(tmp_path: Path) -> None:
    """The first setpoint write must obey the same freshness policy as tick(): control telemetry
    older than the configured bound refuses the write, restores to a clean IDLE and reports the
    retryable dispatch_snapshot_stale, so a stale/missing reading can never drive the first write.
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    # control_telemetry_max_age_seconds defaults to 5s; return a reading well past it.
    dispatch = controller(tmp_path, clock, gateway)

    async def stale_telemetry(device_id: str) -> ControlTelemetry:
        gateway.calls.append(("telemetry", device_id))
        return ControlTelemetry(50, 0, "device", 1200, 99, "device", PowerSetpoint(), 99, "device", 1200, 0)

    gateway.read_control_telemetry = stale_telemetry  # type: ignore[method-assign]

    with pytest.raises(DispatchRejected, match="dispatch_snapshot_stale"):
        await dispatch.submit(
            "main",
            DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
        )

    assert not any(call[0] in {"control", "soc_target", "grid_charge", "setpoint", "restore"} for call in gateway.calls)
    status = await dispatch.status("main")
    assert status.state is DispatchState.IDLE
    assert status.restore_required is False


async def test_submit_restores_after_a_non_device_error_during_apply(tmp_path: Path) -> None:
    """Any failure after the first write (not only DeviceApiError) must roll the hardware back."""
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)

    async def broken_grid_charge(device_id: str, *, enabled: bool):
        raise ValueError("boom")

    gateway.apply_grid_charge = broken_grid_charge  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="boom"):
        await dispatch.submit(
            "main",
            DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
        )
    assert [call for call in gateway.calls if call[0] == "restore"] == [("restore", step) for step in range(4)]
    assert (await dispatch.status("main")).state is DispatchState.IDLE




async def test_recover_rereads_the_record_under_the_lock_after_a_concurrent_tick(tmp_path: Path) -> None:
    """A tick landing between store.all() and the device lock must not turn into a stale-CAS abort."""
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    real_all = dispatch._store.all

    def all_then_concurrent_write():
        records = real_all()
        newer = dispatch._store.get("main")
        assert newer is not None
        dispatch._store.put(newer)  # bumps record_version behind the stale copy
        return records

    dispatch._store.all = all_then_concurrent_write
    await dispatch.recover()
    assert (await dispatch.status("main")).state is DispatchState.IDLE


async def test_recover_continues_with_the_next_device_when_one_restore_raises(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(
        tmp_path, clock, gateway, limits={d: DeviceLimits(3000, 5000) for d in ("a", "b")},
        capabilities=verified_registry("a", "b"),
    )
    for device_id in ("a", "b"):
        await dispatch.submit(
            device_id,
            DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
        )
    real_get = dispatch._get

    async def get_failing_for_a(device_id: str):
        if device_id == "a":
            raise RuntimeError("boom")
        return await real_get(device_id)

    dispatch._get = get_failing_for_a
    await dispatch.recover()
    dispatch._get = real_get
    assert (await dispatch.status("b")).state is DispatchState.IDLE


def test_dispatch_store_all_skips_a_row_that_cannot_be_decrypted(tmp_path: Path) -> None:
    store = DispatchStore(tmp_path / "dispatch.db", "s" * 48)
    store.initialize()
    store.put(DispatchRecord("good", state=DispatchState.PRECHECK))
    store.put(DispatchRecord("bad", state=DispatchState.PRECHECK))
    with store.connect() as db:
        db.execute("UPDATE dispatch_operations SET encrypted=? WHERE device_id='bad'", (b"not-a-fernet-token",))
    assert [record.device_id for record in store.all()] == ["good"]


async def test_failed_restore_backs_off_exponentially_with_a_cap(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    gateway.fail_restore = True
    await dispatch.cancel("main")
    delays = []
    for _ in range(12):
        record = await dispatch._get("main")
        assert record.next_restore_at is not None
        delays.append((record.next_restore_at - clock.now()).total_seconds())
        clock.advance(delays[-1])
        await dispatch.tick("main")
    assert delays[:4] == [1, 2, 4, 8]
    assert max(delays) == 30
    record = await dispatch._get("main")
    assert record.restore_attempts == 13


async def test_restore_retry_info_exposes_attempts_and_next_retry(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    assert await dispatch.restore_retry_info("main") == (0, None)
    gateway.fail_restore = True
    await dispatch.cancel("main")
    attempts, next_at = await dispatch.restore_retry_info("main")
    assert attempts == 1 and next_at == clock.now() + timedelta(seconds=1)


def test_a_negative_stored_restore_attempts_counter_is_rejected() -> None:
    """P3-3: a negative retry count cannot be produced by the state machine, so from_dict() must
    fail closed (DispatchRecordCorrupt) rather than silently repair it with max(0, ...). An absent
    counter is still a legitimate pre-field record and defaults to 0."""
    record = DispatchRecord("main")
    data = record.to_dict()
    data["restore_attempts"] = -5
    with pytest.raises(DispatchRecordCorrupt):
        DispatchRecord.from_dict(data)
    del data["restore_attempts"]  # records written before the counter existed
    assert DispatchRecord.from_dict(data).restore_attempts == 0


async def test_recover_reports_an_unreadable_record_as_critical(tmp_path: Path, caplog) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    dispatch._store.put(DispatchRecord("ghost", state=DispatchState.PRECHECK))
    with dispatch._store.connect() as db:
        db.execute("UPDATE dispatch_operations SET encrypted=? WHERE device_id='ghost'", (b"garbage",))
    with caplog.at_level("CRITICAL"):
        await dispatch.recover()
    assert dispatch.unreadable_devices == ("ghost",)
    assert any(r.levelname == "CRITICAL" and "ghost" in r.getMessage() for r in caplog.records)


async def test_recovery_ready_unlatches_after_an_automatic_restore_heals(tmp_path: Path) -> None:
    """C2 self-heal: a failed restore at the startup sweep keeps readiness red, but an automatic
    tick() retry that reaches IDLE must flip recovery_ready() back to green without a restart —
    the regression the former latched snapshot caused.
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    # The startup sweep finds the active record and tries to restore it, but the device is
    # unreachable, so the restore lands in FAULT_RESTORE_PENDING and readiness must stay red.
    gateway.fail_restore = True
    await dispatch.recover()
    assert dispatch.restore_pending_devices == ("main",)
    assert dispatch.recovery_ready() is False

    # The inverter comes back; the automatic retry in tick() heals it.
    gateway.fail_restore = False
    clock.advance(1)
    status = await dispatch.tick("main")
    assert status.state is DispatchState.IDLE
    assert dispatch.restore_pending_devices == ()
    assert dispatch.recovery_ready() is True


async def test_recovery_ready_is_false_until_the_sweep_runs(tmp_path: Path) -> None:
    """A green readiness must never precede the startup recovery sweep, even with nothing pending."""
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    assert dispatch.recovery_ready() is False
    await dispatch.recover()
    assert dispatch.recovery_ready() is True


def test_export_cut_bypasses_deadband_and_interval_for_a_reduction() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    config = DispatchConfig()
    current = PowerSetpoint(PowerDirection.DISCHARGE, 1000)
    desired = PowerSetpoint(PowerDirection.DISCHARGE, 850)
    kwargs = {"now": now, "last_write_at": now, "config": config}
    assert not should_write(desired, current, **kwargs)
    assert should_write(desired, current, export_cut=True, **kwargs)
    # Only a reduction is urgent; an increase still honours the deadband.
    assert not should_write(PowerSetpoint(PowerDirection.DISCHARGE, 1150), current, export_cut=True, **kwargs)


async def test_a_successful_restore_clears_the_fault_code(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    gateway.fail_restore = True
    stuck = await dispatch.cancel("main")
    assert stuck.fault_code == "device_unreachable"
    gateway.fail_restore = False
    clock.advance(1)
    status = await dispatch.tick("main")
    assert status.state is DispatchState.IDLE
    assert status.fault_code is None


async def test_run_lets_an_in_flight_tick_finish_before_a_cancellation_takes_effect(
    tmp_path: Path,
) -> None:
    """C1 regression: a device reconfiguration cancelling ``run()`` must not interrupt a ``tick()``
    that is already mid hardware-write. Without the ``asyncio.shield`` in ``run()``, cancelling the
    outer task while ``apply_setpoint`` is in flight would propagate ``CancelledError`` out of
    ``tick()`` and leave the plan step persisted as "sent" forever, with ``last_commanded`` never
    updated — the record would look CHARGING but the server would no longer know the real setpoint.
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.DISCHARGE_TO_LOAD, 20, 2000, clock.now() + timedelta(hours=1)),
    )
    gateway.calls.clear()

    # tick()'s next telemetry read reports a different grid import than submit() saw, so
    # calculate_setpoint() derives a new desired setpoint and should_write() takes the write branch.
    async def _changed_telemetry(device_id: str) -> ControlTelemetry:
        return telemetry(grid=5000)

    gateway.read_control_telemetry = _changed_telemetry

    # Make the next apply_setpoint() hang until the test releases it, so the cancellation below
    # lands while tick() is provably inside the hardware write.
    entered_write = asyncio.Event()
    release_write = asyncio.Event()
    original_apply_setpoint = gateway.apply_setpoint

    async def _blocking_apply_setpoint(device_id: str, setpoint):
        entered_write.set()
        await release_write.wait()
        return await original_apply_setpoint(device_id, setpoint)

    gateway.apply_setpoint = _blocking_apply_setpoint

    run_task = asyncio.create_task(dispatch.run("main"))
    await asyncio.sleep(0)  # let run() reach its first clock.sleep() and register as a sleeper
    clock.advance(dispatch._config.cycle_interval_seconds)  # wake run()'s sleep, it starts tick()
    await asyncio.wait_for(entered_write.wait(), timeout=5)

    run_task.cancel()
    await asyncio.sleep(0)  # let the cancellation reach the shield
    assert not run_task.done()  # shielded: the in-flight tick must still be running

    release_write.set()
    with pytest.raises(asyncio.CancelledError):
        await run_task

    status = await dispatch.status("main")
    # The write completed and was persisted ("confirmed"), not left stuck at "sent"/half-written.
    assert status.state is DispatchState.DISCHARGING
    assert any(call[0] == "setpoint" for call in gateway.calls)


class FakeLiveChargeLimitProvider:
    """A configurable Live Charge Envelope producer for the controller tests.

    ``limit`` is the ``ChargePowerLimit | None`` returned for every device. Swapping it mid-test
    models a live hardware ceiling that appears, drops or expires between ticks.
    """

    def __init__(self, limit: ChargePowerLimit | None = None) -> None:
        self.limit = limit

    def live_charge_limit(self, device_id: str) -> ChargePowerLimit | None:
        return self.limit


async def _submit_charge(dispatch: DispatchController, clock: ManualClock, max_power_w: float = 3000) -> None:
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, max_power_w, clock.now() + timedelta(hours=1)),
    )


async def test_fresh_live_limit_below_static_clamps_the_charge_setpoint(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    provider = FakeLiveChargeLimitProvider(ChargePowerLimit(1500, clock.now(), "test"))
    dispatch = controller(tmp_path, clock, gateway, live_charge_limit=provider)
    # The apply during submit already clamps the initial setpoint to the live ceiling.
    await _submit_charge(dispatch, clock)
    status = await dispatch.status("main")
    assert status.commanded_direction is PowerDirection.CHARGE
    assert status.commanded_power_w == 1500


async def test_stale_live_limit_is_ignored_and_the_static_bound_governs(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    # Measured well beyond the freshness window: treated as absent.
    provider = FakeLiveChargeLimitProvider(ChargePowerLimit(1500, clock.now() - timedelta(seconds=60), "test"))
    dispatch = controller(tmp_path, clock, gateway, live_charge_limit=provider)
    await _submit_charge(dispatch, clock)
    status = await dispatch.status("main")
    assert status.commanded_power_w == 3000  # the configured static DeviceLimits.max_charge_power_w


async def test_missing_live_limit_falls_back_to_the_static_bound(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    provider = FakeLiveChargeLimitProvider(None)  # inert-until-verified: no live ceiling
    dispatch = controller(tmp_path, clock, gateway, live_charge_limit=provider)
    await _submit_charge(dispatch, clock)
    status = await dispatch.status("main")
    assert status.commanded_power_w == 3000


async def test_a_downward_live_limit_step_while_charging_is_written_immediately(tmp_path: Path) -> None:
    """A derate must bypass the deadband and the min-write interval."""
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    provider = FakeLiveChargeLimitProvider(None)
    dispatch = controller(tmp_path, clock, gateway, live_charge_limit=provider)
    await _submit_charge(dispatch, clock)  # commands 3000 W, last_write_at = now
    gateway.calls.clear()

    # Still inside the min-write interval; a tiny downward derate (100 W, inside the 200 W deadband)
    # must still be written at once because it is a safety derate.
    provider.limit = ChargePowerLimit(2900, clock.now(), "test")
    status = await dispatch.tick("main")
    assert status.commanded_power_w == 2900
    assert ("setpoint", PowerDirection.CHARGE, 2900.0) in gateway.calls


async def test_an_upward_live_limit_step_obeys_the_normal_deadband(tmp_path: Path) -> None:
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    provider = FakeLiveChargeLimitProvider(ChargePowerLimit(2800, clock.now(), "test"))
    dispatch = controller(tmp_path, clock, gateway, live_charge_limit=provider)
    await _submit_charge(dispatch, clock)  # commands 2800 W (clamped), last_write_at = now
    gateway.calls.clear()

    # The ceiling rises by 100 W, within the deadband and inside the min-write interval: an increase
    # is not urgent, so no write is issued and the commanded power stays put.
    provider.limit = ChargePowerLimit(2900, clock.now(), "test")
    status = await dispatch.tick("main")
    assert status.commanded_power_w == 2800
    assert not any(call[0] == "setpoint" for call in gateway.calls)


async def test_a_live_limit_that_drops_then_rises_recovers_to_the_durable_bound(tmp_path: Path) -> None:
    """AC-9: the live clamp is a TRANSIENT execution ceiling. A momentary low live limit must never
    permanently lower the durable DispatchIntent.max_power_w, so once the limit rises again the
    commanded power rises back up to the configured static bound (3000 W here).
    """
    clock = ManualClock()
    gateway = FakeDispatchGateway(clock)
    provider = FakeLiveChargeLimitProvider(None)
    dispatch = controller(tmp_path, clock, gateway, live_charge_limit=provider)
    await _submit_charge(dispatch, clock)  # durable intent.max_power_w = 3000, commands 3000 W

    # 1) The live limit drops to 1000 W: immediate derate down to 1000 W.
    provider.limit = ChargePowerLimit(1000, clock.now(), "test")
    status = await dispatch.tick("main")
    assert status.commanded_power_w == 1000
    assert status.max_power_w == 3000  # the durable bound is untouched

    # 2) The live limit rises back to 2500 W (below static). An increase obeys the min-write
    # interval, so advance past it; the commanded power recovers toward the durable bound.
    clock.advance(dispatch._config.min_write_interval_seconds + 1)
    provider.limit = ChargePowerLimit(2500, clock.now(), "test")
    status = await dispatch.tick("main")
    assert status.commanded_power_w == 2500

    # 3) The live limit disappears entirely: the durable static bound governs again, full recovery.
    clock.advance(dispatch._config.min_write_interval_seconds + 1)
    provider.limit = None
    status = await dispatch.tick("main")
    assert status.commanded_power_w == 3000
    assert status.max_power_w == 3000


def test_seed_default_fallback_gives_every_device_conservative_limits_only_when_requested() -> None:
    """Basic mode needs no manual power limits: live dispatch seeds a default for a device without a
    record, an existing record wins, and the planning-only path still reports no limits."""
    from app.api.app_factory import _seed_limits
    from app.core.limits import DEFAULT_DEVICE_POWER_LIMIT_W

    settings = _seed_settings(dispatch_max_charge_power_w=None, dispatch_max_discharge_power_w=None)
    assert _seed_limits(settings, {}) == {}
    seeded = _seed_limits(settings, {"slave1": DeviceLimits(4000, 6000)}, default_fallback=True)
    assert seeded["main"] == DeviceLimits(DEFAULT_DEVICE_POWER_LIMIT_W, DEFAULT_DEVICE_POWER_LIMIT_W)
    assert seeded["slave1"] == DeviceLimits(4000, 6000)


async def test_cancelling_submit_mid_apply_completes_the_write_sequence(tmp_path: Path) -> None:
    """P2-1: a caller cancelled during submit()'s hardware apply must not interrupt it mid-write.

    The apply is shielded like tick(): the setpoint write below blocks until the test cancels the
    awaiting task, and the shield must still drive the record to a controlling state with the full
    plan confirmed before the CancelledError propagates — never leave it stuck in APPLYING with the
    hardware half-written.
    """
    clock = ManualClock()

    class _BlockingSetpointGateway(FakeDispatchGateway):
        def __init__(self, clk: ManualClock) -> None:
            super().__init__(clk)
            self.setpoint_reached = asyncio.Event()
            self.release = asyncio.Event()

        async def apply_setpoint(self, device_id: str, setpoint: PowerSetpoint) -> WriteOutcome:
            self.setpoint_reached.set()
            await self.release.wait()
            return await super().apply_setpoint(device_id, setpoint)

    gateway = _BlockingSetpointGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    task = asyncio.create_task(
        dispatch.submit(
            "main",
            DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
        )
    )
    await asyncio.wait_for(gateway.setpoint_reached.wait(), 5)
    # Cancel the awaiting caller while the final hardware write is in flight.
    task.cancel()
    await asyncio.sleep(0)  # let the cancellation take effect against the shield
    gateway.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The shielded apply ran to completion despite the cancellation: the record is in a controlling
    # state, restore is no longer required, and the whole plan confirmed (no half-written APPLYING).
    record = await dispatch._get("main")
    assert record.state is DispatchState.CHARGING
    assert record.restore_required is False
    assert [step["status"] for step in record.plan] == ["confirmed"] * len(record.plan)


async def test_cancelling_cancel_mid_restore_completes_the_restore(tmp_path: Path) -> None:
    """P2-1: cancel() drives a restore that writes hardware; a cancelled caller must not interrupt
    it mid-sequence and leave the record in RESTORING. The shield awaits the restore to a clean
    IDLE before re-raising CancelledError."""
    clock = ManualClock()

    class _BlockingRestoreGateway(FakeDispatchGateway):
        def __init__(self, clk: ManualClock) -> None:
            super().__init__(clk)
            self.restore_reached = asyncio.Event()
            self.release = asyncio.Event()
            self._blocked = False

        async def restore(self, device_id: str, snapshot: DeviceControlSnapshot, step: int) -> WriteOutcome:
            if not self._blocked:
                self._blocked = True
                self.restore_reached.set()
                await self.release.wait()
            return await super().restore(device_id, snapshot, step)

    gateway = _BlockingRestoreGateway(clock)
    dispatch = controller(tmp_path, clock, gateway)
    await dispatch.submit(
        "main",
        DispatchCommand(DispatchMode.CHARGE_FROM_GRID, 80, 2000, clock.now() + timedelta(hours=1)),
    )
    task = asyncio.create_task(dispatch.cancel("main"))
    await asyncio.wait_for(gateway.restore_reached.wait(), 5)
    task.cancel()
    await asyncio.sleep(0)
    gateway.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    record = await dispatch._get("main")
    assert record.state is DispatchState.IDLE
    assert record.restore_required is False
    assert record.intent is None
