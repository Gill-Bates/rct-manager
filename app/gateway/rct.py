#!/usr/bin/env python3
#
# app/gateway/rct.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""RctGateway: the only adapter that turns metric names into frames (Requirement 30.17)."""

import asyncio
import contextlib
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from gillbates_rct_protocol.catalog.registry import RegistryCatalog, RegistryEntry
from gillbates_rct_protocol.frames import Frame
from gillbates_rct_protocol.slave_data import SlaveData, decode_slave_data
from gillbates_rct_protocol.timeseries import TimeSeriesPoint, decode_timeseries
from gillbates_rct_protocol.types import Command, DataType, FrameKind
from gillbates_rct_protocol.values import ScalarValue, decode_string, decode_value, encode_value

from app.clock import Clock
from app.config import (
    SYSTEM_READBACK_TIMEOUT_SECONDS,
    DeviceEntry,
    DeviceKey,
    EndpointKey,
    FreshPeriodicMode,
)
from app.errors import (
    ActionOutcomeUnknown,
    BudgetExhausted,
    ConfigError,
    DeviceApiError,
    DeviceMaintenance,
    DeviceTimeout,
    DeviceUnreachable,
    FreshNotAvailable,
    InboundSendRefused,
    ProtocolError,
    QueueFullError,
    QueueTimeout,
    UnknownDevice,
    UnknownMetric,
    WriteOutcomeUnknown,
    WriteRejected,
)
from app.gateway.base import (
    ActionOutcome,
    DeviceState,
    DeviceStatus,
    MetricReading,
    StaleReason,
    WriteOutcome,
)
from app.gateway.battery_inventory import (
    BMS_SERIAL_METRIC,
    CAPACITY_AH_FRESH_SECONDS,
    CAPACITY_AH_METRICS,
)
from app.gateway.cache import CacheEntry, CacheFreshness, Origin, ValueStore, age_seconds
from app.gateway.sample_sink import MetricSampleSink
from app.gateway.vendor import SlaveDiscovery, TransportInfo
from app.observability.stats import Histogram
from app.scheduling.budget import BudgetHandle
from app.scheduling.heartbeat import Heartbeat, LivenessSource
from app.scheduling.periodic import (
    FRESH_WINDOW_FACTOR,
    REFRESH_AFTER_FACTOR,
    PeriodicManager,
)
from app.scheduling.retry import RetryConfig, execute_with_retry
from app.scheduling.serializer import AccessSerializer
from app.scheduling.singleflight import SingleFlight
from app.security.allowlist import Allowlist
from app.transport.endpoint import TransportEndpoint
from app.transport.send_policy import INVERTER_SERIAL_OBJECT_ID
from app.transport.types import (
    TransactionOrigin,
    TransactionRequest,
    TransactionResult,
    make_frame,
)

log = logging.getLogger(__name__)
_HISTORY_TRACE_INTERVAL_SECONDS = 60.0
MAX_SLAVES = 31  # network ids the plant network can hold (Requirement 18.10)
_INVERTER_NAME_OBJECT_ID = 0xEBC62737
_INVERTER_SERIAL_OBJECT_ID = INVERTER_SERIAL_OBJECT_ID
REFRESH_MAX_PER_CYCLE = 8  # reads per refresh cycle and device (Requirement 17.28)
REFRESH_FAILURES_CONFIRMED = (
    3  # consecutive failed refresh reads after which a value counts as unanswered
)
# Module serial numbers are static inventory data (t_string), so they are read on a bounded
# discovery pass instead of the periodic set - leaving them in the periodic registration
# destabilises the connection, because an unpopulated slot answers nothing and a missing response
# drops the TCP link. Because the serials never change, a slot is settled ONCE per device lifetime:
# a slot that answered is cached (ANSWERED), a slot the device never answers is confirmed empty
# (EMPTY, via the REFRESH_FAILURES_CONFIRMED channel) and NEITHER is ever read again on a timer.
# Settled knowledge is invalidated only by replace_devices() (a re-addressed device re-discovers).
# This is what stops the connection-churn that a recurring 60 s re-probe of a dead slot caused.
# A very-slow explicit rediscovery for hardware-change-without-reconfiguration could be added later,
# but there is deliberately no recurring re-probe timer here.
INVENTORY_MAX_READS = 16  # upper bound per pass on an idle queue: two towers x seven module_sn slots, plus slack
# Caller reads normally pre-empt an inventory pass, so steady UI polling could starve discovery
# forever. After this many consecutive passes that sent nothing because the queue was busy, each
# further pass sends exactly ONE inventory read past the queue check (ready device only).
INVENTORY_STARVED_PASSES_BEFORE_FORCED_READ = 2
# Per-slot settled states (see read_module_inventory); a slot in this map is never re-read on a timer.
_SLOT_ANSWERED = "answered"
_SLOT_EMPTY_SETTLED = "empty"

_STALE_REASONS: tuple[tuple[type[DeviceApiError], StaleReason], ...] = (
    (DeviceMaintenance, StaleReason.DEVICE_MAINTENANCE),
    (DeviceTimeout, StaleReason.DEVICE_TIMEOUT),
    (DeviceUnreachable, StaleReason.DEVICE_UNREACHABLE),
    (QueueTimeout, StaleReason.QUEUE_TIMEOUT),
    (ProtocolError, StaleReason.PROTOCOL_ERROR),
)


def stale_reason_for(error: DeviceApiError) -> StaleReason | None:
    """Failures that may be answered from the cache; rate limits and shutdown never are."""
    for kind, reason in _STALE_REASONS:
        if isinstance(error, kind):
            return reason
    return None


@dataclass(slots=True)
class DeviceBinding:
    """Runtime parts of one device; the endpoint and serializer are shared by its device group."""

    entry: DeviceEntry
    endpoint: TransportEndpoint
    serializer: AccessSerializer
    heartbeat: Heartbeat | None = None
    periodic: PeriodicManager | None = None
    last_heartbeat_at: datetime | None = None
    reported_name: str | None = None  # the device's own name, read once at startup
    reported_serial: str | None = (
        None  # the device's serial number, read once at startup
    )
    cache_hits: int = 0
    cache_misses: int = 0
    errors: int = 0
    durations: Histogram = field(default_factory=Histogram)


