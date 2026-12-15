#!/usr/bin/env python3
#
# app/transport/endpoint.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""TransportEndpoint: sole owner of the TCP connection to one transport endpoint."""

import asyncio
import contextlib
import logging
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from gillbates_rct_protocol.frames import Frame, encode_frame
from gillbates_rct_protocol.stream import StreamParser
from gillbates_rct_protocol.types import WRITE_COMMANDS, Command, FrameKind

from app.clock import Clock
from app.config import DeviceKey, EndpointKey, TransportMode
from app.errors import (
    DeviceApiError,
    DeviceMaintenance,
    DeviceTimeout,
    DeviceUnreachable,
    InboundSendRefused,
)
from app.transport.counters import DeviceCounters, EndpointCounters
from app.transport.demux import Demultiplexer, PendingTransaction
from app.transport.noise import CrcLogRateLimiter
from app.transport.receiver import ArrivalLedger, Receiver, ReceiverExit
from app.transport.send_gate import SendGate
from app.transport.send_policy import SendPolicy
from app.transport.types import SendOutcome, TransactionRequest, TransactionResult

if TYPE_CHECKING:
    from app.transport.capture import CaptureRecorder, SessionCapture

log = logging.getLogger(__name__)

# Plain value reads. A periodic registration is excluded: its answer is the first push of the
# object, so a late one is the same value and tracking it would reconnect on every setup round.
_VALUE_READ_COMMANDS = frozenset({Command.READ, Command.READ_M})

type Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


async def _no_dial(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    # Guard for inbound endpoints: the dial path must never be reached.
    raise DeviceUnreachable("no_inbound_session")


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(OSError, TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), 1.0)


class EndpointState(StrEnum):
    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    LOCKED = "locked"  # lock state after Bootloader_Magic


class LockReason(StrEnum):
    """Vendor-specific lock cause. Diagnostics only (Requirement 30.10)."""

    BOOTLOADER_MAGIC = "bootloader_magic"


@dataclass(frozen=True, slots=True)
class EndpointConfig:
    connect_timeout_seconds: float = 3.0
    response_timeout_seconds: float = 5.0
    # Unanswered reads in a row that end the connection. A single miss keeps it for other objects:
    # responses are matched by object id and plant address, so a late answer cannot satisfy another
    # object's read. The missed object itself is re-read only on a new connection.
    read_timeouts_before_reconnect: int = 2
    # The device does not answer WRITE at all (device test 2026-10-02), so writes wait only briefly.
    write_response_timeout_seconds: float = 0.3
    # After an unanswered WRITE the lock is held this long, so a late echo is read as an
    # unexpected frame instead of arriving after the readback READ went out (no transaction id).
    write_quiet_window_seconds: float = 0.1
    # Bounds writer.drain(); a stuck send would otherwise hold the transaction lock forever.
    send_timeout_seconds: float = 5.0
    min_interval: timedelta = timedelta(milliseconds=300)
    max_frame_bytes: int = 4096
    unexpected_frame_limit: int = 50
    unexpected_frame_window_seconds: float = 60.0
    bootloader_cooldown_seconds: float = 300.0
    device_ids: tuple[str, ...] = ()  # for log output only
    mode: TransportMode = TransportMode.OUTBOUND
    # Inbound only: no received byte for this long closes the session (half-open peers).
    idle_timeout_seconds: float = 900.0


@dataclass(frozen=True, slots=True)
class EndpointStatus:
    endpoint_id: str
    state: EndpointState
    lock_reason: LockReason | None
    connection_epoch: int
    periodic_registrations: int
    counters: EndpointCounters


