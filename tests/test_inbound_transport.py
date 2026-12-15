#!/usr/bin/env python3
#
# tests/test_inbound_transport.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Inbound endpoint: attach lifecycle, idle timeout, no outbound connect, send policy."""

import asyncio
import contextlib
from datetime import timedelta
from ipaddress import ip_address, ip_network
from pathlib import Path

import pytest
from gillbates_rct_protocol.catalog import shipped_registry_path
from gillbates_rct_protocol.catalog.registry import RegistryCatalog
from gillbates_rct_protocol.frames import Frame, encode_frame
from gillbates_rct_protocol.types import Command
from hypothesis import given, settings
from hypothesis import strategies as st

from app.config import DeviceEntry, DeviceKey, TransportMode
from app.errors import ConfigError, DeviceUnreachable, InboundSendRefused
from app.gateway.base import DeviceState
from app.gateway.cache import MemoryCache
from app.gateway.inbound_probe import LOGGER_PROBE_METRIC, DiagnosticProbe, ProbeKind
from app.gateway.rct import DeviceBinding, RctGateway
from app.history.gates import GateId, GateState, GateStore
from app.history.ledger import LedgerDb
from app.scheduling.periodic import PAS_PERIOD_OBJECT_ID, PeriodicManager
from app.scheduling.serializer import AccessSerializer
from app.security.allowlist import Allowlist
from app.transport.capture import (
    FRAME_EXCERPT_LIMIT,
    RUN_BYTE_LIMIT,
    SESSION_FRAME_LIMIT,
    SESSION_RAW_LIMIT,
    TOTAL_LIMIT,
    CaptureRecorder,
)
from app.transport.endpoint import EndpointConfig, EndpointState, TransportEndpoint
from app.transport.inbound import (
    AcceptResult,
    InboundListener,
    SessionRegistry,
    shorten_peer,
)
from app.transport.send_policy import ProfileComponent, SendPolicy
from tests.conftest import AutoClock, ManualClock
from tests.fakes import FakeNetwork
from tests.test_send_gate_properties import KEY, _request

SERIAL = 0x7924ABD9
PROP = settings(max_examples=100, deadline=None)


def _config(
    *,
    idle_timeout_seconds: float = 900.0,
    read_timeouts_before_reconnect: int = 2,
    response_timeout_seconds: float = 0.5,
) -> EndpointConfig:
    return EndpointConfig(
        response_timeout_seconds=response_timeout_seconds,
        read_timeouts_before_reconnect=read_timeouts_before_reconnect,
        idle_timeout_seconds=idle_timeout_seconds,
        min_interval=timedelta(0),
        mode=TransportMode.INBOUND,
    )


def _history_policy() -> SendPolicy:
    return SendPolicy(
        TransportMode.INBOUND,
        frozenset({ProfileComponent.HISTORY_QUERIES_ENABLED}),
    )


async def _session(net: FakeNetwork, endpoint: TransportEndpoint) -> None:
    reader, writer = await net.connect("peer", 0)
    await endpoint.attach(reader, writer, "10.0.0.5")


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def test_inbound_endpoint_takes_no_connector() -> None:
    clock = ManualClock()
    net = FakeNetwork(clock)
    with pytest.raises(ValueError, match="connector"):
        TransportEndpoint("e", KEY, _config(), clock, connector=net.connect)


def test_without_session_requests_fail_and_nothing_is_dialled() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        endpoint = TransportEndpoint("e", KEY, _config(), clock)
        await endpoint.start()
        result = await endpoint.execute(_request(SERIAL))
        assert result.error is not None
        assert result.error.code == "no_inbound_session"
        assert endpoint.state is EndpointState.DISCONNECTED
        await endpoint.close()

    asyncio.run(scenario())


