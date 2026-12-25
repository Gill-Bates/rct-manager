#!/usr/bin/env python3
#
# tests/test_battery_commissioning.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Commissioning date derived from the inverter energy loggers, persisted per inverter serial."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from gillbates_rct_history import LoggerRejectedError, LoggerTimeoutError
from gillbates_rct_protocol.timeseries import TimeSeriesPoint

from app.admin import store_threads
from app.admin.battery_commissioning import (
    BACKOFF_BASE,
    EMPTY_RETRY,
    BatteryCommissioningService,
)
from app.admin.store import AdminStore
from app.admin.store_threads import drain_store_threads
from app.core.errors import DeviceApiError, DeviceTimeout, ProtocolError
from app.gateway.rct_history import (
    MAX_COMMISSIONING_PAGES,
    MONTH_ENERGY_LOG_METRIC,
    YEAR_ENERGY_LOG_METRIC,
    RctCommissioningHistory,
)

NOW = datetime(2026, 10, 16, 12, tzinfo=UTC)


def _p(year: int, month: int, value: float) -> TimeSeriesPoint:
    return TimeSeriesPoint(datetime(year, month, 1, tzinfo=UTC), value)


class _Gateway:
    """Serves each logger as pages: a query returns the entries strictly before `before`, newest first."""

    def __init__(
        self,
        logs: dict[str, list[TimeSeriesPoint]],
        page: int = 2,
        fail: set[str] | None = None,
    ) -> None:
        self.logs, self.page, self.fail, self.queries = logs, page, fail or set(), []

    def objects(self):
        return [
            SimpleNamespace(name=YEAR_ENERGY_LOG_METRIC, object_id=0x11),
            SimpleNamespace(name=MONTH_ENERGY_LOG_METRIC, object_id=0x22),
        ]

    async def query_history_series(self, device_id, name, before):
        self.queries.append((name, before))
        if name in self.fail:
            raise DeviceApiError("device_unreachable")
        older = sorted(
            (p for p in self.logs.get(name, []) if p.timestamp < before),
            key=lambda p: p.timestamp,
        )
        return tuple(older[-self.page :])


async def _no_pause(_seconds: float) -> None:
    return None


def _earliest(gateway: _Gateway) -> datetime | None:
    return asyncio.run(
        RctCommissioningHistory(gateway, _no_pause).earliest_energy("main", now=NOW)
    )


def test_earliest_non_zero_entry_is_found_by_paging_backward_over_both_loggers() -> (
    None
):
    gateway = _Gateway(
        {
            YEAR_ENERGY_LOG_METRIC: [
                _p(2020, 1, 0.0),
                _p(2021, 1, 5000.0),
                _p(2022, 1, 9000.0),
                _p(2023, 1, 9500.0),
            ],
            MONTH_ENERGY_LOG_METRIC: [
                _p(2025, 11, 0.0),
                _p(2025, 12, 300.0),
                _p(2026, 1, 400.0),
            ],
        }
    )
    # Zero entries are paged through but never chosen; the year log reaches back furthest.
    assert _earliest(gateway) == datetime(2021, 1, 1, tzinfo=UTC)
    year_queries = [
        before for name, before in gateway.queries if name == YEAR_ENERGY_LOG_METRIC
    ]
    assert (
        year_queries[0] == NOW and len(year_queries) == 3
    )  # two pages plus the empty terminator
    assert year_queries == sorted(year_queries, reverse=True)


def test_month_log_wins_when_it_reaches_further_back_and_implausible_dates_are_ignored() -> (
    None
):
    gateway = _Gateway(
        {
            YEAR_ENERGY_LOG_METRIC: [
                TimeSeriesPoint(datetime(1970, 1, 1, tzinfo=UTC), 99.0),
                _p(2024, 1, 7000.0),
            ],
            MONTH_ENERGY_LOG_METRIC: [_p(2023, 6, 100.0), _p(2023, 7, 200.0)],
        }
    )
    assert _earliest(gateway) == datetime(2023, 6, 1, tzinfo=UTC)


def test_empty_or_all_zero_logs_give_none() -> None:
    assert _earliest(_Gateway({})) is None
    assert _earliest(_Gateway({YEAR_ENERGY_LOG_METRIC: [_p(2021, 1, 0.0)]})) is None
    assert _earliest(_Gateway({YEAR_ENERGY_LOG_METRIC: [_p(2021, 1, -5.0), _p(2022, 1, float("nan"))]})) is None


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (DeviceApiError("device_unreachable"), "device_unreachable"),
        (DeviceTimeout(), "device_timeout"),
        (ProtocolError(), "protocol_error"),
        (LoggerTimeoutError("timeout"), "device_timeout"),
        (LoggerRejectedError("rejected"), "protocol_error"),
    ],
)
def test_a_failing_logger_raises_instead_of_returning_a_partial_date(failure, code) -> None:
    class FailingGateway(_Gateway):
        async def query_history_series(self, device_id, name, before):
            if name == MONTH_ENERGY_LOG_METRIC:
                raise failure
            return await super().query_history_series(device_id, name, before)

    gateway = FailingGateway({YEAR_ENERGY_LOG_METRIC: [_p(2022, 1, 5.0)]})
    with pytest.raises(DeviceApiError) as caught:
        _earliest(gateway)
    assert caught.value.code == code
    if isinstance(failure, DeviceApiError):
        assert caught.value is failure