class RctGateway:
    def __init__(
        self,
        catalog: RegistryCatalog,
        cache: ValueStore,
        clock: Clock,
        allowlist: Allowlist,
        *,
        retry: RetryConfig | None = None,
        fresh_mode: FreshPeriodicMode = FreshPeriodicMode.OBSERVE,
        encoding: str = "utf-8",
        heartbeat_metric: str = "inverter_state",
        foreign_frame_threshold: int = 10,
        foreign_window_seconds: float = 60.0,
        singleflight: SingleFlight | None = None,
        slave_cache_ttl_seconds: float = 300.0,
        slave_stable_reads: int = 3,
        slave_max_reads: int = 40,
        sample_sink: MetricSampleSink | None = None,
        inbound: bool = False,
        inbound_liveness_seconds: float = 90.0,
    ) -> None:
        self._inbound = inbound
        self._inbound_liveness = inbound_liveness_seconds
        self._catalog = catalog
        self._cache = cache
        self._clock = clock
        self._allowlist = allowlist
        # Optional passive observer of decoded periodic values; the gateway never learns what it
        # does. None keeps the receiver path exactly as it was.
        self._sample_sink = sample_sink
        self._history_trace_last: dict[tuple[str, str], float] = {}
        self._retry = retry or RetryConfig()
        self._fresh_mode = fresh_mode
        self._encoding = encoding
        self._heartbeat_metric = heartbeat_metric
        self._foreign_threshold = foreign_frame_threshold
        self._foreign_window = foreign_window_seconds
        self._flight = singleflight or SingleFlight()
        self._slave_ttl = slave_cache_ttl_seconds
        self._slave_stable = slave_stable_reads
        self._slave_max = slave_max_reads
        self._slave_cache: dict[str, tuple[float, SlaveDiscovery]] = {}
        self._slave_locks: dict[str, asyncio.Lock] = {}
        self._shutdown_restore = False
        self._write_locks: dict[tuple[str, int], asyncio.Lock] = (
            {}
        )  # one write+readback per object id
        self._devices: dict[str, DeviceBinding] = {}
        self._by_address: dict[tuple[EndpointKey, int | None], str] = {}
        self._unknown_objects: dict[str, int] = {}
        cache.extend_ttl_when(self._fresh_window)
        self._refresh_attempts: dict[tuple[str, str], float] = {}
        self._refresh_failures: dict[tuple[str, str], int] = (
            {}
        )  # consecutive failed refresh reads per key
        # Settle-once module-serial inventory, keyed by device_id. _inventory_state records which
        # slots are settled (ANSWERED/EMPTY) so they are never re-read on a timer; _inventory_values
        # keeps the last successfully read serial per settled-ANSWERED slot so it can be re-put into
        # the cache (TTL exemption) without any device I/O. Cleared only by replace_devices().
        self._inventory_state: dict[str, dict[str, str]] = {}
        self._inventory_values: dict[str, dict[str, tuple[ScalarValue, datetime]]] = {}
        # Consecutive inventory passes per device that sent nothing because callers were queued.
        self._inventory_starved: dict[str, int] = {}
        # Last-known-good battery topology per (device_id, tower prefix), owned by
        # app.gateway.battery_inventory. It is derived from the inventory above and must be dropped
        # with it, otherwise a re-addressed device would keep reporting the old hardware's towers.
        self.module_topology_state: dict[tuple[str, str], dict] = {}

    def read_failed(
        self,
        device_id: str,
        name: str,
        *,
        min_failures: int = REFRESH_FAILURES_CONFIRMED,
    ) -> bool:
        """True once refresh reads of this value failed repeatedly in a row (each already retried).

        Lets a consumer tell "the device does not answer this register" from "not read yet".
        """
        return self._refresh_failures.get((device_id, name), 0) >= min_failures

    def _fresh_window(self, key: tuple[str, str]) -> float | None:
        """Cache hook: bounded freshness window of a live periodic registration (Requirement 17.29)."""
        if key[1] in CAPACITY_AH_METRICS or key[1] == BMS_SERIAL_METRIC:
            return CAPACITY_AH_FRESH_SECONDS
        binding = self._devices.get(key[0])
        if binding is None or binding.periodic is None:
            return None
        try:
            registered = binding.periodic.is_registered(
                self._catalog.object_entry(key[1]).object_id
            )
        except UnknownMetric:
            return None
        return (
            FRESH_WINDOW_FACTOR * binding.periodic.interval_seconds
            if registered
            else None
        )

    async def refresh_stale_periodic(
        self, device_id: str, *, limit: int = REFRESH_MAX_PER_CYCLE
    ) -> int:
        """Read registered values the device stopped pushing; returns the number of reads sent.

        Budget-exempt like the heartbeat (the work budget protects caller access), bounded by ``limit``
        per call; yields to queued callers and stops after two consecutive failures.
        """
        binding = self._device(device_id)
        periodic = binding.periodic
        # A partial registration (some objects refused) must not switch refreshing off for the
        # registered rest: their values would otherwise never reach the cache.
        if periodic is None or not (
            periodic.available or periodic.registered_object_ids
        ):
            return 0
        older_than = REFRESH_AFTER_FACTOR * periodic.interval_seconds
        now = self._clock.monotonic()
        due: list[tuple[float, RegistryEntry]] = []
        for object_id in periodic.registered_object_ids:
            entry = self._catalog.entry_by_object_id(object_id)
            if entry is None:
                continue
            key = (device_id, entry.name)
            cached = self._cache.get(key)
            age = age_seconds(cached, now) if cached is not None else math.inf
            if (
                age > older_than
                and now - self._refresh_attempts.get(key, -math.inf)
                >= periodic.interval_seconds
            ):
                due.append((age, entry))
        # Keys that keep failing go last, so a few unanswered registers cannot starve the others
        # behind the two-failure stop below.
        due.sort(
            key=lambda item: (
                self._refresh_failures.get((device_id, item[1].name), 0) > 0,
                -item[0],
            )
        )
        sent = failures = 0
        for _, entry in due[:limit]:
            parked = binding.endpoint.maintenance() and not binding.endpoint.probe_due()
            if binding.serializer.queue_length() > 0 or parked:
                break  # callers and probes go first; the next cycle continues
            key = (device_id, entry.name)
            self._refresh_attempts[key] = self._clock.monotonic()
            sent += 1
            if (
                await self._read_into_cache(
                    binding, entry, key, TransactionOrigin.SYSTEM_READ
                )
                is not None
            ):
                failures = 0
                self._refresh_failures.pop(key, None)
            else:
                if (
                    not binding.endpoint.maintenance()
                ):  # an outage says nothing about this register
                    count = self._refresh_failures.get(key, 0) + 1
                    self._refresh_failures[key] = count
                    if count == REFRESH_FAILURES_CONFIRMED:
                        log.warning(
                            "Device %s does not answer %s (%d refresh reads failed)",
                            device_id,
                            entry.name,
                            count,
                        )
                if (failures := failures + 1) >= 2:
                    break
        if sent:
            log.debug(
                "Refreshed %d stale periodic value(s) on device %s (%d due)",
                sent,
                device_id,
                len(due),
            )
        return sent

    @staticmethod
    def _inventory_tower_slots(
        names: Sequence[str],
    ) -> list[tuple[str, list[tuple[int, str]]]]:
        """Group inventory metric names by tower prefix, each tower's slots in index order.

        A slot name is ``<tower_prefix>_module_sn_<index>``; anything that does not match is kept
        under its own key so an unexpected name is still read once rather than silently dropped.
        Tower order follows first appearance so the primary tower (``battery_*``) is scanned before
        the placeholder tower (``battery_placeholder_0_*``).
        """
        towers: dict[str, list[tuple[int, str]]] = {}
        order: list[str] = []
        for name in names:
            prefix, sep, suffix = name.rpartition("_module_sn_")
            try:
                index = int(suffix) if sep else -1
            except ValueError:
                index = -1
            tower = prefix if sep else name
            if tower not in towers:
                towers[tower] = []
                order.append(tower)
            towers[tower].append((index, name))
        for slots in towers.values():
            slots.sort(key=lambda item: item[0])
        return [(tower, towers[tower]) for tower in order]

    def _inventory_probe_plan(self, device_id: str, names: Sequence[str]) -> list[str]:
        """Still-unsettled slots to probe this pass, topology-aware.

        Each tower is scanned in index order; probing a tower stops after the first slot that is
        confirmed empty and ends a previously-contiguous populated run - higher slots of that tower
        are not re-tried on later passes. The placeholder (second) tower is probed at its first
        serial slot only until that slot answers; the rest of it is discovered only once a second
        tower is known to exist. A tower whose state is fully settled contributes nothing.
        """
        state = self._inventory_state.get(device_id, {})
        plan: list[str] = []
        for position, (_tower, slots) in enumerate(self._inventory_tower_slots(names)):
            run_broken = False
            for order, (_index, name) in enumerate(slots):
                if not self._catalog.exists(name):
                    continue  # a registry without this slot simply has nothing to read
                settled = state.get(name)
                if settled == _SLOT_EMPTY_SETTLED:
                    # The first confirmed-empty slot ends the tower's contiguous populated run; no
                    # need to keep probing this tower's higher slots on this or any future pass.
                    run_broken = True
                    break
                if settled == _SLOT_ANSWERED:
                    continue  # already known, kept warm from _inventory_values (no device read)
                # A second tower: prove it exists via its first serial slot before probing the rest.
                if (
                    position > 0
                    and order > 0
                    and state.get(slots[0][1]) != _SLOT_ANSWERED
                ):
                    break
                plan.append(name)
            if run_broken:
                continue
        return plan

    async def read_module_inventory(self, device_id: str, names: Sequence[str]) -> int:
        """Bounded, budget-exempt settle-once discovery read of static inventory (module serials).

        Static inventory data (battery module serial numbers) used to sit in the periodic read set,
        where an unpopulated slot answers nothing and the missing response drops the connection,
        destabilising the whole periodic loop. They are read here instead so admin's devices() can
        still derive each tower's module count from the populated slots, without ever being part of
        the connection-destroying periodic registration.

        Serials are static, so a slot is settled exactly ONCE per device lifetime: a slot that
        answers is cached (ANSWERED) and kept warm in the cache without further device I/O; a slot
        the device never answers is confirmed empty (EMPTY) through the same ``read_failed`` channel
        the refresh loop uses, after REFRESH_FAILURES_CONFIRMED failures. A settled slot is NEVER
        read again on a timer - this is what removes the recurring-re-probe connection churn. The
        scan is topology-aware (per-tower, index order, stops after the first confirmed-empty slot;
        the placeholder tower is proved by its first slot before the rest). Settled knowledge is
        dropped only by replace_devices(). Queued caller reads pre-empt the pass; after
        INVENTORY_STARVED_PASSES_BEFORE_FORCED_READ consecutive passes that sent nothing for that
        reason, each further pass sends exactly one read past a busy queue (device OK/DEGRADED and
        not in maintenance) until a pass makes progress on an idle queue, so discovery cannot be
        starved by steady caller traffic. A read the serializer rejects (queue full or queue
        timeout) never reached the device, so it counts neither as sent nor towards EMPTY.
        Returns the number of device reads actually sent (0 once every in-scope slot is settled,
        or while the device is unreachable).
        """
        binding = self._device(device_id)
        values = self._inventory_values.setdefault(device_id, {})
        # Keep already-discovered serials warm so a settled-ANSWERED slot never ages out of
        # cached_reading(); this is an in-process cache re-put only and sends no device frame.
        for name, (value, measured_at) in values.items():
            self._cache.put(
                (device_id, name),
                value,
                measured_at=measured_at,
                received_monotonic=self._clock.monotonic(),
                origin="transaction",
            )
        if binding.endpoint.maintenance() and not binding.endpoint.probe_due():
            return 0
        plan = self._inventory_probe_plan(device_id, names)
        if not plan:
            return 0  # discovery complete; the loop idles (only the warm-value re-put above runs)
        state = self._inventory_state.setdefault(device_id, {})
        starved = self._inventory_starved.get(device_id, 0)
        may_force = (
            starved >= INVENTORY_STARVED_PASSES_BEFORE_FORCED_READ
            and not binding.endpoint.maintenance()
            and self.device_status(device_id).state in (DeviceState.OK, DeviceState.DEGRADED)
        )
        sent = 0
        # A read sent on an idle queue, not via the starvation override, resets the counter.
        progressed = False
        for name in plan[:INVENTORY_MAX_READS]:
            idle = binding.serializer.queue_length() == 0
            if not idle:
                if not may_force or sent:
                    break  # caller reads go first; the next pass continues where this one stopped
                log.debug(
                    "Forcing one inventory read on device %s after %d starved pass(es)",
                    device_id,
                    starved,
                )
            entry = self._metric(name)
            key = (device_id, name)
            self._refresh_attempts[key] = self._clock.monotonic()
            try:
                value = await self._read_into_cache(
                    binding,
                    entry,
                    key,
                    TransactionOrigin.SYSTEM_READ,
                    raise_unadmitted=True,
                )
            except (QueueFullError, QueueTimeout) as exc:
                # Never reached the device: no failure counted, the slot stays unknown.
                log.debug(
                    "Inventory read of %s on device %s not admitted (%s)",
                    name,
                    device_id,
                    exc.code,
                )
                break
            sent += 1
            progressed = progressed or idle
            if value is not None:
                self._refresh_failures.pop(key, None)
                values[name] = (value[0], self._clock.now())
                state[name] = _SLOT_ANSWERED  # settled: never read again on a timer
            elif (
                not binding.endpoint.maintenance()
            ):  # an outage says nothing about this register
                count = self._refresh_failures.get(key, 0) + 1
                self._refresh_failures[key] = count
                if count >= REFRESH_FAILURES_CONFIRMED:
                    state[name] = (
                        _SLOT_EMPTY_SETTLED  # confirmed empty: never read again on a timer
                    )
                    log.debug(
                        "Device %s does not answer inventory value %s (empty slot, settled)",
                        device_id,
                        name,
                    )
        if progressed:
            self._inventory_starved.pop(device_id, None)
        elif not sent:
            self._inventory_starved[device_id] = starved + 1
        if sent:
            log.debug("Read %d inventory value(s) on device %s", sent, device_id)
        return sent

    def add_device(self, binding: DeviceBinding) -> None:
        self._devices[binding.entry.device_id] = binding
        self._by_address[(binding.entry.key.endpoint, binding.entry.network_id)] = (
            binding.entry.device_id
        )

    @contextlib.asynccontextmanager
    async def restore_barrier(self, device_id: str) -> AsyncIterator[None]:
        """Hold off caller writes to ``device_id`` while a battery restore runs (lowered on any exit)."""
        binding = self._devices.get(device_id)
        if binding is None:
            yield
            return
        await binding.serializer.raise_barrier(binding.entry.key)
        try:
            yield
        finally:
            binding.serializer.lower_barrier(binding.entry.key)

    def begin_shutdown_restore(self) -> None:
        """From now on system-write readbacks use the short shutdown bound."""
        self._shutdown_restore = True

    def device_bindings(self) -> list[DeviceBinding]:
        return list(self._devices.values())

    def replace_devices(self, bindings: list[DeviceBinding]) -> None:
        """Swap the whole device/address map for a freshly built graph (live device-list reload)."""
        # A device_id that is gone, or kept but re-addressed to a different endpoint/network, must
        # not carry the OLD hardware's cached register values forward: a later read would otherwise
        # serve a stale value for a device that now answers at that id (or no longer exists). Compute
        # the affected ids before the map is cleared, then drop their value-cache entries below. A
        # device whose key is unchanged keeps its cache, like its serializer and slave locks.
        new_keys = {binding.entry.device_id: binding.entry.key for binding in bindings}
        stale_ids = [
            device_id
            for device_id, binding in self._devices.items()
            if new_keys.get(device_id) != binding.entry.key
        ]
        self._devices.clear()
        self._by_address.clear()
        # These caches are keyed by the logical device_id, which an operator may keep while changing
        # host/port/network_id. Without clearing them a re-addressed device would inherit the old
        # hardware's discovery topology (up to the slave-cache TTL) and its refresh-failure history.
        # The per-object write locks and the per-device slave locks are deliberately NOT cleared: an
        # in-flight write or discovery coroutine may still hold one, and dropping it would remove the
        # serialization that protects the device during the swap.
        self._slave_cache.clear()
        self._refresh_attempts.clear()
        self._refresh_failures.clear()
        # The module-serial inventory settle cache (which slots answered, which are confirmed empty,
        # and the discovered serials) is device-keyed too, so a re-addressed device re-discovers its
        # own towers instead of inheriting the old hardware's inventory topology.
        self._inventory_state.clear()
        self._inventory_values.clear()
        self._inventory_starved.clear()
        self.module_topology_state.clear()
        # The value cache is keyed by (device_id, metric name). The ValueStore port exposes only a
        # per-key invalidate, so drop every catalog metric for each gone/re-addressed device.
        for device_id in stale_ids:
            for entry in self._catalog.entries():
                self._cache.invalidate((device_id, entry.name))
        for binding in bindings:
            self.add_device(binding)

    def handler(self, endpoint: TransportEndpoint):
        """Transaction handler for the endpoint's AccessSerializer (retry rules per request kind)."""

        async def run(request: TransactionRequest) -> TransactionResult:
            # Every transaction passes here - caller reads and writes, heartbeat and periodic alike -
            # so the histogram of Requirement 20.6 also covers an otherwise idle system. Cache hits
            # short-circuit inside the serializer and never reach this handler, so they stay out.
            binding = self._binding_for(request.device_key)
            started = self._clock.monotonic()
            result = await execute_with_retry(
                endpoint, request, self._retry, self._clock
            )
            if binding is not None:
                binding.durations.observe(self._clock.monotonic() - started)
                if result.error is not None:
                    binding.errors += 1
            return result

        return run

    def _binding_for(self, device_key: DeviceKey) -> DeviceBinding | None:
        """Device behind a transaction request; unknown addresses are not counted anywhere."""
        device_id = self._by_address.get((device_key.endpoint, device_key.network_id))
        return None if device_id is None else self._devices.get(device_id)

    def cache_hit(self, request: TransactionRequest) -> bool:
        """Serializer hook: re-check the cache right before the hand-over to the send gate."""
        if request.cache_key is None:
            return False
        entry = self._cache.get(request.cache_key)
        return (
            entry is not None
            and self._classify(request.cache_key, entry) is CacheFreshness.FRESH
        )

    def value_sink(
        self, endpoint_key: EndpointKey
    ) -> Callable[[Frame, FrameKind], None]:
        """Endpoint callback: periodic and pushed values go into the cache; transaction replies are read-path only."""

        def sink(frame: Frame, kind: FrameKind) -> None:
            if kind is FrameKind.PERIODIC_VALUE:
                origin: Origin = "periodic"
            elif kind is FrameKind.UNSOLICITED_VALUE:
                origin = "push"
            else:
                return  # a write acknowledgement must never populate the cache (Requirement 9.13)
            device_id = self._by_address.get((endpoint_key, frame.plant_address))
            if device_id is None:
                return
            entry = self._catalog.entry_by_object_id(frame.object_id)
            if entry is None or entry.is_compound:
                if origin == "push":
                    self._unknown_objects[device_id] = self._unknown_objects.get(device_id, 0) + 1
                return
            try:
                value = self._decode(entry, frame.payload)
            except DeviceApiError:
                log.debug(
                    "Dropped undecodable periodic value for metric %s", entry.name
                )
                return
            measured_at = self._clock.now()
            self._cache.put(
                (device_id, entry.name),
                value,
                measured_at=measured_at,
                received_monotonic=self._clock.monotonic(),
                origin=origin,
            )
            # Passive, non-blocking fan-out AFTER the cache update: an observer failure must never
            # stop the cache from being filled nor damage the connection (Requirement: fail-safe).
            sink_observer = self._sample_sink
            if sink_observer is not None:
                try:
                    sink_observer.sample(device_id, entry.name, value, measured_at)
                except Exception:
                    log.debug(
                        "Metric sample observer failed for %s",
                        entry.name,
                        exc_info=True,
                    )

        return sink

    def _device(self, device_id: str) -> DeviceBinding:
        binding = self._devices.get(device_id)
        if binding is None:
            raise UnknownDevice(device_id=device_id)
        return binding

    def _metric(self, name: str) -> RegistryEntry:
        if not self._catalog.exists(name):
            raise UnknownMetric(name=name)
        return self._catalog.object_entry(name)

    def _classify(self, key: tuple[str, str], entry: CacheEntry) -> CacheFreshness:
        return self._cache.classify(key, entry, now_monotonic=self._clock.monotonic())

    def _decode(self, entry: RegistryEntry, payload: bytes) -> ScalarValue:
        value = decode_value(
            entry.data_type,
            payload,
            byte_width=entry.byte_width,
            encoding=self._encoding,
        )
        if isinstance(value, float) and not math.isfinite(value):
            raise ProtocolError("invalid_float", name=entry.name)
        if entry.scale != 1.0 and isinstance(value, float):
            value *= entry.scale
        return value

    def refund_budget(self, device_id: str, reservation: BudgetHandle | None) -> None:
        """Release every unit a request-local reservation still holds; a no-op once it is spent."""
        self._device(device_id)  # validates device_id the same way reserve_budget does
        if reservation is not None:
            reservation.release()

    def reserve_budget(self, device_id: str, count: int = 1) -> BudgetHandle | None:
        """Reserve a request-local batch of ``count`` units; raises BudgetExhausted.

        The returned handle belongs to the caller alone: pass it to this batch's ``read_metric``
        calls and to ``refund_budget`` when done. It is never shared across requests, so one
        request's refund can never consume units reserved by another (Requirement 6.10 to 6.12).
        """
        return self._device(device_id).serializer.reserve_budget(count)

    def _reading(
        self,
        entry: RegistryEntry,
        value: ScalarValue,
        *,
        measured_at: datetime,
        age: float,
        source: str,
        stale: bool,
        reason: StaleReason | None = None,
        freshness: str | None = None,
    ) -> MetricReading:
        label = (
            entry.enum_labels.get(value)
            if isinstance(value, int) and not isinstance(value, bool)
            else None
        )
        return MetricReading(
            entry.name,
            value,
            entry.unit,
            measured_at,
            age,
            source,  # type: ignore[arg-type]
            stale,
            reason,
            freshness,  # type: ignore[arg-type]
            label,
        )

    def _from_cache(
        self,
        entry: RegistryEntry,
        key: tuple[str, str],
        cached: CacheEntry,
        reason: StaleReason | None,
        freshness: str | None,
    ) -> MetricReading:
        age = age_seconds(cached, self._clock.monotonic())
        stale = self._classify(key, cached) is not CacheFreshness.FRESH
        return self._reading(
            entry,
            cached.value,
            measured_at=cached.measured_at,
            age=age,
            source="cache",
            stale=stale,
            reason=reason,
            freshness=freshness,
        )

    def cached_metric(self, device_id: str, name: str) -> MetricReading | None:
        """Return only a currently fresh cache value, without ever touching the transport.

        This is intentionally stricter than read_metric(fresh=False): that method may start a
        transaction on a cache miss or stale entry. Diagnostic/UI surfaces that must be harmless
        on page load use this method instead.
        """
        self._device(device_id)  # validate the device id without performing I/O
        entry = self._metric(name)
        key = (device_id, name)
        cached = self._cache.get(key)
        if cached is None or self._classify(key, cached) is not CacheFreshness.FRESH:
            return None
        return self._from_cache(entry, key, cached, None, None)

    async def read_metric(
        self,
        device_id: str,
        name: str,
        *,
        fresh: bool,
        charge: BudgetHandle | None = None,
    ) -> MetricReading:
        """``charge``: this request's own reservation (from ``reserve_budget``) for a prepaid batch read.

        ``None`` means pay-as-you-go: one unit is reserved here and charged to the caller directly.
        A prepaid ``charge`` that is already exhausted fails closed with ``BudgetExhausted`` instead
        of letting the transaction through unbudgeted.
        """
        binding = self._device(device_id)
        entry = self._metric(name)
        key = (device_id, name)
        if self._inbound:
            return self._read_cached_only(binding, entry, key)
        if not fresh:
            cached = self._cache.get(key)
            if (
                cached is not None
                and self._classify(key, cached) is CacheFreshness.FRESH
            ):
                binding.cache_hits += 1
                return self._from_cache(entry, key, cached, None, None)
        binding.cache_misses += 1
        unit: BudgetHandle | None = None
        try:
            if (
                fresh
                and self._fresh_mode is FreshPeriodicMode.REJECT
                and self._is_periodic(binding, entry)
            ):
                raise FreshNotAvailable(
                    name=name
                )  # nothing taken from charge yet; the caller still owns it
            if fresh:
                if charge is not None:
                    unit = charge.take(1)
                    if not len(unit):
                        raise BudgetExhausted()  # fail closed: never run an unbudgeted transaction
                return await self._transact(
                    binding, entry, key, fresh=True, charge=unit, pay=charge is None
                )
            # Only the caller that starts the flight pays; joiners ride on it for free.
            if not self._flight.inflight(key):
                unit = binding.serializer.reserve_budget(1)
            return await self._flight.run(
                key,
                lambda: self._transact(binding, entry, key, fresh=False, charge=unit),
            )
        except DeviceApiError as exc:
            reason = stale_reason_for(exc)
            cached = self._cache.get(key)
            if (
                reason is None
                or cached is None
                or self._classify(key, cached) is CacheFreshness.EXPIRED
            ):
                raise
            return self._from_cache(
                entry, key, cached, reason, "cached" if fresh else None
            )

    def _read_cached_only(
        self, binding: DeviceBinding, entry: RegistryEntry, key: tuple[str, str]
    ) -> MetricReading:
        """Inbound mode answers reads from pushed values only; nothing is sent to the inverter."""
        cached = self._cache.get(key)
        if cached is None or self._classify(key, cached) is CacheFreshness.EXPIRED:
            binding.cache_misses += 1
            raise InboundSendRefused(name=entry.name)
        binding.cache_hits += 1
        return self._from_cache(entry, key, cached, None, None)

    async def read_system(self, device_id: str, name: str) -> MetricReading:
        """Uncached, budget-exempt read that preserves the concrete device error (REQ-084)."""
        binding = self._device(device_id)
        entry = self._metric(name)
        key = (device_id, name)
        request = self._read_request(
            binding, entry, TransactionOrigin.SYSTEM_READ, None
        )
        result = await binding.serializer.submit(request)
        if result.error is not None:
            raise result.error
        if result.frame is None:
            raise DeviceApiError("device_unreachable", name=name)
        value = self._decode(entry, result.frame.payload)
        now = self._clock.now()
        self._cache.put(
            key,
            value,
            measured_at=now,
            received_monotonic=self._clock.monotonic(),
            origin="transaction",
        )
        return self._reading(
            entry,
            value,
            measured_at=now,
            age=0.0,
            source="device",
            stale=False,
            freshness="observed",
        )

    @staticmethod
    def _is_periodic(binding: DeviceBinding, entry: RegistryEntry) -> bool:
        periodic = binding.periodic
        return periodic is not None and periodic.is_registered(entry.object_id)

    def _read_request(
        self,
        binding: DeviceBinding,
        entry: RegistryEntry,
        origin: TransactionOrigin,
        key: tuple[str, str] | None,
    ) -> TransactionRequest:
        frame = make_frame(binding.entry.network_id, Command.READ, entry.object_id)
        return TransactionRequest(
            binding.entry.key,
            frame,
            origin,
            "read",
            self._clock.now(),
            cache_key=key,
            recheck_cache=key is not None,
            idempotent=True,
        )

    async def _transact(
        self,
        binding: DeviceBinding,
        entry: RegistryEntry,
        key: tuple[str, str],
        *,
        fresh: bool,
        charge: BudgetHandle | None = None,
        pay: bool = False,
    ) -> MetricReading:
        """``charge``: unit reserved by the caller; ``pay``: reserve here, after the maintenance check."""
        extra: BudgetHandle | None = None
        try:
            if binding.endpoint.maintenance() and not binding.endpoint.probe_due():
                raise DeviceMaintenance()
            if pay:
                charge = binding.serializer.reserve_budget(1)
            request = self._read_request(
                binding, entry, TransactionOrigin.CALLER, None if fresh else key
            )
            request.charge = charge
            result = await binding.serializer.submit(
                request
            )  # duration and errors: see handler()
            if result.skipped_by_cache:  # the serializer already gave the unit back
                cached = self._cache.get(key)
                if cached is not None:
                    return self._from_cache(entry, key, cached, None, None)
                # The entry was invalidated meanwhile: the real read is charged one unit of its own.
                extra = binding.serializer.reserve_budget(1)
                request = self._read_request(
                    binding, entry, TransactionOrigin.CALLER, None
                )
                request.charge = extra
                result = await binding.serializer.submit(request)
        finally:
            for handle in (charge, extra):
                if handle is not None:
                    handle.release()
        if result.error is not None:
            raise result.error  # already counted in handler()
        if result.frame is None:
            # A read without a response and without an error: only the read path can judge this a
            # failure, because a committed write legitimately returns no frame (Requirement 9.6).
            binding.errors += 1
            raise DeviceApiError()
        value = self._decode(entry, result.frame.payload)
        now = self._clock.now()
        self._cache.put(
            key,
            value,
            measured_at=now,
            received_monotonic=self._clock.monotonic(),
            origin="transaction",
        )
        return self._reading(
            entry,
            value,
            measured_at=now,
            age=0.0,
            source="device",
            stale=False,
            freshness="observed" if fresh else None,
        )

    async def _read_into_cache(
        self,
        binding: DeviceBinding,
        entry: RegistryEntry,
        key: tuple[str, str],
        origin: TransactionOrigin,
        charge: BudgetHandle | None = None,
        *,
        total_timeout_seconds: float | None = None,
        raise_unadmitted: bool = False,
    ) -> tuple[ScalarValue, bytes] | None:
        """One uncached read whose result alone repopulates the cache (Requirement 9.13); None on failure.

        With ``raise_unadmitted`` a QueueFullError/QueueTimeout (the request never reached the
        device) propagates instead of looking like a device non-response.
        """
        try:
            request = self._read_request(binding, entry, origin, None)
            request.charge = charge
            request.read_total_timeout_seconds = total_timeout_seconds
            result = await binding.serializer.submit(request)
            if result.error is not None or result.frame is None:
                return None
            value = self._decode(entry, result.frame.payload)
        except (QueueFullError, QueueTimeout):
            if raise_unadmitted:
                raise
            return None
        except DeviceApiError:
            return None
        self._cache.put(
            key,
            value,
            measured_at=self._clock.now(),
            received_monotonic=self._clock.monotonic(),
            origin="transaction",
        )
        return value, result.frame.payload

    def _encode(self, entry: RegistryEntry, value: ScalarValue) -> bytes:
        try:
            # A JSON body of 80 parses to int, 80.0 to float; both name the same physical value, so
            # both have to be divided by the scale. bool is an int subclass and is never a scaled
            # number, so it must stay out of the division.
            if (
                entry.scale != 1.0
                and isinstance(value, int | float)
                and not isinstance(value, bool)
            ):
                value = value / entry.scale
            payload = encode_value(
                entry.data_type,
                value,
                byte_width=entry.byte_width,
                encoding=self._encoding,
            )
            if (
                len(payload) > 65527
            ):  # largest LONG WRITE payload including a plant address
                raise WriteRejected("value_out_of_range")
            return payload
        except OverflowError:
            raise WriteRejected("value_out_of_range") from None
        except (ValueError, TypeError):
            raise WriteRejected("value_type_mismatch") from None

    async def _write(
        self,
        binding: DeviceBinding,
        entry: RegistryEntry,
        key: tuple[str, str],
        payload: bytes,
        *,
        system: bool = False,
    ) -> tuple[TransactionResult, tuple[ScalarValue, bytes] | None]:
        """Send the write, drop the cache entry and read back; raises only before anything was sent.

        Write and readback run under one per-object lock so a concurrent write cannot slip between them.
        """
        lock = self._write_locks.setdefault(
            (binding.entry.device_id, entry.object_id), asyncio.Lock()
        )
        async with lock:
            return await self._write_locked(binding, entry, key, payload, system=system)

    async def _write_locked(
        self,
        binding: DeviceBinding,
        entry: RegistryEntry,
        key: tuple[str, str],
        payload: bytes,
        *,
        system: bool = False,
    ) -> tuple[TransactionResult, tuple[ScalarValue, bytes] | None]:
        if binding.endpoint.maintenance():
            raise DeviceMaintenance()
        # System writes (dispatch/restore) are budget-exempt so a drained budget cannot block a restore.
        origin = TransactionOrigin.SYSTEM_WRITE if system else TransactionOrigin.CALLER
        charge = (
            None if system else binding.serializer.reserve_budget(2)
        )  # all or nothing (Requirement 6.10)
        write_charge = charge.take(1) if charge is not None else None
        request = TransactionRequest(
            binding.entry.key,
            make_frame(
                binding.entry.network_id, Command.WRITE, entry.object_id, payload
            ),
            origin,
            "write",
            self._clock.now(),
            idempotent=entry.idempotent_write,
            is_action=entry.is_action,
            charge=write_charge,
        )
        try:
            try:
                result = await binding.serializer.submit(request)
            finally:
                self._cache.invalidate(
                    key
                )  # also when the outcome is unclear (Requirement 9.12)
            if not result.ok and not result.committed:
                raise result.error or DeviceApiError()  # nothing left the send path: final and safe
            # Only during the shutdown restore is the readback bounded tightly: it runs against the
            # work deadline. In normal operation a lost frame must not fail a dispatch step.
            readback_timeout = (
                SYSTEM_READBACK_TIMEOUT_SECONDS
                if system and self._shutdown_restore
                else None
            )
            return result, await self._read_into_cache(
                binding,
                entry,
                key,
                origin,
                charge,
                total_timeout_seconds=readback_timeout,
            )
        finally:
            for handle in (write_charge, charge):
                if handle is not None:
                    handle.release()  # no-op for whatever started

    def _written_value(self, entry: RegistryEntry, payload: bytes) -> ScalarValue:
        """Decode what was sent, so a float32-rounded or non-canonical bool readback compares as equal."""
        value = decode_value(
            entry.data_type,
            payload,
            byte_width=entry.byte_width,
            encoding=self._encoding,
        )
        if entry.scale != 1.0 and isinstance(value, float):
            value *= entry.scale
        return value

    async def write_metric(
        self, device_id: str, name: str, value: ScalarValue, *, system: bool = False
    ) -> WriteOutcome:
        binding = self._device(device_id)
        entry = self._metric(name)
        if self._inbound:
            raise InboundSendRefused(name=name)
        self._allowlist.check(
            name, value, action=False
        )  # before the serializer is touched
        payload = self._encode(entry, value)
        log.info("Write requested: device=%s metric=%s", device_id, name)
        result, readback = await self._write(
            binding, entry, (device_id, name), payload, system=system
        )
        read_value = readback[0] if readback else None
        matches = readback is not None and (
            read_value == value
            if entry.data_type is DataType.STRING
            else read_value == self._written_value(entry, payload)
        )
        if not matches:
            raise WriteOutcomeUnknown(name=name, readback_value=read_value)
        return WriteOutcome(
            name, value, read_value, True, not result.ok, self._clock.now()
        )

    async def trigger_action(
        self, device_id: str, name: str, value: ScalarValue
    ) -> ActionOutcome:
        binding = self._device(device_id)
        entry = self._metric(name)
        if self._inbound:
            raise InboundSendRefused(name=name)
        self._allowlist.check(name, value, action=True)
        payload = self._encode(entry, value)
        log.warning(
            "Action requested: device=%s object=0x%08X", device_id, entry.object_id
        )
        try:
            result, readback = await self._write(
                binding, entry, (device_id, name), payload
            )
        except DeviceApiError as exc:
            log.warning(
                "Action not sent: device=%s object=0x%08X error=%s",
                device_id,
                entry.object_id,
                exc.code,
            )
            raise
        read_value = readback[0] if readback else None
        log.warning(
            "Action finished: device=%s object=0x%08X acknowledged=%s readback_ok=%s",
            device_id,
            entry.object_id,
            result.ok,
            readback is not None,
        )
        # The device never answers WRITE and may reset the action value itself, so a readback of any
        # value proves only that the device is alive (Requirement 9.14); no readback means unknown.
        if readback is None:
            raise ActionOutcomeUnknown(name=name, readback_value=read_value)
        return ActionOutcome(name, value, read_value, self._clock.now())

    async def read_inverter_name(self, device_id: str) -> str:
        """Read the device's own name through its existing serialized connection."""
        return await self._read_string_object(device_id, _INVERTER_NAME_OBJECT_ID)

    async def read_inverter_serial(self, device_id: str) -> str:
        """Read the device's serial number through its existing serialized connection."""
        return await self._read_string_object(device_id, _INVERTER_SERIAL_OBJECT_ID)

    async def _read_string_object(self, device_id: str, object_id: int) -> str:
        binding = self._device(device_id)
        request = TransactionRequest(
            binding.entry.key,
            make_frame(binding.entry.network_id, Command.READ, object_id),
            TransactionOrigin.HEARTBEAT,
            "read",
            self._clock.now(),
            idempotent=True,
        )
        result = await binding.serializer.submit(request)
        if result.error is not None:
            raise result.error
        if result.frame is None:
            raise DeviceUnreachable()
        return decode_string(result.frame.payload, self._encoding)[0]

    async def history_identity(self, device_id: str) -> str:
        """Serial number that identifies the device for the history ledger (one read per session)."""
        serial = await self.read_inverter_serial(device_id)
        self.set_reported_serial(device_id, serial)
        return serial

    def history_idle(self, device_id: str) -> bool:
        """True while no other request waits in the device's queue."""
        return self._device(device_id).serializer.queue_length() == 0

    def history_attachment(self, device_id: str) -> int | None:
        """Connection epoch the history sync may query through now; None without a usable session.

        Inbound mode needs an attached session; this never dials.
        """
        binding = self._device(device_id)
        if self._inbound:
            usable = binding.endpoint.has_session
        else:
            usable = self.device_status(device_id).state in (
                DeviceState.OK,
                DeviceState.DEGRADED,
            )
        return binding.endpoint.connection_epoch if usable else None

    def _trace_history_query(self, device_id: str, name: str, object_id: int) -> None:
        """Rate-limited DEBUG record of an outgoing compound-history query (no payload).

        This is the only code path that sends a logger query, so a logger frame in the receive log
        with no matching line here was not requested by this application.
        """
        if not log.isEnabledFor(logging.DEBUG):
            return
        now = self._clock.monotonic()
        key = (device_id, name)
        last = self._history_trace_last.get(key)
        if last is not None and now - last < _HISTORY_TRACE_INTERVAL_SECONDS:
            return
        self._history_trace_last[key] = now
        log.debug(
            "Outgoing history query: origin=%s command=0x%02x object_id=0x%08x metric=%s device=%s",
            TransactionOrigin.SYSTEM_READ.name,
            Command.WRITE,
            object_id,
            name,
            device_id,
        )

    async def query_history_series(
        self, device_id: str, name: str, before: datetime
    ) -> tuple[TimeSeriesPoint, ...]:
        """Read-only history query of a logger object through the device's own serializer.

        The wire form is a WRITE frame carrying a timestamp, but it stores nothing on the device.
        It is therefore classified as a read: no write gate, allowlist, barrier or write retry rule
        applies, and it is budget-exempt SYSTEM_READ work queued behind other FIFO requests.
        """
        binding = self._device(device_id)
        entry = self._catalog.object_entry(name)
        if entry.response_type is not DataType.TIMESERIES:
            raise UnknownMetric(name=name)
        if binding.endpoint.maintenance():
            raise DeviceMaintenance()
        query = int(before.timestamp())
        try:
            payload = encode_value(entry.data_type, query)
        except (OverflowError, ValueError):
            raise ProtocolError("timeseries_query_out_of_range", name=name) from None
        self._trace_history_query(device_id, name, entry.object_id)
        request = TransactionRequest(
            binding.entry.key,
            make_frame(
                binding.entry.network_id, Command.WRITE, entry.object_id, payload
            ),
            TransactionOrigin.SYSTEM_READ,
            "read",
            self._clock.now(),
            idempotent=True,
        )
        result = await binding.serializer.submit(request)
        if result.error is not None:
            raise result.error
        if result.frame is None:
            raise DeviceUnreachable()
        return decode_timeseries(result.frame.payload, expected_query=query)

    def heartbeat_read(self, device_id: str) -> Callable[[], Awaitable[bool]]:
        """Callable for ``Heartbeat``: one budget-exempt read of the heartbeat metric."""
        binding = self._device(device_id)
        entry = self._metric(self._heartbeat_metric)
        key = (device_id, entry.name)

        async def read() -> bool:
            if binding.endpoint.maintenance() and not binding.endpoint.probe_due():
                return False
            if (
                await self._read_into_cache(
                    binding, entry, key, TransactionOrigin.HEARTBEAT
                )
                is None
            ):
                return False
            binding.last_heartbeat_at = self._clock.now()
            return True

        return read

    def set_reported_name(self, device_id: str, name: str) -> None:
        """Record the device's own name, read once at startup via ``read_inverter_name``."""
        self._device(device_id).reported_name = name

    def reported_name(self, device_id: str) -> str | None:
        return self._device(device_id).reported_name

    def set_reported_serial(self, device_id: str, serial: str) -> None:
        """Record the device's serial number, read once at startup via ``read_inverter_serial``."""
        self._device(device_id).reported_serial = serial

    def reported_serial(self, device_id: str) -> str | None:
        return self._device(device_id).reported_serial

    def set_allowlist(self, allowlist: Allowlist) -> None:
        self._allowlist = allowlist

    def unknown_objects(self, device_id: str) -> int:
        """Pushed values dropped for an unknown or compound object id (inbound mode)."""
        return self._unknown_objects.get(device_id, 0)

    def set_sample_sink(self, sink: MetricSampleSink | None) -> None:
        """Install (or clear) the passive observer the periodic value_sink notifies after the cache."""
        self._sample_sink = sink

    def cached_reading(
        self, device_id: str, name: str
    ) -> tuple[ScalarValue, CacheFreshness] | None:
        """Cached value with its freshness; None when absent or expired."""
        sample = self.cached_sample(device_id, name)
        return None if sample is None else (sample[0], sample[2])

    def cached_sample(
        self, device_id: str, name: str
    ) -> tuple[ScalarValue, float, CacheFreshness] | None:
        """Cached value, its age and its freshness; None when the entry is absent or expired.

        Reads the cache only and never queues a device transaction.
        """
        key = (device_id, name)
        cached = self._cache.get(key)
        if cached is None:
            return None
        freshness = self._classify(key, cached)
        if freshness is CacheFreshness.EXPIRED:
            return None
        return cached.value, age_seconds(cached, self._clock.monotonic()), freshness

    def cached_entry(
        self, device_id: str, name: str
    ) -> tuple[CacheEntry, CacheFreshness] | None:
        """The unexpired cache entry with its original measurement time; cache only, no transaction."""
        key = (device_id, name)
        cached = self._cache.get(key)
        if cached is None:
            return None
        freshness = self._classify(key, cached)
        if freshness is CacheFreshness.EXPIRED:
            return None
        return cached, freshness

    def device_status(self, device_id: str) -> DeviceStatus:
        binding = self._device(device_id)
        counters = binding.endpoint.counters_for(binding.entry.key)
        heartbeat = binding.heartbeat
        failures = heartbeat.consecutive_failures if heartbeat else 0
        inbound_alive = False
        if binding.endpoint.maintenance():
            state = DeviceState.MAINTENANCE
        elif self._inbound:
            # No heartbeat read exists in inbound mode: liveness is the age of the last received frame.
            last_frame = binding.endpoint.counters.last_frame_at
            if last_frame is None:
                state = DeviceState.STARTING
            elif (self._clock.now() - last_frame).total_seconds() > self._inbound_liveness:
                state = DeviceState.UNREACHABLE
            else:
                state = DeviceState.OK
                inbound_alive = True
        elif heartbeat is None or (heartbeat.liveness_source is None and failures == 0):
            state = DeviceState.STARTING
        elif heartbeat.unreachable:
            state = DeviceState.UNREACHABLE
        elif failures > 0:
            state = DeviceState.DEGRADED
        else:
            state = DeviceState.OK
        endpoint_counters = binding.endpoint.counters
        foreign = (
            endpoint_counters.unexpected_in_window(
                self._clock.monotonic(), self._foreign_window
            )
            >= self._foreign_threshold
        )
        source = heartbeat.liveness_source if heartbeat else None
        if self._inbound:
            failures = 0
            source = LivenessSource.PERIODIC if inbound_alive else None
        return DeviceStatus(
            device_id,
            state,
            counters.last_success_at,
            binding.last_heartbeat_at,
            failures,
            binding.serializer.queue_length(),
            foreign,
            source.value if source else None,  # type: ignore[arg-type]
            counters.transactions,
            counters.failures,
            binding.cache_hits,
            binding.cache_misses,
            None if binding.periodic is None else binding.periodic.live,
            0 if binding.periodic is None else binding.periodic.consecutive_failures,
        )

    def objects(self) -> list[RegistryEntry]:
        return list(self._catalog.entries())

    def transports(self) -> list[TransportInfo]:
        groups: dict[str, list[DeviceBinding]] = {}
        for binding in self._devices.values():
            groups.setdefault(binding.endpoint.endpoint_id, []).append(binding)
        result = []
        for endpoint_id, bindings in groups.items():
            endpoint = bindings[0].endpoint
            status, entry = endpoint.status(), bindings[0].entry
            result.append(
                TransportInfo(
                    endpoint_id,
                    entry.host,
                    entry.port,
                    tuple(b.entry.device_id for b in bindings),
                    tuple(
                        b.entry.network_id
                        for b in bindings
                        if b.entry.network_id is not None
                    ),
                    status.counters.discarded_bytes,
                    status.counters.crc_errors,
                    status.counters.framing_errors,
                    status.connection_epoch,
                    status.counters.unexpected_frames,
                    status.lock_reason is not None,
                    status.lock_reason,
                    status.counters.last_frame_at,
                    {
                        b.entry.device_id: b.periodic.registrations if b.periodic else 0
                        for b in bindings
                    },
                    {
                        b.entry.device_id: bool(b.periodic and b.periodic.available)
                        for b in bindings
                    },
                    {
                        b.entry.device_id: (
                            b.periodic.consecutive_failures if b.periodic else 0
                        )
                        for b in bindings
                    },
                    {
                        b.entry.device_id: (
                            b.periodic.last_failure if b.periodic else None
                        )
                        for b in bindings
                    },
                )
            )
        return result

    async def discover_slaves(self, device_id: str) -> SlaveDiscovery:
        binding = self._device(device_id)
        async with self._slave_locks.setdefault(device_id, asyncio.Lock()):
            cached = self._slave_cache.get(device_id)
            if cached is not None and self._clock.monotonic() < cached[0]:
                return cached[1]
            result = await self._collect_slaves(binding)
            if result.complete and self._slave_ttl > 0:
                self._slave_cache[device_id] = (
                    self._clock.monotonic() + self._slave_ttl,
                    result,
                )
            return result

    async def _collect_slaves(self, binding: DeviceBinding) -> SlaveDiscovery:
        entry = next((e for e in self._catalog.entries() if e.struct is not None), None)
        if (
            entry is None
        ):  # rejected at startup already; a mapped error beats a bare StopIteration
            raise ConfigError(
                "invalid_object_registry",
                detail="the slave_data registry object is missing",
            )
        found: dict[int, SlaveData] = {}
        stable = 0
        for _ in range(self._slave_max):
            try:
                if binding.endpoint.maintenance() and not binding.endpoint.probe_due():
                    raise DeviceMaintenance()
                charge = binding.serializer.reserve_budget(1)
                request = self._read_request(
                    binding, entry, TransactionOrigin.CALLER, None
                )
                request.charge = charge
                try:
                    result = await binding.serializer.submit(request)
                finally:
                    if charge is not None:
                        charge.release()
                if result.error is not None:
                    raise result.error
                if result.frame is None:
                    raise DeviceApiError()
                data = decode_slave_data(result.frame.payload, encoding=self._encoding)
            except DeviceApiError as exc:
                return SlaveDiscovery(tuple(found.values()), False, exc.code)
            stable = 0 if data.network_id not in found else stable + 1
            found.setdefault(data.network_id, data)
            if stable >= self._slave_stable or len(found) >= MAX_SLAVES:
                break
        # Requirement 18.10 ends the reads at the latest after the configured maximum, and 18.12
        # reserves complete=false for a read that *failed*; reaching the limit is an error-free end
        # and therefore complete=true per Requirement 18.13.
        return SlaveDiscovery(tuple(found.values()), True)