def test_attach_counts_epochs_and_replaces_the_old_session() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock, behavior=lambda frame: "ignore")
        endpoint = TransportEndpoint(
            "e", KEY, _config(), clock, send_policy=_history_policy()
        )
        await _session(net, endpoint)
        assert endpoint.connection_epoch == 1
        pending = asyncio.create_task(endpoint.execute(_request(SERIAL)))
        await _settle()
        await _session(net, endpoint)
        result = await pending
        assert endpoint.connection_epoch == 2
        assert result.error is not None
        assert result.error.code == "session_replaced"
        assert net.writers[0].closed
        assert not net.writers[1].closed
        assert net.open_now == 1
        await endpoint.close()

    asyncio.run(scenario())


def test_attach_is_refused_in_outbound_mode_and_after_close() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock)
        outbound = TransportEndpoint(
            "o",
            KEY,
            EndpointConfig(min_interval=timedelta(0)),
            clock,
            connector=net.connect,
        )
        reader, writer = await net.connect("peer", 0)
        with pytest.raises(RuntimeError):
            await outbound.attach(reader, writer, "10.0.0.5")
        endpoint = TransportEndpoint("e", KEY, _config(), clock)
        await endpoint.close()
        with pytest.raises(DeviceUnreachable, match="endpoint_closed"):
            await endpoint.attach(reader, writer, "10.0.0.5")
        assert writer.closed

    asyncio.run(scenario())


def test_idle_timeout_closes_the_session_and_received_bytes_reset_it() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock)
        endpoint = TransportEndpoint(
            "e", KEY, _config(idle_timeout_seconds=10.0), clock
        )
        await _session(net, endpoint)
        await _settle()
        clock.advance(6)
        await _settle()
        net.push(Frame(Command.RESPONSE, 1, b"\x00\x00\x00\x01"))
        await _settle()
        clock.advance(6)
        await _settle()
        assert endpoint.state is EndpointState.CONNECTED
        clock.advance(5)
        await _settle()
        assert endpoint.state is EndpointState.DISCONNECTED
        assert endpoint.last_close_reason == "idle_timeout"
        assert net.open_now == 0
        await _session(net, endpoint)  # the next session is accepted again
        assert endpoint.connection_epoch == 2
        await endpoint.close()

    asyncio.run(scenario())


def test_unanswered_reads_close_the_session_instead_of_reconnecting() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock, behavior=lambda frame: "ignore")
        policy = SendPolicy(
            TransportMode.INBOUND,
            frozenset({ProfileComponent.HISTORY_QUERIES_ENABLED}),
        )
        endpoint = TransportEndpoint(
            "e",
            KEY,
            _config(read_timeouts_before_reconnect=1, response_timeout_seconds=0.01),
            clock,
            send_policy=policy,
        )
        await _session(net, endpoint)
        task = asyncio.create_task(endpoint.execute(_request(SERIAL)))
        await _settle()
        clock.advance(0.02)
        result = await task
        assert result.error is not None
        assert endpoint.state is EndpointState.DISCONNECTED
        assert net.connects == 1  # only the test's own accepted session
        again = await endpoint.execute(_request(SERIAL))
        assert again.error is not None
        assert again.error.code == "no_inbound_session"
        await endpoint.close()

    asyncio.run(scenario())


def test_refused_frame_writes_no_byte_and_is_not_a_device_failure() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock)
        endpoint = TransportEndpoint("e", KEY, _config(), clock)
        await _session(net, endpoint)
        result = await endpoint.execute(_request(1, Command.READ))
        assert result.error is not None
        assert result.error.code == "inbound_send_refused"
        assert not result.committed
        assert net.writes == 0
        assert endpoint.counters.send_refused == 1
        assert endpoint.counters.failures == 0
        await endpoint.close()

    asyncio.run(scenario())


def test_serial_read_is_allowed_once_per_session() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock)
        endpoint = TransportEndpoint(
            "e", KEY, _config(), clock, send_policy=_history_policy()
        )
        await _session(net, endpoint)
        first = asyncio.create_task(endpoint.execute(_request(SERIAL)))
        await _settle()
        assert (await first).ok
        second = await endpoint.execute(_request(SERIAL))
        assert second.error is not None
        assert second.error.code == "inbound_send_refused"
        assert net.writes == 1
        await _session(net, endpoint)
        third = asyncio.create_task(endpoint.execute(_request(SERIAL)))
        await _settle()
        assert (await third).ok
        await endpoint.close()

    asyncio.run(scenario())


