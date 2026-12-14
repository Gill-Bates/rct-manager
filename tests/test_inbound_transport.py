#!/usr/bin/env python3
#
# tests/test_inbound_transport.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Inbound endpoint: attach lifecycle, idle timeout, no outbound connect, send policy."""

import asyncio
from datetime import timedelta

import pytest

from app.config import TransportMode
from app.errors import DeviceUnreachable
from app.protocol.frames import Frame
from app.protocol.types import Command
from app.transport.endpoint import EndpointConfig, EndpointState, TransportEndpoint
from app.transport.send_policy import ProfileComponent, SendPolicy
from tests.conftest import ManualClock
from tests.fakes import FakeNetwork
from tests.test_send_gate_properties import KEY, _request

SERIAL = 0x7924ABD9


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