class _Clock:
    def __init__(self) -> None:
        self.at = NOW

    def now(self) -> datetime:
        return self.at


class _Provider:
    def __init__(self, results: list) -> None:
        self.results, self.calls = results, 0

    async def earliest_energy(self, device_id, *, now):
        self.calls += 1
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _service(tmp_path: Path, provider, serial: str | None = "SN-A", ready: bool = True):
    store = AdminStore(tmp_path / "admin.db", "x" * 32)
    store.initialize()
    clock = _Clock()
    service = BatteryCommissioningService(
        provider, store, clock, lambda: ["main"], lambda _d: serial, lambda _d: ready
    )
    return service, store, clock


def test_service_persists_the_derived_date_once_per_serial(tmp_path: Path) -> None:
    provider = _Provider([datetime(2021, 5, 1, tzinfo=UTC)])
    service, store, _ = _service(tmp_path, provider)
    asyncio.run(service.run_due_once())
    asyncio.run(service.run_due_once())
    assert provider.calls == 1
    stored = store.get_inverter_commissioning("SN-A")
    assert (stored["source"], stored["commissioned_at"]) == (
        "logger_derived",
        "2021-05-01T00:00:00+00:00",
    )
    store.close()


def test_repeated_logger_page_does_not_persist_a_partial_commissioning_date(tmp_path: Path, caplog) -> None:
    class RepeatingGateway(_Gateway):
        repeating = True

        async def query_history_series(self, device_id, name, before):
            if not self.repeating:
                return await super().query_history_series(device_id, name, before)
            self.queries.append((name, before))
            return tuple(self.logs.get(name, []))

    gateway = RepeatingGateway({YEAR_ENERGY_LOG_METRIC: [_p(2022, 1, 5.0)]})
    with pytest.raises(DeviceApiError, match="protocol_error"):
        _earliest(gateway)
    service, store, clock = _service(tmp_path, RctCommissioningHistory(gateway, _no_pause))
    try:
        with caplog.at_level("INFO"):
            asyncio.run(service.run_due_once())
        assert store.get_inverter_commissioning("SN-A") is None
        assert "protocol_error" in caplog.text
        gateway.logs.clear()
        gateway.logs[MONTH_ENERGY_LOG_METRIC] = [_p(2021, 1, 5.0)]
        gateway.repeating = False
        clock.at += BACKOFF_BASE
        asyncio.run(service.run_due_once())
        assert store.get_inverter_commissioning("SN-A")["commissioned_at"] == "2021-01-01T00:00:00+00:00"
    finally:
        store.close()


def test_page_budget_without_exhaustion_does_not_persist_a_partial_commissioning_date(tmp_path: Path) -> None:
    gateway = _Gateway(
        {YEAR_ENERGY_LOG_METRIC: [TimeSeriesPoint(NOW - timedelta(days=n + 1), 5.0) for n in range(25)]},
        page=1,
    )
    with pytest.raises(DeviceApiError, match="protocol_error") as caught:
        _earliest(gateway)
    assert caught.value.context["reason"] == "commissioning_history_incomplete"
    assert len(gateway.queries) == MAX_COMMISSIONING_PAGES
    service, store, _ = _service(tmp_path, RctCommissioningHistory(gateway, _no_pause))
    try:
        asyncio.run(service.run_due_once())
        assert store.get_inverter_commissioning("SN-A") is None
    finally:
        store.close()


def test_exhaustion_on_last_budgeted_page_returns_the_earliest_valid_date() -> None:
    points = [TimeSeriesPoint(NOW - timedelta(days=n + 1), 5.0) for n in range(MAX_COMMISSIONING_PAGES - 1)]
    gateway = _Gateway({YEAR_ENERGY_LOG_METRIC: points}, page=1)
    assert _earliest(gateway) == points[-1].timestamp
    assert len([name for name, _ in gateway.queries if name == YEAR_ENERGY_LOG_METRIC]) == MAX_COMMISSIONING_PAGES