# --- listener and session registry -------------------------------------------------


def _registry(
    endpoints: dict[str, TransportEndpoint],
    clock: ManualClock,
    *,
    allowed: tuple[str, ...] = ("127.0.0.0/8",),
    max_sessions: int = 4,
) -> SessionRegistry:
    return SessionRegistry(
        [ip_network(n) for n in allowed], endpoints, clock, max_sessions=max_sessions
    )


def _endpoint(name: str, clock: ManualClock) -> TransportEndpoint:
    return TransportEndpoint(name, KEY, _config(), clock)


# Feature: inbound-push-gateway, Property 1: peer admission and mapping
@PROP
@given(
    hosts=st.lists(
        st.ip_addresses(v=4).map(str), min_size=1, max_size=4, unique=True
    ),
    networks=st.lists(
        st.ip_addresses(v=4).flatmap(
            lambda a: st.integers(8, 32).map(lambda p: f"{a}/{p}")
        ),
        max_size=3,
    ),
    peer=st.ip_addresses(v=4).map(str),
    pick_host=st.booleans(),
)
def test_peer_is_admitted_exactly_when_allowed_and_mapped_to_its_device(
    hosts: list[str], networks: list[str], peer: str, pick_host: bool
) -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock)
        endpoints = {h: _endpoint(h, clock) for h in hosts}
        registry = SessionRegistry(
            [ip_network(n, strict=False) for n in networks],
            endpoints,
            clock,
            max_sessions=len(hosts),
        )
        candidate = hosts[0] if pick_host else peer
        reader, writer = await net.connect("peer", 0)
        result = await registry.accept(reader, writer, candidate)
        admitted = candidate in endpoints and any(
            ip_address(candidate) in ip_network(n, strict=False) for n in networks
        )
        assert (result is AcceptResult.ACCEPTED) == admitted
        if admitted:
            assert endpoints[candidate].connection_epoch == 1
            assert not writer.closed
        else:
            assert result is AcceptResult.REJECTED_PEER
            assert writer.closed
            assert net.writes == 0
            assert all(e.connection_epoch == 0 for e in endpoints.values())
        for endpoint in endpoints.values():
            await endpoint.close()

    asyncio.run(scenario())


def test_shorten_peer_masks_the_last_host_part() -> None:
    assert shorten_peer("192.168.1.77") == "192.168.1.x"
    assert shorten_peer("::ffff:10.1.2.3") == "10.1.2.x"
    assert shorten_peer("2001:db8::5").endswith(":x")
    assert shorten_peer("not-an-ip") == "unknown"


def test_session_limit_rejects_a_further_peer_and_counts_it() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock)
        endpoints = {"10.0.0.1": _endpoint("a", clock), "10.0.0.2": _endpoint("b", clock)}
        registry = _registry(endpoints, clock, allowed=("10.0.0.0/24",), max_sessions=1)
        first = await registry.accept(*await net.connect("p", 0), "10.0.0.1")
        reader, writer = await net.connect("p", 0)
        second = await registry.accept(reader, writer, "10.0.0.2")
        assert (first, second) == (AcceptResult.ACCEPTED, AcceptResult.REJECTED_LIMIT)
        assert writer.closed
        assert registry.counters[AcceptResult.REJECTED_LIMIT] == 1
        # the peer that already has a session replaces it instead of hitting the limit
        again = await registry.accept(*await net.connect("p", 0), "10.0.0.1")
        assert again is AcceptResult.REPLACED
        assert [s.peer for s in registry.sessions()] == ["10.0.0.x"]
        for endpoint in endpoints.values():
            await endpoint.close()

    asyncio.run(scenario())


