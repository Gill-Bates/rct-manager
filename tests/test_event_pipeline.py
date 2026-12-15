#!/usr/bin/env python3
#
# tests/test_event_pipeline.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Event export pipeline: sink, bounded queue, spool and batch exporter (Requirements 11 and 12)."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.config import Settings
from app.export.events import (
    EXPORT_BATCH_EVENTS,
    EventExporter,
    EventQueue,
    EventSink,
    EventSpool,
    EventStats,
    TelemetryEvent,
    epoch_ns,
)
from app.export.lineprotocol import event_line
from app.export.pusher import MAX_BACKOFF_SECONDS, PushError
from app.gateway.cache import MemoryCache
from app.gateway.sample_sink import CompositeSampleSink
from app.observability.exporter import DeviceView, MetricsExporter
from app.observability.stats import Histogram, ServiceCounters
from tests.conftest import ManualClock

BASE = Settings(
    _env_file=None,
    devices="wr1=10.0.0.5:8899",
    db_type="influxdb_v2",
    influxdb_hostname="http://127.0.0.1:1",
    influxdb_token="tok",
    influxdb_organization="o",
    influxdb_bucket="b",
    event_export_enabled=True,
)
MOMENT = datetime(2026, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
PROP = settings(max_examples=100, deadline=None)


def _event(i: int = 0, device: str = "main") -> TelemetryEvent:
    return TelemetryEvent(device, "grid_power", float(i), MOMENT + timedelta(seconds=i))


def _series(metric: str) -> str | None:
    return {"grid_power": "rct_grid_power"}.get(metric)


class _Sender:
    """Records bodies; ``outcomes`` is consumed per call (None = success, else the error to raise)."""

    def __init__(self, outcomes=()) -> None:
        self.bodies: list[str] = []
        self.outcomes = list(outcomes)

    def __call__(self, target, body: str) -> None:
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome
        self.bodies.append(body)


def _exporter(clock, sender, *, queue=None, spool=None) -> EventExporter:
    queue = queue if queue is not None else EventQueue()
    return EventExporter(lambda: BASE, queue, _series, clock, spool=spool, sender=sender)


# Feature: inbound-push-gateway, Property 16
@PROP
@given(count=st.integers(0, 60), capacity=st.integers(1, 40))
def test_queue_keeps_the_latest_events_in_order(count: int, capacity: int) -> None:
    queue = EventQueue(capacity)
    for i in range(count):
        queue.put(_event(i))
    assert [e.value for e in queue.snapshot()] == [float(i) for i in range(max(0, count - capacity), count)]
    assert queue.stats.dropped["overflow"] == max(0, count - capacity)


def test_sink_appends_only_exposed_numeric_values_without_awaiting() -> None:
    queue = EventQueue()
    sink = EventSink(queue, _series)
    sink.sample("main", "grid_power", 12, MOMENT)
    sink.sample("main", "grid_power", True, MOMENT)
    sink.sample("main", "grid_power", "text", MOMENT)
    sink.sample("main", "grid_power", float("nan"), MOMENT)
    sink.sample("main", "unexposed", 1.0, MOMENT)
    assert [e.value for e in queue.snapshot()] == [12.0, 1.0]


# Feature: inbound-push-gateway, Property 17 (event sink behind the composite)
def test_a_failing_sink_does_not_stop_the_event_sink() -> None:
    class Broken:
        def sample(self, *args) -> None:
            raise RuntimeError("boom")

    queue = EventQueue()
    CompositeSampleSink([Broken(), EventSink(queue, _series)]).sample("main", "grid_power", 1.0, MOMENT)
    assert len(queue) == 1


# Feature: inbound-push-gateway, Property 19
@PROP
@given(
    value=st.floats(allow_nan=False, allow_infinity=False, width=32),
    offset=st.integers(0, 10**9),
    device=st.sampled_from(["main", "slave 1", "a,b"]),
)
def test_event_line_round_trips(value: float, offset: int, device: str) -> None:
    moment = MOMENT + timedelta(seconds=offset)
    line = event_line("rct", device, "rct_grid_power", value, epoch_ns(moment))
    head, field, stamp = line.rsplit(" ", 2)[0], line.rsplit(" ", 2)[1], line.rsplit(" ", 1)[1]
    assert head == "rct," + "device=" + device.replace(",", "\\,").replace(" ", "\\ ")
    assert field.split("=", 1)[0] == "rct_grid_power"
    assert float(field.split("=", 1)[1]) == value
    assert int(stamp) == epoch_ns(moment)


# Feature: inbound-push-gateway, Property 18
@PROP
@given(count=st.integers(1, 1700))
async def test_batches_hold_at_most_500_lines_and_each_event_once(count: int) -> None:
    clock = ManualClock()
    sender = _Sender()
    queue = EventQueue()
    for i in range(count):
        queue.put(_event(i))
    exporter = _exporter(clock, sender, queue=queue)
    clock.advance(10)
    for _ in range(count // EXPORT_BATCH_EVENTS + 3):
        clock.advance(10)
        await exporter.cycle()
    lines = [line for body in sender.bodies for line in body.splitlines()]
    assert all(len(body.splitlines()) <= 500 for body in sender.bodies)
    assert len(lines) == count and len(set(lines)) == count


async def test_a_small_backlog_waits_for_the_five_second_limit(clock) -> None:
    sender = _Sender()
    queue = EventQueue()
    queue.put(_event())
    exporter = _exporter(clock, sender, queue=queue)
    await exporter.cycle()
    assert not sender.bodies
    clock.advance(5.1)
    await exporter.cycle()
    assert len(sender.bodies) == 1
    assert queue.stats.exported == 1 and queue.stats.pushes_ok == 1


async def test_retryable_failure_keeps_the_batch_and_retries_it(clock) -> None:
    sender = _Sender([PushError("down")])
    queue = EventQueue()
    for i in range(500):
        queue.put(_event(i))
    exporter = _exporter(clock, sender, queue=queue)
    assert await exporter.cycle() > 0.25
    assert queue.stats.pending_in_memory == 500 and queue.stats.exported == 0
    await exporter.cycle()
    assert len(sender.bodies) == 1 and len(sender.bodies[0].splitlines()) == 500
    assert queue.stats.pending_in_memory == 0 and queue.stats.exported == 500


async def test_authentication_failure_keeps_the_batch_and_waits_the_maximum(clock) -> None:
    sender = _Sender([PushError("auth", retryable=False, auth=True)])
    queue = EventQueue()
    for i in range(500):
        queue.put(_event(i))
    exporter = _exporter(clock, sender, queue=queue)
    assert await exporter.cycle() == MAX_BACKOFF_SECONDS
    assert queue.stats.pending_in_memory == 500 and queue.stats.dropped["rejected"] == 0


async def test_other_client_errors_discard_the_batch_and_count_rejected(clock) -> None:
    sender = _Sender([PushError("HTTP 400", retryable=False)])
    queue = EventQueue()
    for i in range(500):
        queue.put(_event(i))
    exporter = _exporter(clock, sender, queue=queue)
    await exporter.cycle()
    assert queue.stats.dropped["rejected"] == 500 and queue.stats.pending_in_memory == 0


async def test_a_blocked_database_never_blocks_the_sink(clock) -> None:
    queue = EventQueue(capacity=10)
    sink = EventSink(queue, _series)
    exporter = _exporter(clock, _Sender([PushError("down")] * 5), queue=queue)
    for i in range(10):
        sink.sample("main", "grid_power", float(i), MOMENT)
    await exporter.cycle()
    for i in range(10, 30):
        sink.sample("main", "grid_power", float(i), MOMENT)
    assert len(queue) == 10 and queue.stats.dropped["overflow"] == 20


# Feature: inbound-push-gateway, Property 20
@PROP
@given(outcomes=st.lists(st.booleans(), min_size=1, max_size=6), total=st.integers(1, 1300))
async def test_spool_deletes_only_confirmed_batches(outcomes: list[bool], total: int, tmp_path_factory) -> None:
    clock = ManualClock()
    spool = EventSpool(tmp_path_factory.mktemp("spool") / "events.db")
    spool.append([_event(i) for i in range(total)])
    sender = _Sender([None if ok else PushError("down") for ok in outcomes])
    exporter = _exporter(clock, sender, spool=spool)
    await exporter.cycle()  # starts the 5 s wait of a small backlog
    clock.advance(10)
    for _ in outcomes:
        await exporter.cycle()
    confirmed = sum(len(body.splitlines()) for body in sender.bodies)
    remaining = [e for _, e in spool.read(total + 1)]
    assert len(remaining) == total - confirmed
    assert [e.value for e in remaining] == [float(i) for i in range(confirmed, total)]


async def test_unconfirmed_spooled_events_are_resent_after_a_restart(clock, tmp_path: Path) -> None:
    path = tmp_path / "events.db"
    first = EventSpool(path)
    first.append([_event(i) for i in range(3)])
    sender = _Sender()
    restarted = _exporter(clock, sender, spool=EventSpool(path))
    await restarted.cycle()
    clock.advance(10)
    await restarted.cycle()
    assert len(sender.bodies[0].splitlines()) == 3
    assert EventSpool(path).count == 0


def test_spool_over_its_limit_drops_the_oldest(tmp_path: Path) -> None:
    spool = EventSpool(tmp_path / "events.db", limit=5)
    assert spool.append([_event(i) for i in range(4)]) == 0
    assert spool.append([_event(i) for i in range(4, 8)]) == 3
    assert [e.value for _, e in spool.read(10)] == [3.0, 4.0, 5.0, 6.0, 7.0]


async def test_orderly_stop_flushes_the_queue_into_the_spool(clock, tmp_path: Path) -> None:
    spool = EventSpool(tmp_path / "events.db")
    queue = EventQueue()
    for i in range(1200):
        queue.put(_event(i))
    exporter = _exporter(clock, _Sender(), queue=queue, spool=spool)
    await exporter.stop(5.0)
    assert spool.count == 1200 and len(queue) == 0 and queue.stats.spooled == 1200


async def test_stop_without_a_spool_counts_the_lost_events(clock) -> None:
    queue = EventQueue()
    for i in range(7):
        queue.put(_event(i))
    await _exporter(clock, _Sender(), queue=queue).stop(1.0)
    assert queue.stats.dropped["shutdown"] == 7


def _snapshot(events: EventStats | None) -> str:
    cache = MemoryCache(10.0, 20.0)
    cache.put(("main", "grid_power"), 5.0, measured_at=MOMENT, received_monotonic=0.0, origin="transaction")
    service = ServiceCounters(events=events)
    device = DeviceView("main", Histogram(), lambda: 0, lambda: None, lambda: 0, lambda: 0, lambda: 0)
    return MetricsExporter(
        cache, lambda: 0.0, service, [device], [], {"grid_power": "rct_grid_power"}, ["grid_power"]
    ).render()


def test_snapshot_omits_device_values_only_while_event_export_is_on() -> None:
    assert "rct_grid_power{" in _snapshot(None)
    assert "rct_event_queue_length" not in _snapshot(None)
    text = _snapshot(EventStats.new())
    assert "rct_grid_power{" not in text
    assert "rct_api_requests_total" in text and "rct_device_errors_total" in text
    assert 'rct_event_dropped_total{reason="overflow"} 0' in text
    assert 'rct_event_spool_events{state="pending_in_memory"} 0' in text


def test_event_series_follows_the_exposed_selection() -> None:
    exporter = MetricsExporter(
        MemoryCache(1.0, 1.0), lambda: 0.0, ServiceCounters(), [], [], {"a": "rct_a", "b": "rct_b"}, ["a"]
    )
    assert exporter.event_series("a") == "rct_a" and exporter.event_series("b") is None
    exporter.set_exposed(["b"])
    assert exporter.event_series("a") is None and exporter.event_series("b") == "rct_b"


@pytest.mark.parametrize("auth", [True, False])
def test_push_error_carries_the_authentication_flag(auth: bool) -> None:
    assert PushError("x", retryable=False, auth=auth).auth is auth
def _build_parts(tmp_path, **overrides):
    from app.api.app_factory import _build
    from tests.api_helpers import make_settings
    settings = make_settings(history_ledger_db_path=tmp_path / "rct-history.db", **overrides)
    return _build(settings, ManualClock(), None)[2]
def test_the_gateway_builds_the_durable_event_pipeline_without_the_opt_in_flags(tmp_path):
    from tests.api_helpers import HOST, TSDB_SETTINGS
    parts = _build_parts(
        tmp_path, transport_mode="inbound", inbound_allowed_peers=[f"{HOST}/32"], **TSDB_SETTINGS
    )
    assert parts.event_queue is not None and parts.event_sink is not None
    assert parts.event_spool is not None
    outbound = _build_parts(tmp_path, **TSDB_SETTINGS)
    assert outbound.event_queue is None and outbound.event_sink is None and outbound.event_spool is None
    bare = _build_parts(tmp_path, transport_mode="inbound", inbound_allowed_peers=[f"{HOST}/32"])
    assert bare.event_queue is None and bare.event_sink is None and bare.event_spool is None


def _gateway_sink(queue: EventQueue) -> CompositeSampleSink:
    return CompositeSampleSink([EventSink(queue, _series)])


async def test_gateway_samples_survive_a_tsdb_outage_and_arrive_in_order(clock, tmp_path: Path) -> None:
    queue = EventQueue()
    spool = EventSpool(tmp_path / "events.db")
    sender = _Sender([PushError("down")] * 3)
    exporter = _exporter(clock, sender, queue=queue, spool=spool)
    recovered: list[bool] = []
    exporter.recovered_callbacks.append(lambda: recovered.append(True))
    gateway_sink = _gateway_sink(queue)
    for i in range(30):
        gateway_sink.sample("main", "grid_power", float(i), MOMENT + timedelta(seconds=i))
    await exporter.flush_to_spool()
    assert spool.count == 30 and len(queue) == 0
    await exporter.cycle()  # starts the 5 s wait of a small backlog
    clock.advance(10)
    for _ in range(3):
        await exporter.cycle()
        clock.advance(200)
    assert sender.bodies == [] and spool.count == 30 and not recovered
    await exporter.cycle()
    lines = [line for body in sender.bodies for line in body.splitlines()]
    assert len(lines) == 30 and spool.count == 0 and recovered == [True]
    assert [line.split(" ")[-1] for line in lines] == sorted(line.split(" ")[-1] for line in lines)
    assert len({line.split(" ")[-1] for line in lines}) == 30
    assert queue.stats.exported == 30


async def test_gateway_events_spooled_in_an_outage_are_resent_after_a_restart(clock, tmp_path: Path) -> None:
    path = tmp_path / "events.db"
    queue = EventQueue()
    first = _exporter(clock, _Sender([PushError("down")] * 2), queue=queue, spool=EventSpool(path))
    gateway_sink = _gateway_sink(queue)
    for i in range(5):
        gateway_sink.sample("main", "grid_power", float(i), MOMENT + timedelta(seconds=i))
    await first.stop(5.0)
    sender = _Sender()
    restarted = _exporter(clock, sender, spool=EventSpool(path))
    await restarted.cycle()
    clock.advance(10)
    await restarted.cycle()
    assert len(sender.bodies[0].splitlines()) == 5
    assert EventSpool(path).count == 0


async def test_the_spool_writer_runs_without_the_export_loop(clock, tmp_path: Path) -> None:
    queue = EventQueue()
    spool = EventSpool(tmp_path / "events.db")
    exporter = _exporter(clock, _Sender(), queue=queue, spool=spool)
    exporter.start_spool()
    exporter.start_spool()  # idempotent
    for i in range(3):
        queue.put(_event(i))
    for _ in range(200):
        clock.advance(0.5)
        await asyncio.sleep(0.01)
        if spool.count == 3:
            break
    assert spool.count == 3 and len(queue) == 0
    assert len(exporter._tasks) == 1  # export loop stays held back
    exporter.start()
    assert len(exporter._tasks) == 2
    await exporter.stop(1.0)
async def test_spool_fill_warns_once_at_80_percent_and_rearms_below_70(clock, tmp_path: Path, caplog) -> None:
    spool = EventSpool(tmp_path / "events.db", limit=10)
    queue = EventQueue()
    exporter = _exporter(clock, _Sender(), queue=queue, spool=spool)
    caplog.set_level("WARNING", logger="app.export.events")

    async def push(count: int) -> None:
        for i in range(count):
            queue.put(_event(i))
        await exporter.flush_to_spool()

    await push(7)
    assert not caplog.records
    await push(1)
    await push(1)
    assert [r.getMessage() for r in caplog.records] == ["Event spool is 80 % full (8 of 10 events)"]
    spool.delete([row_id for row_id, _ in spool.read(5)])
    exporter._stats.spooled = spool.count
    await push(1)
    await push(5)
    assert len(caplog.records) == 2


async def test_spool_overflow_counts_drops_and_warns_once_per_episode(clock, tmp_path: Path, caplog) -> None:
    spool = EventSpool(tmp_path / "events.db", limit=5)
    queue = EventQueue()
    exporter = _exporter(clock, _Sender(), queue=queue, spool=spool)
    caplog.set_level("WARNING", logger="app.export.events")
    for batch in range(3):
        for i in range(4):
            queue.put(_event(batch * 4 + i))
        await exporter.flush_to_spool()
    stats = queue.stats
    assert stats.dropped["spool_overflow"] == 7 and stats.spooled == 5
    assert stats.spool_limit == 5 and stats.spool_fill_percent == 100.0
    assert [r.getMessage() for r in caplog.records].count("Event spool is full (5 events): the oldest events are dropped") == 1
    assert [e.value for _, e in spool.read(10)] == [7.0, 8.0, 9.0, 10.0, 11.0]


async def test_export_failure_state_is_visible_and_clears_on_recovery(clock, tmp_path: Path) -> None:
    spool = EventSpool(tmp_path / "events.db")
    queue = EventQueue()
    sender = _Sender([PushError("down")])
    exporter = _exporter(clock, sender, queue=queue, spool=spool)
    queue.put(_event(1))
    await exporter.flush_to_spool()
    await exporter.cycle()
    clock.advance(10)
    await exporter.cycle()
    assert queue.stats.export_failing is True and queue.stats.export_failures == 1
    clock.advance(200)
    await exporter.cycle()
    assert queue.stats.export_failing is False and queue.stats.export_failures == 0


async def test_spool_write_failure_sets_and_clears_the_spool_failing_flag(clock, tmp_path: Path) -> None:
    class _Broken(EventSpool):
        broken = True

        def append(self, events):
            if self.broken:
                raise OSError("disk full")
            return super().append(events)

    spool = _Broken(tmp_path / "events.db")
    queue = EventQueue()
    exporter = _exporter(clock, _Sender(), queue=queue, spool=spool)
    queue.put(_event())
    with pytest.raises(OSError):
        await exporter.flush_to_spool()
    assert queue.stats.spool_failing is True and len(queue) == 1
    spool.broken = False
    await exporter.flush_to_spool()
    assert queue.stats.spool_failing is False and queue.stats.spooled == 1


def test_snapshot_exposes_the_spool_limit_and_the_failing_flag() -> None:
    stats = EventStats.new()
    stats.spool_limit, stats.export_failures = 2_000_000, 3
    text = _snapshot(stats)
    assert "rct_event_spool_limit 2000000" in text
    assert "rct_event_export_failing 1" in text
