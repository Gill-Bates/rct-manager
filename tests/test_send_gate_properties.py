#!/usr/bin/env python3
#
# tests/test_send_gate_properties.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Properties 7 and 8: minimum pause at the send gate, one connection and one transaction per endpoint."""

import asyncio
from datetime import timedelta
from itertools import pairwise

import pytest
from gillbates_rct_protocol.frames import Frame
from gillbates_rct_protocol.types import Command
from hypothesis import given, settings
from hypothesis import strategies as st

from app.config import DeviceKey, EndpointKey, TransportMode
from app.errors import InboundSendRefused
from app.transport.endpoint import EndpointConfig, TransportEndpoint
from app.transport.send_gate import SendGate
from app.transport.send_policy import (
    PAS_PERIOD_OBJECT_ID,
    FrameClass,
    ProfileComponent,
    SendPolicy,
    sends_to_inverter,
)
from app.transport.types import TransactionOrigin, TransactionRequest
from tests.conftest import AutoClock
from tests.fakes import FakeNetwork

PROP = settings(max_examples=100, deadline=None)
KEY = EndpointKey("10.0.0.5", 8899)


def _request(object_id: int = 1, command: Command = Command.READ) -> TransactionRequest:
    return TransactionRequest(DeviceKey(KEY), Frame(command, object_id), TransactionOrigin.CALLER, "read")


# Feature: rct-manager, Property 7: minimum pause at the Send_Gate
@PROP
@given(
    st.integers(0, 1000),
    st.lists(st.tuples(st.integers(0, 1500), st.integers(1, 3)), min_size=1, max_size=8),
)
def test_minimum_pause_between_any_two_frames(interval_ms: int, steps: list[tuple[int, int]]) -> None:
    async def collect() -> list[float]:
        clock = AutoClock()
        gate = SendGate(timedelta(milliseconds=interval_ms), clock)
        stamps: list[float] = []

        class Writer:
            closed = False

            def is_closing(self) -> bool:
                return False

            def write(self, data: bytes) -> None:
                stamps.append(clock.monotonic())

            async def drain(self) -> None:
                return None

        for gap_ms, burst in steps:
            clock.advance(gap_ms / 1000)
            await asyncio.gather(*(gate.send(Writer(), b"x") for _ in range(burst)))
        return stamps

    stamps = asyncio.run(collect())
    for a, b in pairwise(stamps):
        assert b - a >= interval_ms / 1000 - 1e-9


# Feature: rct-manager, Property 8: at most one connection and at most one transaction per endpoint
@PROP
@given(
    st.lists(st.sampled_from(["respond", "ignore", "drop"]), min_size=1, max_size=6),
    st.integers(0, 2),
)
def test_single_connection_and_single_transaction(behaviors: list[str], failing_connects: int) -> None:
    async def scenario() -> tuple[int, int]:
        clock = AutoClock()
        net = FakeNetwork(clock, fail_connects=failing_connects)
        queue = list(behaviors)
        net.behavior = lambda frame: queue.pop(0) if queue else "respond"
        cfg = EndpointConfig(response_timeout_seconds=0.01, min_interval=timedelta(0))
        endpoint = TransportEndpoint("endpoint-1", KEY, cfg, clock, connector=net.connect)
        running = peak = 0
        original = endpoint._attempt

        async def counted(request, timeout):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                return await original(request, timeout)
            finally:
                running -= 1

        endpoint._attempt = counted
        await asyncio.gather(*(endpoint.execute(_request(i)) for i in range(len(behaviors) + 1)))
        await endpoint.close()
        return net.max_open, peak

    max_open, peak = asyncio.run(scenario())
    assert max_open <= 1
    assert peak <= 1


_REQUEST_COMMANDS = [
    Command.READ,
    Command.WRITE,
    Command.LONG_WRITE,
    Command.READ_PERIODICALLY,
    Command.READ_M,
    Command.WRITE_M,
    Command.LONG_WRITE_M,
    Command.READ_PERIODICALLY_M,
]


def _frame(command: Command, object_id: int) -> Frame:
    plant = 1 if int(command) & 0x40 else None
    return Frame(command, object_id, b"", plant)


# Feature: inbound-push-gateway, Property 5: receive_only refuses every outgoing frame
@PROP
@given(st.sampled_from(_REQUEST_COMMANDS), st.integers(0, 2**32 - 1), st.integers(1, 5))
def test_receive_only_refuses_every_frame(command: Command, object_id: int, epoch: int) -> None:
    policy = SendPolicy(
        TransportMode.INBOUND,
        periodic_object_ids={object_id},
        timeseries_object_ids={object_id},
    )
    with pytest.raises(InboundSendRefused) as refused:
        policy.check(_frame(command, object_id), epoch)
    assert refused.value.code == "inbound_send_refused"
    assert not policy.sends_to_inverter