def test_peer_is_refused_without_tsdb_setting_and_nothing_is_sent() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock)
        endpoints = {"10.0.0.1": _endpoint("a", clock)}
        tsdb = {"configured": False}
        registry = SessionRegistry(
            [ip_network("10.0.0.0/24")],
            endpoints,
            clock,
            admit=lambda: tsdb["configured"],
        )
        reader, writer = await net.connect("p", 0)
        refused = await registry.accept(reader, writer, "10.0.0.1")
        assert refused is AcceptResult.REJECTED_NO_TSDB
        assert writer.closed
        assert net.writes == 0
        assert endpoints["10.0.0.1"].connection_epoch == 0
        assert registry.counters[AcceptResult.REJECTED_NO_TSDB] == 1
        tsdb["configured"] = True
        accepted = await registry.accept(*await net.connect("p", 0), "10.0.0.1")
        assert accepted is AcceptResult.ACCEPTED
        for endpoint in endpoints.values():
            await endpoint.close()
    asyncio.run(scenario())
def test_replace_targets_retargets_new_sessions_only() -> None:
    async def scenario() -> None:
        clock = ManualClock()
        net = FakeNetwork(clock)
        old, new = _endpoint("old", clock), _endpoint("new", clock)
        registry = _registry({"10.0.0.1": old}, clock, allowed=("10.0.0.0/24",))
        assert await registry.accept(*await net.connect("p", 0), "10.0.0.1") is (
            AcceptResult.ACCEPTED
        )
        registry.replace_targets({"10.0.0.2": new})
        assert old.has_session
        assert await registry.accept(*await net.connect("p", 0), "10.0.0.1") is (
            AcceptResult.REJECTED_PEER
        )
        assert await registry.accept(*await net.connect("p", 0), "10.0.0.2") is (
            AcceptResult.ACCEPTED
        )
        await old.close()
        await new.close()

    asyncio.run(scenario())


async def _start_listener(
    endpoints: dict[str, TransportEndpoint],
    *,
    allowed: tuple[str, ...] = ("127.0.0.0/8",),
    max_sessions: int = 4,
) -> tuple[InboundListener, SessionRegistry]:
    clock = ManualClock()
    registry = _registry(endpoints, clock, allowed=allowed, max_sessions=max_sessions)
    listener = InboundListener(registry, "127.0.0.1", 0, clock)
    await listener.start()
    return listener, registry


async def _wait_for(predicate) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_listener_attaches_a_real_connection_and_newest_session_wins() -> None:
    clock = ManualClock()
    endpoint = _endpoint("e", clock)
    listener, registry = await _start_listener({"127.0.0.1": endpoint})
    port = listener.bind[1]
    _, first = await asyncio.open_connection("127.0.0.1", port)
    await _wait_for(lambda: endpoint.connection_epoch == 1)
    old_reader, second = await asyncio.open_connection("127.0.0.1", port)
    await _wait_for(lambda: endpoint.connection_epoch == 2)
    assert registry.counters[AcceptResult.REPLACED] == 1
    assert endpoint.last_close_reason == "session_replaced"
    first.close()
    second.close()
    await listener.close(2.0)
    assert not listener.listening
    assert not endpoint.has_session
    del old_reader