def test_service_retries_failures_with_backoff_and_empty_logs_much_later(
    tmp_path: Path,
) -> None:
    provider = _Provider(
        [
            DeviceApiError("device_unreachable"),
            DeviceApiError("device_unreachable"),
            None,
            datetime(2022, 3, 1, tzinfo=UTC),
        ]
    )
    service, store, clock = _service(tmp_path, provider)
    asyncio.run(service.run_due_once())
    asyncio.run(service.run_due_once())  # still inside the backoff window
    assert provider.calls == 1 and store.get_inverter_commissioning("SN-A") is None
    clock.at += BACKOFF_BASE
    asyncio.run(service.run_due_once())  # second failure doubles the wait
    clock.at += BACKOFF_BASE
    asyncio.run(service.run_due_once())
    assert provider.calls == 2
    clock.at += BACKOFF_BASE
    asyncio.run(
        service.run_due_once()
    )  # logs empty: stays unknown, next try only after EMPTY_RETRY
    assert provider.calls == 3 and store.get_inverter_commissioning("SN-A") is None
    clock.at += EMPTY_RETRY - timedelta(minutes=1)
    asyncio.run(service.run_due_once())
    assert provider.calls == 3
    clock.at += timedelta(minutes=2)
    asyncio.run(service.run_due_once())
    assert store.get_inverter_commissioning("SN-A")["commissioned_at"].startswith(
        "2022-03-01"
    )
    store.close()


def test_manual_date_wins_and_needs_no_derivation(tmp_path: Path) -> None:
    provider = _Provider([datetime(2021, 5, 1, tzinfo=UTC)])
    service, store, _ = _service(tmp_path, provider)
    store.set_inverter_commissioning("SN-A", datetime(2021, 8, 1, tzinfo=UTC), "manual")
    asyncio.run(service.run_due_once())
    assert provider.calls == 0
    assert store.get_inverter_commissioning("SN-A")["source"] == "manual"
    store.close()


def test_service_skips_unknown_serial_and_unready_device(tmp_path: Path) -> None:
    provider = _Provider([datetime(2021, 5, 1, tzinfo=UTC)])
    for index, (serial, ready) in enumerate([(None, True), ("SN-A", False)]):
        (tmp_path / str(index)).mkdir()
        service, store, _ = _service(
            tmp_path / str(index), provider, serial=serial, ready=ready
        )
        asyncio.run(service.run_due_once())
        store.close()
    assert provider.calls == 0


@pytest.mark.parametrize("enabled", [False, True])
async def test_derivation_service_starts_only_when_enabled(
    enabled: bool, tmp_path: Path
) -> None:
    from unittest.mock import patch

    from tests.api_helpers import make_settings, running_app

    # A real admin store with a changed password, so the device jobs are not held back.
    db_path = tmp_path / "rct.db"
    admin = AdminStore(db_path, "s" * 48)
    assert admin.change_password(admin.initialize(), "replacement-test-password")
    admin.close()
    settings = make_settings(
        hmac_secret="s" * 48,
        admin_db_path=db_path,
        battery_commissioning_derivation_enabled=enabled,
    )
    created: list[bool] = []

    class _Recorder:
        def __init__(self, *args, **kwargs) -> None:
            created.append(True)

        async def run(self) -> None:
            await asyncio.Event().wait()

    with patch(
        "app.admin.battery_commissioning.BatteryCommissioningService", _Recorder
    ):
        async with running_app(settings):
            pass
    assert bool(created) is enabled


# --- P2-2: commissioning store writes are cancellation-safe store threads ----------------------


class _BlockingStore:
    """A store whose commissioning read blocks until released, so cancellation can hit mid-write."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished: list[str] = []

    def attach_inverter_serial(self, device_id: str, serial: str) -> None:
        return None

    def get_inverter_commissioning(self, serial: str):
        self.started.set()
        self.release.wait(5)
        self.finished.append(serial)
        return {
            "source": "logger_derived"
        }  # already known: no derivation needed afterwards


async def test_commissioning_store_write_is_tracked_and_awaited_on_cancellation() -> (
    None
):
    """A BatteryCommissioningService store access must run through the neutral, shutdown-safe
    store-thread mechanism (not a bare asyncio.to_thread): a cancelled cycle leaves the worker
    thread tracked in the shared registry so drain_store_threads waits for it before the DB closes.
    """
    store = _BlockingStore()
    clock = SimpleNamespace(now=lambda: NOW)
    service = BatteryCommissioningService(
        SimpleNamespace(),
        store,
        clock,
        lambda: ["main"],
        lambda _d: "SN-A",
        lambda _d: True,
    )

    task = asyncio.create_task(service.run_due_once())
    while not store.started.is_set():
        await asyncio.sleep(0.01)
    # The blocking store read is in flight: it must be registered in the shared store-thread set.
    assert any(not f.done() for f in store_threads._inflight)

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert (
        not store.finished
    )  # cancelling the cycle left the worker thread still running

    drain = asyncio.create_task(drain_store_threads(timeout=5))
    await asyncio.sleep(0.05)
    assert not drain.done()  # shutdown waits instead of closing the DB under the thread
    store.release.set()
    await drain
    assert store.finished == ["SN-A"]