class TransportEndpoint:
    """Sole owner of the TCP connection. ``execute`` is the only source of device load."""

    def __init__(
        self,
        endpoint_id: str,
        key: EndpointKey,
        config: EndpointConfig,
        clock: Clock,
        *,
        connector: Connector | None = None,
        on_value: Callable[[Frame, FrameKind], None] | None = None,
        send_policy: SendPolicy | None = None,
        capture: CaptureRecorder | None = None,
    ) -> None:
        self.endpoint_id = endpoint_id
        self._key = key
        self._cfg = config
        self._clock = clock
        if config.mode is TransportMode.INBOUND and connector is not None:
            raise ValueError("an inbound endpoint takes no connector")
        # The only asyncio.open_connection call site in the project.
        self._connector: Connector = connector or asyncio.open_connection
        if config.mode is TransportMode.INBOUND:
            self._connector = _no_dial
        self._policy = send_policy or SendPolicy(config.mode)
        self.peer: str | None = None
        self._capture = capture
        self._capture_session: SessionCapture | None = None
        self.last_close_reason: str | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self.counters = EndpointCounters()
        # Lives for the whole endpoint, so CRC-warning escalation survives the per-connection
        # StreamParser/Receiver rebuild instead of resetting on every reconnect.
        self._crc_log = CrcLogRateLimiter(config.unexpected_frame_window_seconds)
        self._device_counters: dict[DeviceKey, DeviceCounters] = {}
        self._demux = Demultiplexer(
            self.counters,
            clock.monotonic,
            on_value,
            self._on_periodic,
            unsolicited=config.mode is TransportMode.INBOUND,
        )
        self._gate = SendGate(config.min_interval, clock, config.send_timeout_seconds)
        self._writer: asyncio.StreamWriter | None = None
        self._receiver_task: asyncio.Task[None] | None = None
        self._parser: StreamParser | None = None
        self._read_timeouts_in_a_row = 0
        self._connect_lock = asyncio.Lock()
        self._tx_lock = asyncio.Lock()
        self._epoch = 0
        self._locked_until: float | None = None
        self._lock_reason: LockReason | None = None
        self._closed = False

    @property
    def state(self) -> EndpointState:
        if self._lock_reason is not None:
            return EndpointState.LOCKED
        connected = self._writer is not None and not self._writer.is_closing()
        return EndpointState.CONNECTED if connected else EndpointState.DISCONNECTED

    @property
    def inbound(self) -> bool:
        return self._cfg.mode is TransportMode.INBOUND

    @property
    def has_session(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    @property
    def connection_epoch(self) -> int:
        return self._epoch

    @property
    def send_policy(self) -> SendPolicy:
        return self._policy

    def maintenance(self) -> bool:
        """Vendor-neutral view of the lock state."""
        return self._lock_reason is not None

    def probe_due(self) -> bool:
        """True while locked once the cooldown has passed, so one read may probe the endpoint."""
        return self._locked_until is not None and self._clock.monotonic() >= self._locked_until

    def status(self) -> EndpointStatus:
        return EndpointStatus(
            self.endpoint_id,
            self.state,
            self._lock_reason,
            self._epoch,
            self._demux.periodic_count(),
            self.counters,
        )

    def counters_for(self, device_key: DeviceKey) -> DeviceCounters:
        """Per-device counters; the endpoint-level ones stay for transport diagnostics."""
        return self._device_counters.setdefault(device_key, DeviceCounters())

    def _on_periodic(self, plant_address: int | None, now: float) -> None:
        # A periodic push proves liveness like a transaction; device_status() reads only
        # last_success_at, which would otherwise freeze for devices driven purely by periodic reads.
        device = self.counters_for(DeviceKey(self._key, plant_address))
        device.last_periodic_monotonic = now
        device.last_success_monotonic = now
        device.last_success_at = self._clock.now()
        self.counters.last_periodic_monotonic = now
        self.counters.last_success_monotonic = now
        self.counters.last_success_at = device.last_success_at

    def register_periodic(self, device_key: DeviceKey, object_id: int) -> None:
        self._demux.register_periodic(device_key, object_id)

    def unregister_periodic(self, device_key: DeviceKey, object_id: int) -> None:
        self._demux.unregister_periodic(device_key, object_id)

    def unregister_all_periodic(self, device_key: DeviceKey) -> None:
        self._demux.unregister_all_periodic(device_key)

    async def start(self) -> None:
        """Try an initial connection; failure is logged and retried lazily by execute()."""
        if self._cfg.mode is TransportMode.INBOUND:
            return  # the peer connects to us
        try:
            await self._ensure_connected()
        except DeviceApiError as exc:
            log.warning("Initial connection to %s failed: %s", self.endpoint_id, exc.code)

    async def close(self) -> None:
        self._closed = True
        task, self._receiver_task = self._receiver_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._drop_connection(DeviceUnreachable("connection_closed"))

    def abort(self) -> None:
        """Hard close for the shutdown deadline: no awaiting, the transport is dropped immediately."""
        self._closed = True
        task, self._receiver_task = self._receiver_task, None
        if task is not None:
            task.cancel()
        idle, self._idle_task = self._idle_task, None
        if idle is not None:
            idle.cancel()
        writer, self._writer = self._writer, None
        self._fail_pending(DeviceUnreachable("connection_closed"))
        if writer is not None:
            self._end_capture("connection_closed")
            transport = getattr(writer, "transport", None)
            if transport is not None:
                transport.abort()
            else:
                writer.close()

    async def _ensure_connected(self) -> None:
        async with self._connect_lock:
            if self._writer is not None and not self._writer.is_closing():
                return  # a second connection for the same endpoint is never opened
            if self._writer is not None:
                await self._drop_connection(DeviceUnreachable("connection_closed"))
            if self._closed:
                raise DeviceUnreachable("endpoint_closed")
            if self._cfg.mode is TransportMode.INBOUND:
                raise DeviceUnreachable("no_inbound_session")
            reader, writer = await self._dial()
            await self._install(reader, writer)

    async def attach(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, peer: str) -> None:
        """Install an accepted inbound session; an existing one is replaced (newest wins)."""
        if self._cfg.mode is not TransportMode.INBOUND:
            raise RuntimeError("attach is only available in inbound mode")
        async with self._connect_lock:
            if self._closed:
                await _close_writer(writer)
                raise DeviceUnreachable("endpoint_closed")
            if self._writer is not None:
                log.info("Session of %s replaced by a new one from %s", self.endpoint_id, peer)
                await self._drop_connection(DeviceUnreachable("session_replaced"))
            self.peer = peer
            await self._install(reader, writer)

    async def _dial(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        try:
            return await asyncio.wait_for(
                self._connector(self._key.host, self._key.port), self._cfg.connect_timeout_seconds
            )
        except TimeoutError:
            raise DeviceTimeout("connect_timeout") from None
        except OSError:
            raise DeviceUnreachable() from None

    async def _install(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            # Part of the connection setup: a failure here must not leave the socket open.
            self._set_socket_options(writer)
        except OSError:
            await _close_writer(writer)
            raise DeviceUnreachable("socket_setup_failed") from None
        # Wrapped synchronously, with no await since obtaining ``reader``, so no chunk that
        # arrives for this connection ever reaches the parser without a ledger entry.
        try:
            ledger = ArrivalLedger(reader, self._clock.monotonic)
        except RuntimeError:
            await _close_writer(writer)
            raise
        self._writer = writer
        self._epoch += 1
        capture_session = None
        if self._capture is not None and self.peer is not None:
            capture_session = self._capture.session_started(self.endpoint_id, self.peer, self._epoch)
        self._capture_session = capture_session
        parser = StreamParser(
            max_frame_bytes=self._cfg.max_frame_bytes,
            on_discard=capture_session.run if capture_session is not None else None,
        )
        self._parser = parser
        self._read_timeouts_in_a_row = 0
        receiver = Receiver(
            parser=parser,
            demux=self._demux,
            counters=self.counters,
            monotonic=self._clock.monotonic,
            now=self._clock.now,
            max_frame_bytes=self._cfg.max_frame_bytes,
            unexpected_limit=self._cfg.unexpected_frame_limit,
            unexpected_window_seconds=self._cfg.unexpected_frame_window_seconds,
            on_bootloader=self._on_bootloader,
            crc_log=self._crc_log,
            capture=capture_session,
        )
        self._receiver_task = asyncio.create_task(self._receive(receiver, reader, writer, ledger))
        if self._cfg.mode is TransportMode.INBOUND:
            self._idle_task = asyncio.create_task(self._watch_idle(ledger, writer))

    def _end_capture(self, reason: str) -> None:
        session, self._capture_session = self._capture_session, None
        if session is not None:
            session.end(reason)

    async def _watch_idle(self, ledger: ArrivalLedger, writer: asyncio.StreamWriter) -> None:
        idle = self._cfg.idle_timeout_seconds
        started = self._clock.monotonic()
        while (
            remaining := max(started, ledger.last_arrival or started)
            + idle
            - self._clock.monotonic()
        ) > 0:
            await self._clock.sleep(remaining)
        if self._writer is writer:  # not already replaced or closed
            log.info("Session of %s ended: no bytes received for %.0f s", self.endpoint_id, idle)
            self._idle_task = None
            await self._drop_connection(DeviceUnreachable("idle_timeout"))

    @staticmethod
    def _set_socket_options(writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is None:
            return
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

    async def _receive(
        self, receiver: Receiver, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, ledger: ArrivalLedger
    ) -> None:
        error: DeviceApiError = DeviceUnreachable("connection_lost")
        try:
            reason = await receiver.run(reader, ledger)
            if reason is ReceiverExit.BOOTLOADER:
                error = DeviceMaintenance()
        except OSError:
            reason = ReceiverExit.EOF
        except Exception:
            # A dying receive task would leave a dead connection that never reconnects.
            log.exception("Receive path of %s failed", self.endpoint_id)
            reason = ReceiverExit.EOF
        if self._writer is writer:  # not already replaced or closed
            if reason is ReceiverExit.UNEXPECTED_FLOOD:
                samples = ", ".join(
                    f"cmd=0x{command:02X} object=0x{object_id:08X} address={address if address is not None else '-'}"
                    for command, object_id, address in receiver.unexpected_samples
                )
                log.warning(
                    "Connection to %s ended: %s (%d unexpected non-response frames in %.0fs; last frames: %s)",
                    self.endpoint_id,
                    reason,
                    self.counters.flood_in_window(self._clock.monotonic(), self._cfg.unexpected_frame_window_seconds),
                    self._cfg.unexpected_frame_window_seconds,
                    samples,
                )
            else:
                log.info("Connection to %s ended: %s", self.endpoint_id, reason)
            if self._receiver_task is asyncio.current_task():
                self._receiver_task = None
            await self._drop_connection(error)

    def _fail_pending(self, error: DeviceApiError) -> None:
        pending = self._demux.pending
        if pending is not None and not pending.future.done():
            pending.future.set_exception(error)

    async def _drop_connection(self, error: DeviceApiError) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            self.last_close_reason = error.code
            self._end_capture(error.code)
        idle = self._idle_task
        if idle is not None and idle is not asyncio.current_task():
            self._idle_task = None
            idle.cancel()
        self._demux.clear_periodic()
        self._demux.clear_ambiguous()
        self._demux.flush_unsolicited_log()
        self._fail_pending(error)
        task = self._receiver_task
        if task is not None and task is not asyncio.current_task():
            self._receiver_task = None
            task.cancel()  # the dropped connection's receiver must not outlive it
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError, TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(writer.wait_closed(), 1.0)

    def _timeout_diagnostics(self) -> str:
        """Parser state at a response timeout: tells a held/discarded answer from one never sent."""
        buffered = self._parser.buffered_bytes if self._parser is not None else 0
        last = self.counters.last_frame_at
        age = f"{(self._clock.now() - last).total_seconds():.1f} s" if last is not None else "never"
        return (
            f"buffered={buffered} B, last frame {age} ago, "
            f"crc_errors={self.counters.crc_errors}, framing_errors={self.counters.framing_errors}"
        )

    def _on_bootloader(self) -> None:
        self._lock_reason = LockReason.BOOTLOADER_MAGIC
        self._locked_until = self._clock.monotonic() + self._cfg.bootloader_cooldown_seconds
        log.warning(
            "Bootloader magic seen: endpoint locked, devices=%s at=%s",
            ",".join(self._cfg.device_ids),
            self._clock.now().isoformat(),
        )

    def _may_probe(self, request: TransactionRequest) -> bool:
        return self.probe_due() and request.frame.command not in WRITE_COMMANDS

    def _fail(
        self, request: TransactionRequest, error: DeviceApiError, outcome: SendOutcome | None = None
    ) -> TransactionResult:
        self.counters.failures += 1
        self.counters_for(request.device_key).failures += 1
        return TransactionResult(outcome or SendOutcome(False, None, error), error=error)

    async def execute(self, request: TransactionRequest, *, response_timeout: float | None = None) -> TransactionResult:
        """Run exactly one attempt: send one request frame and wait for its response."""
        async with self._tx_lock:
            probing = False
            if self._lock_reason is not None:
                if not self._may_probe(request):
                    return self._fail(request, DeviceMaintenance())
                probing = True  # exactly one probe read after the cooldown
                self._locked_until = self._clock.monotonic() + self._cfg.bootloader_cooldown_seconds
            result = await self._attempt(request, response_timeout)
            if probing and result.ok:
                log.info("Endpoint %s answers again, lock released", self.endpoint_id)
                self._lock_reason = self._locked_until = None
            return result

    async def _isolate(self, request: TransactionRequest, reason: str) -> TransactionResult | None:
        """Isolate a late answer: outbound reconnects, inbound closes the session and fails."""
        await self._drop_connection(DeviceUnreachable(reason))
        if self._cfg.mode is TransportMode.INBOUND:
            return self._fail(request, DeviceUnreachable(reason))
        try:
            await self._ensure_connected()
        except DeviceApiError as exc:
            return self._fail(request, exc)
        return None

    async def _attempt(self, request: TransactionRequest, response_timeout: float | None) -> TransactionResult:
        try:
            await self._ensure_connected()
        except DeviceApiError as exc:
            return self._fail(request, exc)
        if self._read_timeouts_in_a_row and request.frame.command in WRITE_COMMANDS:
            # A write is acknowledged by any response for its object; a late answer to the missed
            # read must not count as that acknowledgement, so the write starts on a fresh connection.
            failed = await self._isolate(request, "unanswered_read_before_write")
            if failed is not None:
                return failed
        frame = request.frame
        if frame.command in _VALUE_READ_COMMANDS and self._demux.is_ambiguous(frame.plant_address, frame.object_id):
            # The protocol has no transaction id: a late answer to the earlier unanswered read of
            # this object would satisfy this one and be cached as fresh. Only a new connection isolates it.
            log.info(
                "Connection to %s dropped: object 0x%08x is read again after an unanswered read "
                "(command=0x%02x origin=%s, unanswered_read_of_same_object); reconnecting, "
                "periodic registrations are set up again",
                self.endpoint_id,
                frame.object_id,
                frame.command,
                request.origin.name,
            )
            if (failed := await self._isolate(request, "unanswered_read_of_same_object")) is not None:
                return failed
        try:
            self._policy.check(frame, self._epoch)
        except InboundSendRefused as exc:
            # Refused before the Commit_Point: not a device failure, so no failure counters.
            self.counters.send_refused += 1
            self.counters_for(request.device_key).send_refused += 1
            return TransactionResult(SendOutcome(False, None, exc), error=exc)
        writer = self._writer
        assert writer is not None
        future: asyncio.Future[Frame] = asyncio.get_running_loop().create_future()

        def on_commit(_sent_at: datetime, sent_monotonic: float) -> None:
            if self._capture_session is not None:
                self._capture_session.frame(frame, sent=True)
            self._demux.pending = PendingTransaction(frame.object_id, frame.plant_address, sent_monotonic, future)

        def precheck() -> Exception | None:
            return DeviceApiError("abandoned") if request.abandoned else None

        try:
            outcome = await self._gate.send(writer, encode_frame(frame), precheck=precheck, on_commit=on_commit)
            if isinstance(outcome.error, DeviceApiError):  # refused before the Commit_Point
                return self._fail(request, outcome.error, outcome)
            if outcome.error is not None:
                log.info("Connection to %s dropped: send failed (%s)", self.endpoint_id, type(outcome.error).__name__)
                await self._drop_connection(DeviceUnreachable("send_failed"))
                return self._fail(request, DeviceUnreachable("send_failed"), outcome)
            is_write = frame.command in WRITE_COMMANDS
            timeout = response_timeout
            if timeout is None:
                timeout = self._cfg.write_response_timeout_seconds if is_write else self._cfg.response_timeout_seconds
            try:
                response = await asyncio.wait_for(future, timeout)
            except TimeoutError:
                error = DeviceTimeout("response_timeout")
                if is_write and response_timeout is None:
                    # An unanswered WRITE is normal for this device: keep the connection for the
                    # read-back (Requirement 9.18) and leave failure counters untouched; ok stays False.
                    self._demux.pending = None
                    try:
                        await self._clock.sleep(self._cfg.write_quiet_window_seconds)
                    except asyncio.CancelledError:
                        # Pending is already cleared, so the outer handler cannot see this write;
                        # its late answer must not reach the next transaction on this connection.
                        await self._drop_connection(DeviceUnreachable("transaction_cancelled"))
                        raise
                    return TransactionResult(outcome)
                self._read_timeouts_in_a_row += 1
                diagnostics = self._timeout_diagnostics()
                if not is_write and self._read_timeouts_in_a_row < self._cfg.read_timeouts_before_reconnect:
                    value_read = frame.command in _VALUE_READ_COMMANDS
                    if value_read:
                        self._demux.mark_ambiguous(frame.plant_address, frame.object_id)
                    log.info(
                        "No response from %s to object 0x%08x within %.1f s (command=0x%02x origin=%s, %s); "
                        "keeping the connection for other objects; %sanother miss in a row reconnects",
                        self.endpoint_id, frame.object_id, timeout, frame.command, request.origin.name, diagnostics,
                        "the next read of this object reconnects first, " if value_read else "",
                    )
                    return self._fail(request, error, outcome)
                # Repeated misses: the stream is not trustworthy any more, and a response still in
                # flight carries no transaction id, so only a new connection isolates the next one.
                log.info(
                    "Connection to %s dropped: no response to object 0x%08x within %.1f s "
                    "(command=0x%02x origin=%s, %d unanswered in a row, %s); reconnecting",
                    self.endpoint_id, frame.object_id, timeout, frame.command, request.origin.name,
                    self._read_timeouts_in_a_row, diagnostics,
                )
                await self._drop_connection(error)
                return self._fail(request, error, outcome)
            except DeviceApiError as exc:
                return self._fail(request, exc, outcome)
        except asyncio.CancelledError:
            pending = self._demux.pending
            if pending is not None and pending.future is future:  # cancelled after the Commit_Point
                await self._drop_connection(DeviceUnreachable("transaction_cancelled"))
            raise
        finally:
            self._demux.pending = None
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()  # mark retrieved
        self._read_timeouts_in_a_row = 0
        self.counters.transactions += 1
        self.counters.last_success_at = self._clock.now()
        self.counters.last_success_monotonic = self._clock.monotonic()
        device = self.counters_for(request.device_key)
        device.transactions += 1
        device.last_success_at = self.counters.last_success_at
        device.last_success_monotonic = self.counters.last_success_monotonic
        return TransactionResult(outcome, frame=response)