async def test_listener_closes_a_foreign_peer_without_sending_a_byte() -> None:
    clock = ManualClock()
    endpoint = _endpoint("e", clock)
    listener, registry = await _start_listener(
        {"127.0.0.1": endpoint}, allowed=("10.0.0.0/8",)
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", listener.bind[1])
    with contextlib.suppress(ConnectionError):
        assert await asyncio.wait_for(reader.read(), 2.0) == b""
    await _wait_for(lambda: registry.counters[AcceptResult.REJECTED_PEER] == 1)
    assert endpoint.connection_epoch == 0
    writer.close()
    await listener.close(2.0)


async def test_listener_refuses_a_connection_over_the_session_limit() -> None:
    clock = ManualClock()
    endpoints = {"127.0.0.1": _endpoint("a", clock), "127.0.0.2": _endpoint("b", clock)}
    listener, registry = await _start_listener(endpoints, max_sessions=1)
    port = listener.bind[1]
    _, first = await asyncio.open_connection("127.0.0.1", port)
    await _wait_for(lambda: endpoints["127.0.0.1"].has_session)
    reader, second = await asyncio.open_connection(
        "127.0.0.1", port, local_addr=("127.0.0.2", 0)
    )
    with contextlib.suppress(ConnectionError):
        assert await asyncio.wait_for(reader.read(), 2.0) == b""
    await _wait_for(lambda: registry.counters[AcceptResult.REJECTED_LIMIT] == 1)
    assert not endpoints["127.0.0.2"].has_session
    first.close()
    second.close()
    await listener.close(2.0)


async def test_bind_failure_names_address_and_port() -> None:
    clock = ManualClock()
    listener, registry = await _start_listener({"127.0.0.1": _endpoint("e", clock)})
    port = listener.bind[1]
    second = InboundListener(registry, "127.0.0.1", port, clock)
    with pytest.raises(ConfigError) as caught:
        await second.start()
    detail = str(caught.value.context["detail"])
    assert "127.0.0.1" in detail
    assert str(port) in detail
    await listener.close(2.0)


async def test_stop_accepting_refuses_new_connections_and_keeps_sessions() -> None:
    clock = ManualClock()
    endpoint = _endpoint("e", clock)
    listener, _ = await _start_listener({"127.0.0.1": endpoint})
    port = listener.bind[1]
    _, writer = await asyncio.open_connection("127.0.0.1", port)
    await _wait_for(lambda: endpoint.has_session)
    listener.stop_accepting()
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)
    assert endpoint.has_session
    writer.close()
    await listener.close(2.0)
    assert not endpoint.has_session
# --- job matrix, REST behaviour and registered push -------------------------------
_REGISTRY = Path(__file__).resolve().parent / "fixtures" / "objects.json"
def _push_policy(object_ids: list[int], *, pas_period_write: bool) -> SendPolicy:
    return SendPolicy(
        TransportMode.INBOUND,
        frozenset({ProfileComponent.REGISTERED_PUSH}),
        pas_period_write=pas_period_write,
        periodic_object_ids=object_ids,
    )
async def _registered(
    *, write_period: bool, ids: list[int] | None = None
) -> tuple[FakeNetwork, TransportEndpoint, PeriodicManager, AccessSerializer]:
    clock = AutoClock()  # auto-advancing time: the idle watcher must never expire here
    net = FakeNetwork(clock)
    object_ids = ids or [0x1111, 0x2222]
    policy = _push_policy(object_ids, pas_period_write=write_period)
    endpoint = TransportEndpoint(
        "e", KEY, _config(idle_timeout_seconds=1e12), clock, send_policy=policy
    )
    serializer = AccessSerializer(
        endpoint, endpoint.execute, queue_max_length=10, queue_max_wait_seconds=10
    )
    serializer.start()
    manager = PeriodicManager(
        endpoint,
        serializer,
        DeviceKey(KEY),
        object_ids,
        30,
        clock,
        write_period=write_period,
    )
    return net, endpoint, manager, serializer
async def test_registration_without_session_is_deferred_and_never_dials() -> None:
    net, endpoint, manager, serializer = await _registered(write_period=False)
    assert await manager.ensure() is False
    assert manager.consecutive_failures == 0
    assert net.connects == 0
    assert net.writes == 0
    await serializer.stop()
    await endpoint.close()
async def test_registered_push_registers_once_per_epoch_without_writing_pas_period() -> None:
    net, endpoint, manager, serializer = await _registered(write_period=False)
    await _session(net, endpoint)
    assert await manager.ensure() is True
    commands = [(f.command, f.object_id) for _, f in net.frames]
    assert commands == [
        (Command.READ_PERIODICALLY, 0x1111),
        (Command.READ_PERIODICALLY, 0x2222),
    ]
    assert await manager.ensure() is True  # same epoch: no second round
    assert len(net.frames) == 2
    await _session(net, endpoint)  # new epoch registers again
    assert await manager.ensure() is True
    assert len(net.frames) == 4
    assert await manager.teardown() is True  # this instance wrote nothing: no pas.period reset
    assert len(net.frames) == 4
    await serializer.stop()
    await endpoint.close()