# Feature: inbound-push-gateway, Property 8: sends_to_inverter is false exactly for receive_only alone
@PROP
@given(st.sets(st.sampled_from(list(ProfileComponent)), min_size=1))
def test_sends_to_inverter_only_false_for_receive_only(components: set[ProfileComponent]) -> None:
    profile = frozenset(components)
    assert sends_to_inverter(profile) is (profile != {ProfileComponent.RECEIVE_ONLY})


@PROP
@given(st.sampled_from(_REQUEST_COMMANDS), st.integers(0, 2**32 - 1))
def test_outbound_policy_allows_every_frame(command: Command, object_id: int) -> None:
    SendPolicy(TransportMode.OUTBOUND).check(_frame(command, object_id), 1)


def _inbound(
    *components: ProfileComponent,
    pas_period_write: bool = False,
    periodic_object_ids: frozenset[int] = frozenset(),
    timeseries_object_ids: frozenset[int] = frozenset(),
    capture_enabled: bool = False,
) -> SendPolicy:
    return SendPolicy(
        TransportMode.INBOUND,
        frozenset(components),
        pas_period_write=pas_period_write,
        periodic_object_ids=periodic_object_ids,
        timeseries_object_ids=timeseries_object_ids,
        capture_enabled=capture_enabled,
    )


def test_registered_push_allows_listed_periodic_objects_only() -> None:
    policy = _inbound(ProfileComponent.REGISTERED_PUSH, periodic_object_ids=frozenset({0x10}))
    policy.check(Frame(Command.READ_PERIODICALLY, 0x10), 1)
    for frame in (
        Frame(Command.READ_PERIODICALLY, 0x11),
        Frame(Command.READ, 0x10),
        Frame(Command.WRITE, PAS_PERIOD_OBJECT_ID),
        Frame(Command.READ, PAS_PERIOD_OBJECT_ID),
    ):
        with pytest.raises(InboundSendRefused):
            policy.check(frame, 1)


def test_registered_push_allows_pas_period_only_when_enabled() -> None:
    policy = _inbound(ProfileComponent.REGISTERED_PUSH, pas_period_write=True)
    policy.check(Frame(Command.WRITE, PAS_PERIOD_OBJECT_ID, b"\x00\x00\x00\x0a"), 1)
    policy.check(Frame(Command.READ, PAS_PERIOD_OBJECT_ID), 1)
    with pytest.raises(InboundSendRefused):
        policy.check(Frame(Command.WRITE, PAS_PERIOD_OBJECT_ID + 1), 1)


def test_history_queries_allow_logger_query_and_one_serial_read_per_session() -> None:
    policy = _inbound(ProfileComponent.HISTORY_QUERIES_ENABLED, timeseries_object_ids=frozenset({0x20}))
    policy.check(Frame(Command.WRITE, 0x20, b"\x00\x00\x00\x01"), 1)
    policy.check(Frame(Command.READ, 0x7924ABD9), 1)
    with pytest.raises(InboundSendRefused):
        policy.check(Frame(Command.READ, 0x7924ABD9), 1)
    policy.check(Frame(Command.READ, 0x7924ABD9), 2)
    for frame in (Frame(Command.WRITE, 0x21), Frame(Command.READ, 0x20), Frame(Command.LONG_WRITE, 0x20)):
        with pytest.raises(InboundSendRefused):
            policy.check(frame, 2)


def test_diagnostic_probe_allows_exactly_one_frame_and_needs_capture() -> None:
    with pytest.raises(InboundSendRefused):
        _inbound(ProfileComponent.RECEIVE_ONLY).arm_probe(FrameClass.READ_SERIAL)
    policy = _inbound(ProfileComponent.RECEIVE_ONLY, capture_enabled=True)
    policy.arm_probe(FrameClass.READ_SERIAL)
    assert ProfileComponent.DIAGNOSTIC_PROBE in policy.profile
    assert policy.sends_to_inverter
    policy.check(Frame(Command.READ, 0x7924ABD9), 1)
    assert ProfileComponent.DIAGNOSTIC_PROBE not in policy.profile
    assert not policy.sends_to_inverter
    with pytest.raises(InboundSendRefused):
        policy.check(Frame(Command.READ, 0x7924ABD9), 1)
