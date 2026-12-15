#!/usr/bin/env python3
#
# tests/test_values_properties.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Properties 14 (cache consistency), 17 (scalar share) and 18."""

import asyncio
import struct
from datetime import timedelta
from pathlib import Path

import pytest
from gillbates_rct_protocol.catalog.registry import RegistryCatalog
from gillbates_rct_protocol.types import DataType
from gillbates_rct_protocol.values import decode_value, encode_value, integer_bounds
from hypothesis import given, settings
from hypothesis import strategies as st

from app.config import DeviceEntry
from app.errors import DecodeLengthMismatch, DeviceUnreachable, ProtocolError
from app.gateway.base import StaleReason
from app.gateway.cache import MemoryCache
from app.gateway.rct import DeviceBinding, RctGateway
from app.scheduling.retry import RetryConfig
from app.scheduling.serializer import AccessSerializer
from app.security.allowlist import Allowlist
from app.transport.endpoint import EndpointConfig, TransportEndpoint
from tests.conftest import AutoClock
from tests.fakes import FakeNetwork

PROP = settings(max_examples=200, deadline=None)

_INT_RANGES = {
    DataType.UINT8: (0, 2**8 - 1),
    DataType.INT8: (-(2**7), 2**7 - 1),
    DataType.UINT16: (0, 2**16 - 1),
    DataType.INT16: (-(2**15), 2**15 - 1),
    DataType.UINT32: (0, 2**32 - 1),
    DataType.INT32: (-(2**31), 2**31 - 1),
    DataType.ENUM: (0, 2**32 - 1),
}


# Feature: rct-manager, Property 17: value round-trip across all data types
@PROP
@given(st.data())
def test_integer_round_trip(data: st.DataObject) -> None:
    data_type = data.draw(st.sampled_from(list(_INT_RANGES)))
    low, high = _INT_RANGES[data_type]
    value = data.draw(st.integers(low, high))
    assert decode_value(data_type, encode_value(data_type, value)) == value


@PROP
@given(st.booleans())
def test_bool_round_trip(value: bool) -> None:
    assert decode_value(DataType.BOOL, encode_value(DataType.BOOL, value)) is value