async def test_pas_period_is_written_and_reset_only_when_enabled() -> None:
    net, endpoint, manager, serializer = await _registered(write_period=True)
    await _session(net, endpoint)
    assert await manager.ensure() is True
    assert (Command.WRITE, PAS_PERIOD_OBJECT_ID) in [
        (f.command, f.object_id) for _, f in net.frames
    ]
    await manager.teardown()
    resets = [f for _, f in net.frames if f.command is Command.WRITE]
    assert len(resets) == 2
    await serializer.stop()
    await endpoint.close()
def test_registration_is_capped_at_64_object_ids() -> None:
    clock = AutoClock()
    endpoint = TransportEndpoint("e", KEY, _config(), clock)
    with pytest.raises(ConfigError):
        PeriodicManager(
            endpoint, None, DeviceKey(KEY), list(range(65)), 30, clock, write_period=False
        )
async def _inbound_gateway() -> tuple[RctGateway, MemoryCache, ManualClock, TransportEndpoint, FakeNetwork]:
    clock = ManualClock()
    net = FakeNetwork(clock)
    catalog = RegistryCatalog.from_file(_REGISTRY)
    cache = MemoryCache(10, 20)
    gateway = RctGateway(
        catalog,
        cache,
        clock,
        Allowlist({}, catalog),
        inbound=True,
        inbound_liveness_seconds=60.0,
    )
    device = DeviceEntry(device_id="inv1", host="10.0.0.5")
    endpoint = TransportEndpoint(
        "e",
        device.key.endpoint,
        _config(),
        clock,
        on_value=gateway.value_sink(device.key),
    )
    serializer = AccessSerializer(endpoint, gateway.handler(endpoint), cache_hit=gateway.cache_hit)
    serializer.start()
    gateway.add_device(DeviceBinding(device, endpoint, serializer))
    return gateway, cache, clock, endpoint, net
async def test_rest_reads_come_from_the_cache_and_misses_are_refused() -> None:
    gateway, cache, clock, endpoint, net = await _inbound_gateway()
    key = ("inv1", "battery_power")
    cache.put(
        key,
        1.5,
        measured_at=clock.now(),
        received_monotonic=clock.monotonic(),
        origin="push",
    )
    clock.advance(15)  # past the TTL, inside the grace window: still served, marked stale
    reading = await gateway.read_metric("inv1", "battery_power", fresh=True)
    assert (reading.value, reading.source, reading.stale) == (1.5, "cache", True)
    assert reading.age_seconds == pytest.approx(15)
    clock.advance(30)  # expired
    with pytest.raises(InboundSendRefused):
        await gateway.read_metric("inv1", "battery_power", fresh=False)
    with pytest.raises(InboundSendRefused):
        await gateway.read_metric("inv1", "battery_soc", fresh=False)
    assert net.writes == 0
    await endpoint.close()
async def test_rest_write_and_action_are_refused_in_inbound_mode() -> None:
    gateway, _, _, endpoint, net = await _inbound_gateway()
    with pytest.raises(InboundSendRefused):
        await gateway.write_metric("inv1", "battery_power", 1.0)
    with pytest.raises(InboundSendRefused):
        await gateway.trigger_action("inv1", "battery_power", 1.0)
    assert net.writes == 0
    await endpoint.close()
async def test_device_liveness_follows_the_last_received_frame() -> None:
    gateway, _, clock, endpoint, net = await _inbound_gateway()
    assert gateway.device_status("inv1").state is DeviceState.STARTING
    await _session(net, endpoint)
    net.push(Frame(Command.RESPONSE, 0x1111, b"\x00\x00\x00\x01"))
    await _settle()
    status = gateway.device_status("inv1")
    assert status.state is DeviceState.OK
    assert status.liveness_source == "periodic"
    clock.advance(61)
    assert gateway.device_status("inv1").state is DeviceState.UNREACHABLE
    await endpoint.close()


