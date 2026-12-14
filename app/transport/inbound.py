#!/usr/bin/env python3
#
# app/transport/inbound.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Inbound listener and session registry: the inverter dials in, newest session wins."""

import asyncio
import contextlib
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from ipaddress import (
    IPv4Network,
    IPv6Address,
    IPv6Network,
    ip_address,
)

from app.clock import Clock
from app.errors import ConfigError, DeviceApiError
from app.transport.endpoint import TransportEndpoint

log = logging.getLogger(__name__)

_REJECT_LOG_INTERVAL_SECONDS = 60.0


class AcceptResult(StrEnum):
    """Label values of the metric ``rct_inbound_sessions_total``."""

    ACCEPTED = "accepted"
    REJECTED_PEER = "rejected_peer"
    REJECTED_LIMIT = "rejected_limit"
    REPLACED = "replaced"
    IDLE_TIMEOUT = "idle_timeout"
    REJECTED_NO_TSDB = "rejected_no_tsdb"


def normalize_host(host: str) -> str | None:
    """Canonical text of an IP address (IPv4-mapped IPv6 unmapped), None if it is none."""
    try:
        address = ip_address(host.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return str(address)


def shorten_peer(host: str) -> str:
    """Peer without its last host part (``a.b.c.x``); safe for logs, status and capture."""
    normalized = normalize_host(host)
    if normalized is None:
        return "unknown"
    address = ip_address(normalized)
    if isinstance(address, IPv6Address):
        groups = address.exploded.split(":")
        return ":".join([*groups[:-1], "x"])
    return ".".join([*normalized.split(".")[:-1], "x"])


def inbound_targets(
    device_endpoints: Iterable[tuple[object, TransportEndpoint]],
) -> dict[str, TransportEndpoint]:
    """Peer IP -> endpoint from the ``(DeviceEntry, endpoint)`` pairs of a device graph."""
    targets: dict[str, TransportEndpoint] = {}
    for entry, endpoint in device_endpoints:
        host = normalize_host(getattr(entry, "host", ""))
        if host is not None:
            targets.setdefault(host, endpoint)
    return targets


@dataclass(frozen=True, slots=True)
class SessionInfo:
    endpoint_id: str
    peer: str  # shortened
    connected_at: datetime | None
    epoch: int


class SessionRegistry:
    """Maps peer IPs to inbound endpoints and enforces the allowlist and session limit."""

    def __init__(
        self,
        allowed_peers: Sequence[IPv4Network | IPv6Network],
        targets: Mapping[str, TransportEndpoint],
        clock: Clock,
        *,
        max_sessions: int = 4,
        admit: Callable[[], bool] | None = None,
    ) -> None:
        self._admit = admit
        self._allowed = tuple(allowed_peers)
        self._targets: dict[str, TransportEndpoint] = dict(targets)
        self._clock = clock
        self._max_sessions = max_sessions
        self._connected_at: dict[int, datetime] = {}
        self._last_reject_log: dict[AcceptResult, float] = {}
        self._suppressed: Counter[AcceptResult] = Counter()
        self.counters: Counter[AcceptResult] = Counter()

    def replace_targets(self, targets: Mapping[str, TransportEndpoint]) -> None:
        """Re-point the peer mapping after a device list change; sessions are not touched."""
        self._targets = dict(targets)
        self._connected_at = {
            key: value
            for key, value in self._connected_at.items()
            if any(id(endpoint) == key for endpoint in self._targets.values())
        }

    @property
    def session_limit(self) -> int:
        return min(self._max_sessions, len(self._distinct_endpoints()))

    def _distinct_endpoints(self) -> list[TransportEndpoint]:
        return list({id(e): e for e in self._targets.values()}.values())

    def active_sessions(self) -> int:
        return sum(1 for endpoint in self._distinct_endpoints() if endpoint.has_session)

    def sessions(self) -> list[SessionInfo]:
        result: list[SessionInfo] = []
        for endpoint in self._distinct_endpoints():
            if not endpoint.has_session or endpoint.peer is None:
                continue
            result.append(
                SessionInfo(
                    endpoint.endpoint_id,
                    shorten_peer(endpoint.peer),
                    self._connected_at.get(id(endpoint)),
                    endpoint.connection_epoch,
                )
            )
        return result

    def _reject(self, result: AcceptResult, peer: str) -> None:
        self.counters[result] += 1
        now = self._clock.monotonic()
        last = self._last_reject_log.get(result)
        if last is not None and now - last < _REJECT_LOG_INTERVAL_SECONDS:
            self._suppressed[result] += 1
            return
        self._last_reject_log[result] = now
        log.warning(
            "Inbound connection from %s rejected (%s); %d further rejections of this "
            "kind were not logged",
            shorten_peer(peer),
            result.value,
            self._suppressed.pop(result, 0),
        )

    async def accept(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        peer: str,
    ) -> AcceptResult:
        """Attach the connection to its device or abort it without sending a byte."""
        if self._admit is not None and not self._admit():
            self._abort(writer)
            self._reject(AcceptResult.REJECTED_NO_TSDB, peer)
            return AcceptResult.REJECTED_NO_TSDB
        host = normalize_host(peer)
        endpoint = self._targets.get(host) if host is not None else None
        if host is None or endpoint is None or not self._is_allowed(host):
            self._abort(writer)
            self._reject(AcceptResult.REJECTED_PEER, peer)
            return AcceptResult.REJECTED_PEER
        replaced = endpoint.has_session
        if not replaced and self.active_sessions() >= self.session_limit:
            self._abort(writer)
            self._reject(AcceptResult.REJECTED_LIMIT, peer)
            return AcceptResult.REJECTED_LIMIT
        try:
            await endpoint.attach(reader, writer, host)
        except (DeviceApiError, RuntimeError, OSError) as exc:
            log.info(
                "Inbound session from %s could not be attached: %s",
                shorten_peer(host),
                getattr(exc, "code", type(exc).__name__),
            )
            self._abort(writer)
            return AcceptResult.REJECTED_PEER
        self._connected_at[id(endpoint)] = self._clock.now()
        result = AcceptResult.REPLACED if replaced else AcceptResult.ACCEPTED
        self.counters[result] += 1
        log.info(
            "Inbound session from %s %s (endpoint %s, epoch %d)",
            shorten_peer(host),
            "replaced the previous one" if replaced else "attached",
            endpoint.endpoint_id,
            endpoint.connection_epoch,
        )
        return result

    def _is_allowed(self, host: str) -> bool:
        address = ip_address(host)
        return any(address in network for network in self._allowed)

    @staticmethod
    def _abort(writer: asyncio.StreamWriter) -> None:
        transport = getattr(writer, "transport", None)
        if transport is not None:
            transport.abort()  # no FIN handshake, no byte written
        else:
            writer.close()

    def idle_timeouts(self) -> int:
        """Sessions that ended by idle timeout, read off the endpoints' last close reason."""
        return sum(
            1
            for endpoint in self._distinct_endpoints()
            if endpoint.last_close_reason == "idle_timeout"
        )

    async def close_sessions(self) -> None:
        await asyncio.gather(
            *(endpoint.close() for endpoint in self._distinct_endpoints()),
            return_exceptions=True,
        )


class InboundListener:
    """TCP server on the inbound address; hands accepted streams to the registry."""

    def __init__(
        self, registry: SessionRegistry, bind_address: str, port: int, clock: Clock
    ) -> None:
        self._registry = registry
        self._bind_address = bind_address
        self._port = port
        self._clock = clock
        self._server: asyncio.Server | None = None
        self._handlers: set[asyncio.Task[None]] = set()

    @property
    def listening(self) -> bool:
        return self._server is not None and self._server.is_serving()

    @property
    def bind(self) -> tuple[str, int]:
        """Configured address and the port actually bound (differs only for port 0)."""
        if self._server is not None and self._server.sockets:
            return self._bind_address, self._server.sockets[0].getsockname()[1]
        return self._bind_address, self._port

    async def start(self) -> None:
        try:
            self._server = await asyncio.start_server(
                self._on_connect, self._bind_address, self._port
            )
        except OSError as exc:
            raise ConfigError(
                "inbound_bind_failed",
                detail=(
                    f"cannot listen on {self._bind_address}:{self._port} for "
                    f"TRANSPORT_MODE=inbound: {exc.strerror or type(exc).__name__}"
                ),
            ) from exc
        log.info("Inbound listener on %s:%d", self._bind_address, self._port)

    async def _on_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
        try:
            peername = writer.get_extra_info("peername")
            peer = str(peername[0]) if peername else ""
            await self._registry.accept(reader, writer, peer)
        finally:
            if task is not None:
                self._handlers.discard(task)

    def stop_accepting(self) -> None:
        """Close the listening socket and cancel accepts in flight; sessions stay up."""
        if self._server is not None:
            self._server.close()
        for task in list(self._handlers):
            task.cancel()

    async def close(self, grace_seconds: float) -> None:
        """Stop listening, end every session and cancel pending accepts within the grace."""
        self.stop_accepting()
        server, self._server = self._server, None
        deadline = self._clock.monotonic() + grace_seconds
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._registry.close_sessions(), grace_seconds)
        if server is not None:
            remaining = max(0.0, deadline - self._clock.monotonic())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(server.wait_closed(), remaining)
        if self._handlers:
            await asyncio.gather(*self._handlers, return_exceptions=True)