@PROP
@given(st.floats(width=32, allow_nan=False, allow_infinity=False))
def test_float_round_trip(value: float) -> None:
    result = decode_value(DataType.FLOAT, encode_value(DataType.FLOAT, value))
    assert result == value


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_float_is_rejected_on_both_wire_boundaries(value: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        encode_value(DataType.FLOAT, value)
    with pytest.raises(ProtocolError) as exc:
        decode_value(DataType.FLOAT, struct.pack(">f", value))
    assert exc.value.code == "invalid_float"


def test_integer_bounds_match_the_encoder() -> None:
    for kind, bounds in _INT_RANGES.items():
        assert integer_bounds(kind) == bounds


@PROP
@given(
    st.text(
        alphabet=st.characters(exclude_categories=("Cs",), exclude_characters="\x00�"),
        max_size=40,
    )
)
def test_string_round_trip(value: str) -> None:
    assert decode_value(DataType.STRING, encode_value(DataType.STRING, value)) == value


def test_bool_maps_any_nonzero_to_true() -> None:
    assert decode_value(DataType.BOOL, b"\x00") is False
    assert decode_value(DataType.BOOL, b"\x07") is True


def test_byte_width_overrides_default() -> None:
    assert decode_value(DataType.UINT32, b"\x01\x00", byte_width=2) == 256
    assert decode_value(DataType.INT16, b"\xff\xfe") == -2


def test_length_mismatch_reports_expected_and_received() -> None:
    with pytest.raises(DecodeLengthMismatch) as info:
        decode_value(DataType.UINT32, b"\x01\x02")
    assert (info.value.expected, info.value.received) == (4, 2)


# Feature: rct-manager, Property 18: string decoding terminates for every byte sequence
@PROP
@given(st.binary(max_size=200), st.sampled_from(["utf-8", "latin-1"]))
def test_string_decoding_terminates_and_is_deterministic(
    payload: bytes, encoding: str
) -> None:
    first = decode_value(DataType.STRING, payload, encoding=encoding)
    assert first == decode_value(DataType.STRING, payload, encoding=encoding)
    assert "\x00" not in first


def test_string_ends_at_first_nul_and_replaces_invalid_bytes() -> None:
    assert decode_value(DataType.STRING, b"ab\x00cd") == "ab"
    assert decode_value(DataType.STRING, b"a\xffb") == "a�b"


def test_fixed_width_string_round_trips_through_nul_padding() -> None:
    """A decoder that cuts at the first NUL and an encoder that required the text
    itself to fill byte_width exactly made a byte_width-constrained string unwritable even for
    values the decoder had just produced from it. The encoder now NUL-pads instead."""
    encoded = encode_value(DataType.STRING, "RCT", byte_width=16)
    assert encoded == b"RCT" + b"\x00" * 13
    assert decode_value(DataType.STRING, encoded, byte_width=16) == "RCT"


def test_fixed_width_string_rejects_text_that_does_not_fit() -> None:
    with pytest.raises(ValueError, match="does not fit"):
        encode_value(
            DataType.STRING, "0123456789ABCDEF", byte_width=16
        )  # exactly 16 bytes, no room for a NUL
    with pytest.raises(ValueError, match="does not fit"):
        encode_value(DataType.STRING, "too long for the field", byte_width=16)


_REGISTRY = Path(__file__).resolve().parent / "fixtures" / "objects.json"


async def _read_with_cache(
    ttl: int, grace: int, age: int, device_ok: bool, wall_jump: int
) -> tuple:
    clock = AutoClock()
    net = FakeNetwork(clock, fail_connects=0 if device_ok else 1000)
    catalog = RegistryCatalog.from_file(_REGISTRY)
    cache = MemoryCache(ttl, grace)
    gateway = RctGateway(
        catalog,
        cache,
        clock,
        Allowlist({}, catalog),
        retry=RetryConfig(response_timeout_seconds=0.01),
    )
    device = DeviceEntry(device_id="inv1", host="10.0.0.5")
    cfg = EndpointConfig(response_timeout_seconds=0.01, min_interval=timedelta(0))
    endpoint = TransportEndpoint(
        "endpoint-1", device.key.endpoint, cfg, clock, connector=net.connect
    )
    serializer = AccessSerializer(
        endpoint, gateway.handler(endpoint), cache_hit=gateway.cache_hit
    )
    serializer.start()
    gateway.add_device(DeviceBinding(device, endpoint, serializer))
    key = ("inv1", "battery_power")
    cache.put(
        key,
        1.5,
        measured_at=clock.now(),
        received_monotonic=clock.monotonic(),
        origin="transaction",
    )
    started = clock.monotonic()
    clock.advance(age)
    clock.jump_wall(wall_jump)  # a system time step must not change age or validity
    try:
        outcome = await gateway.read_metric("inv1", "battery_power", fresh=False)
    except DeviceUnreachable as exc:
        outcome = exc
    waited = clock.monotonic() - started
    frames = len(net.frames)
    await serializer.stop()
    await endpoint.close()
    return outcome, waited, frames


# Feature: rct-manager, Property 14: cache fields are consistent with each other
@settings(max_examples=100, deadline=None)
@given(
    ttl=st.integers(0, 30),
    grace=st.integers(0, 30),
    age=st.integers(0, 80),
    device_ok=st.booleans(),
    wall_jump=st.integers(-3600, 3600),
)
def test_cache_fields_are_consistent(
    ttl: int, grace: int, age: int, device_ok: bool, wall_jump: int
) -> None:
    outcome, waited, frames = asyncio.run(
        _read_with_cache(ttl, grace, age, device_ok, wall_jump)
    )
    if age <= ttl:
        assert (outcome.source, outcome.stale, outcome.stale_reason, frames) == (
            "cache",
            False,
            None,
            0,
        )
        assert outcome.age_seconds == pytest.approx(age)
    elif device_ok:
        assert (outcome.source, outcome.stale, outcome.stale_reason) == (
            "device",
            False,
            None,
        )
        assert outcome.age_seconds == 0
    elif (
        waited <= ttl + grace
    ):  # the failed attempts consumed time, so the age is taken at the end
        assert (outcome.source, outcome.stale_reason) == (
            "cache",
            StaleReason.DEVICE_UNREACHABLE,
        )
        assert outcome.stale is (waited > ttl)
        assert outcome.age_seconds == pytest.approx(waited)
    else:
        assert isinstance(outcome, DeviceUnreachable)


async def _push_gateway() -> tuple:
    from app.gateway.sample_sink import CompositeSampleSink
    from app.transport.endpoint import TransportMode

    clock = AutoClock()
    catalog = RegistryCatalog.from_file(_REGISTRY)
    cache = MemoryCache(60, 60)
    gateway = RctGateway(catalog, cache, clock, Allowlist({}, catalog))
    device = DeviceEntry(device_id="inv1", host="10.0.0.5")
    endpoint = TransportEndpoint(
        "endpoint-1", device.key.endpoint, EndpointConfig(mode=TransportMode.INBOUND), clock
    )
    serializer = AccessSerializer(endpoint, gateway.handler(endpoint), cache_hit=gateway.cache_hit)
    gateway.add_device(DeviceBinding(device, endpoint, serializer))
    return gateway, cache, catalog, device, CompositeSampleSink


# Feature: inbound-push-gateway, Property 17: a failing sink never stops cache or the other sinks
@settings(max_examples=100, deadline=None)
@given(failing=st.lists(st.booleans(), min_size=1, max_size=5))
def test_pushed_value_reaches_cache_and_every_healthy_sink(failing: list[bool]) -> None:
    from gillbates_rct_protocol.frames import Frame
    from gillbates_rct_protocol.types import Command, FrameKind

    class Sink:
        def __init__(self, fail: bool) -> None:
            self.fail = fail
            self.seen: list[tuple[str, str, float]] = []

        def sample(self, device_id, metric_name, value, measured_at) -> None:
            if self.fail:
                raise RuntimeError("sink down")
            self.seen.append((device_id, metric_name, value))

    async def scenario() -> None:
        gateway, cache, catalog, device, composite = await _push_gateway()
        sinks = [Sink(f) for f in failing]
        gateway.set_sample_sink(composite(sinks))
        entry = catalog.object_entry("battery_power")
        payload = encode_value(DataType.FLOAT, 1.5)
        gateway.value_sink(device.key.endpoint)(
            Frame(Command.RESPONSE, entry.object_id, payload, None), FrameKind.UNSOLICITED_VALUE
        )
        cached = cache.get(("inv1", "battery_power"))
        assert cached is not None and cached.origin == "push" and cached.value == pytest.approx(1.5)
        for sink in sinks:
            assert sink.seen == ([] if sink.fail else [("inv1", "battery_power", pytest.approx(1.5))])

    asyncio.run(scenario())


def test_pushed_unknown_object_is_counted_and_dropped() -> None:
    from gillbates_rct_protocol.frames import Frame
    from gillbates_rct_protocol.types import Command, FrameKind

    async def scenario() -> None:
        gateway, _cache, _catalog, device, _ = await _push_gateway()
        sink = gateway.value_sink(device.key.endpoint)
        sink(Frame(Command.RESPONSE, 0x12345678, b"\x00\x00\x00\x00", None), FrameKind.UNSOLICITED_VALUE)
        assert gateway.unknown_objects("inv1") == 1
        # A periodic frame for an unknown id keeps its old silent drop and is not counted.
        sink(Frame(Command.RESPONSE, 0x12345678, b"\x00\x00\x00\x00", None), FrameKind.PERIODIC_VALUE)
        assert gateway.unknown_objects("inv1") == 1

    asyncio.run(scenario())