# --- diagnostic capture and probe (Requirements 9.5, 9.6, 10) ---------------------------------

# Feature: inbound-push-gateway, Property 15: the capture stays bounded
@PROP
@given(
    sessions=st.lists(
        st.lists(
            st.tuples(
                st.sampled_from(["rx", "run", "rxframe", "txframe"]),
                st.binary(max_size=3000),
            ),
            max_size=40,
        ),
        min_size=1,
        max_size=12,
    )
)
def test_capture_never_exceeds_its_session_and_total_limits(sessions) -> None:
    recorder = CaptureRecorder(lambda: 0.0)
    for index, events in enumerate(sessions):
        handle = recorder.session_started("e", f"10.0.0.{index + 1}", index + 1)
        for kind, data in events:
            if kind == "rx":
                handle.rx(data)
            elif kind == "run":
                handle.run(data)
            else:
                handle.frame(Frame(Command.RESPONSE, 1, data), sent=kind == "txframe")
        assert recorder.size <= TOTAL_LIMIT
    exported = recorder.export()
    assert 0 < len(exported["sessions"]) <= len(sessions)
    assert exported["sessions"][-1]["epoch"] == len(sessions)  # the oldest sessions go first
    for session in exported["sessions"]:
        assert len(bytes.fromhex(session["raw_hex"])) <= SESSION_RAW_LIMIT
        assert len(session["frames"]) <= SESSION_FRAME_LIMIT
        assert len(session["sent"]) <= SESSION_FRAME_LIMIT
        assert all(len(bytes.fromhex(r["hex"])) <= RUN_BYTE_LIMIT for r in session["non_frame_runs"])
        assert all(len(f["payload_hex"]) <= 2 * FRAME_EXCERPT_LIMIT for f in session["frames"])


def test_capture_drops_the_oldest_session_when_the_total_limit_is_exceeded() -> None:
    recorder = CaptureRecorder(lambda: 0.0, total_limit=600)
    for epoch in range(1, 6):
        recorder.session_started("e", "10.0.0.9", epoch).rx(b"x" * 300)
    epochs = [s["epoch"] for s in recorder.export()["sessions"]]
    assert epochs[-1] == 5 and 1 not in epochs
    assert recorder.size <= 600


async def test_capture_records_a_session_with_short_peer_and_one_log_line(caplog) -> None:
    clock = AutoClock()
    net = FakeNetwork(clock)
    recorder = CaptureRecorder(clock.monotonic, clock.now)
    policy = SendPolicy(TransportMode.INBOUND, frozenset({ProfileComponent.HISTORY_QUERIES_ENABLED}))
    endpoint = TransportEndpoint(
        "e", KEY, _config(idle_timeout_seconds=1e12), clock, send_policy=policy, capture=recorder
    )
    reader, writer = await net.connect("peer", 0)
    await endpoint.attach(reader, writer, "192.168.7.45")
    net.writers[-1].deliver(b"AT+\r" + encode_frame(Frame(Command.RESPONSE, 0x1111, b"\x00\x00\x00\x01")))
    await _settle()
    task = asyncio.create_task(endpoint.execute(_request(SERIAL)))
    await _settle()
    assert (await task).ok
    with caplog.at_level("INFO", logger="app.transport.capture"):
        await endpoint.close()
    (session,) = recorder.export()["sessions"]
    assert session["peer"] == "192.168.7.x"
    assert b"AT+\r".hex() in [r["hex"] for r in session["non_frame_runs"]]
    assert session["raw_hex"].startswith("41542b0d")
    assert [f["direction"] for f in session["sent"]] == ["tx"]
    assert next(f["object_id"] for f in session["frames"]) == "0x00001111"
    assert len([r for r in caplog.records if r.name == "app.transport.capture"]) == 1
    assert "192.168.7.45" not in str(recorder.export())


async def _probe_setup(tmp_path, *, capture: bool, behavior=None):
    clock = AutoClock()
    net = FakeNetwork(clock)
    if behavior is not None:
        net.behavior = behavior
    catalog = RegistryCatalog.from_file(shipped_registry_path())
    gateway = RctGateway(catalog, MemoryCache(10, 20), clock, Allowlist({}, catalog), inbound=True)
    device = DeviceEntry(device_id="inv1", host="10.0.0.5")
    recorder = CaptureRecorder(clock.monotonic, clock.now) if capture else None
    policy = SendPolicy(
        TransportMode.INBOUND,
        capture_enabled=capture,
        timeseries_object_ids=[catalog.object_entry(LOGGER_PROBE_METRIC).object_id],
    )
    endpoint = TransportEndpoint(
        "e",
        device.key.endpoint,
        _config(idle_timeout_seconds=1e12, response_timeout_seconds=1.0),
        clock,
        on_value=gateway.value_sink(device.key),
        send_policy=policy,
        capture=recorder,
    )
    serializer = AccessSerializer(endpoint, gateway.handler(endpoint))
    gateway.add_device(DeviceBinding(device, endpoint, serializer))
    reader, writer = await net.connect("peer", 0)
    await endpoint.attach(reader, writer, "10.0.0.5")
    ledger = LedgerDb(tmp_path / "ledger.db")
    ledger.migrate()
    store = GateStore(ledger)
    probe = DiagnosticProbe(gateway, store, recorder, catalog, clock, enabled=capture)
    return probe, endpoint, net, store


async def test_probe_sends_exactly_one_serial_read_and_stores_it_without_setting_a_gate(tmp_path) -> None:
    probe, endpoint, net, store = await _probe_setup(tmp_path, capture=True)
    result = await probe.run("inv1", ProbeKind.SERIAL, confirmed=True, operator="alice")
    assert result.outcome.value == "response"
    assert result.object_matches is True
    assert net.writes == 1
    (stored,) = store.probes(GateId.G3)
    assert stored.request_hex == result.request_hex and stored.response_hex == result.response_hex
    assert stored.capture is not None and stored.capture["sessions"][0]["sent"]
    assert all(r.state is GateState.OPEN for r in store.report().values())
    # the allowance ended with the trigger: the next serial read is refused again
    again = await endpoint.execute(_request(SERIAL))
    assert again.error is not None and again.error.code == "inbound_send_refused"
    assert net.writes == 1
    await endpoint.close()


async def test_probe_records_a_timeout_after_one_logger_query_and_does_not_retry(tmp_path) -> None:
    probe, endpoint, net, store = await _probe_setup(tmp_path, capture=True, behavior=lambda frame: "ignore")
    result = await probe.run("inv1", ProbeKind.LOGGER, confirmed=True, operator="alice")
    assert result.outcome.value == "timeout"
    assert result.response_hex is None
    assert net.writes == 1
    assert store.probes()[0].outcome.value == "timeout"
    await endpoint.close()


async def test_probe_needs_confirmation_capture_and_a_session(tmp_path) -> None:
    probe, endpoint, net, _ = await _probe_setup(tmp_path, capture=True)
    with pytest.raises(InboundSendRefused) as unconfirmed:
        await probe.run("inv1", ProbeKind.SERIAL, confirmed=False, operator="alice")
    assert unconfirmed.value.context["reason"] == "probe_not_confirmed"
    await endpoint.close()
    closed = await probe.run("inv1", ProbeKind.SERIAL, confirmed=True, operator="alice")
    assert closed.outcome.value == "error" and closed.error_code is not None
    assert net.writes == 0


async def test_probe_is_unavailable_while_capture_is_disabled(tmp_path) -> None:
    probe, endpoint, net, store = await _probe_setup(tmp_path, capture=False)
    with pytest.raises(InboundSendRefused) as refused:
        await probe.run("inv1", ProbeKind.SERIAL, confirmed=True, operator="alice")
    assert refused.value.context["reason"] == "probe_not_available"
    assert net.writes == 0 and store.probes() == []
    await endpoint.close()
