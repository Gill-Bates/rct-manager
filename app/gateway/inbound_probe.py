#!/usr/bin/env python3
#
# app/gateway/inbound_probe.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Operator-triggered diagnostic probe: one request on the current inbound session."""
import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from gillbates_rct_protocol.catalog.registry import RegistryCatalog
from gillbates_rct_protocol.frames import encode_frame
from gillbates_rct_protocol.timeseries import decode_timeseries
from gillbates_rct_protocol.types import Command, DataType
from gillbates_rct_protocol.values import encode_value

from app.clock import Clock
from app.errors import DeviceApiError, DeviceTimeout, InboundSendRefused, UnknownDevice
from app.gateway.rct import RctGateway
from app.history.gates import GateId, GateStore, ProbeOutcome, ProbeRecord
from app.transport.capture import CaptureRecorder
from app.transport.send_policy import INVERTER_SERIAL_OBJECT_ID, FrameClass
from app.transport.types import TransactionOrigin, TransactionRequest, make_frame

log = logging.getLogger(__name__)

LOGGER_PROBE_METRIC = "logger_day_eload_log_ts"
_PROBE_GATE = GateId.G3  # the probe answers the back-channel question


class ProbeKind(StrEnum):
    SERIAL = "serial"
    LOGGER = "logger"


_FRAME_CLASS = {
    ProbeKind.SERIAL: FrameClass.READ_SERIAL,
    ProbeKind.LOGGER: FrameClass.LOGGER_QUERY,
}


@dataclass(frozen=True, slots=True)
class ProbeResult:
    probe_id: int
    kind: ProbeKind
    device_id: str
    outcome: ProbeOutcome
    request_hex: str | None
    response_hex: str | None
    object_matches: bool | None
    echo_matches: bool | None
    error_code: str | None


class DiagnosticProbe:
    """Sends exactly one allowed request per trigger and stores the exchange in the gate report.

    A probe never changes a gate state: only an operator sets ``go``.
    """

    def __init__(
        self,
        gateway: RctGateway,
        store: GateStore,
        capture: CaptureRecorder | None,
        catalog: RegistryCatalog,
        clock: Clock,
        *,
        enabled: bool,
    ) -> None:
        self._gateway = gateway
        self._store = store
        self._capture = capture
        self._catalog = catalog
        self._clock = clock
        self._enabled = enabled
        self._lock = asyncio.Lock()

    async def run(self, device_id: str, kind: ProbeKind, *, confirmed: bool, operator: str) -> ProbeResult:
        if not self._enabled:
            raise InboundSendRefused(reason="probe_not_available")
        if not confirmed:
            raise InboundSendRefused(reason="probe_not_confirmed")
        binding = next((b for b in self._gateway.device_bindings() if b.entry.device_id == device_id), None)
        if binding is None:
            raise UnknownDevice(device_id=device_id)
        endpoint = binding.endpoint
        if not endpoint.inbound:
            raise InboundSendRefused(reason="probe_not_available")
        async with self._lock:
            policy = endpoint.send_policy
            requested_at = self._clock.now()
            frame = self._frame(binding.entry.network_id, kind, requested_at)
            policy.arm_probe(_FRAME_CLASS[kind])  # raises when capture is off
            request = TransactionRequest(
                binding.entry.key,
                frame,
                TransactionOrigin.SYSTEM_READ,
                "read",
                requested_at,
                idempotent=True,
            )
            epoch = endpoint.connection_epoch
            outcome, response, error_code = ProbeOutcome.ERROR, None, None
            try:
                # One attempt on the endpoint itself: the retry layer would send a second frame.
                result = await endpoint.execute(request)
            except DeviceApiError as exc:
                error_code = exc.code
            else:
                epoch = endpoint.connection_epoch
                if result.error is None and result.frame is not None:
                    outcome, response = ProbeOutcome.RESPONSE, result.frame
                elif result.error is None or isinstance(result.error, DeviceTimeout):
                    # An unanswered logger query (WRITE command) ends without an error object.
                    outcome, error_code = ProbeOutcome.TIMEOUT, "response_timeout"
                elif isinstance(result.error, InboundSendRefused):
                    outcome, error_code = ProbeOutcome.REFUSED, result.error.code
                else:
                    error_code = result.error.code if isinstance(result.error, DeviceApiError) else "internal_error"
            finally:
                policy.disarm_probe()
        object_matches = echo_matches = None
        if response is not None:
            object_matches = response.object_id == frame.object_id
            if kind is ProbeKind.LOGGER:
                try:
                    decode_timeseries(response.payload, expected_query=int(requested_at.timestamp()))
                    echo_matches = True
                except DeviceApiError:
                    echo_matches = False
        excerpt = (
            self._capture.export(endpoint.endpoint_id, epoch) if self._capture is not None else None
        )
        record = ProbeRecord(
            gate=_PROBE_GATE,
            kind=kind.value,
            device_id=device_id,
            endpoint_id=endpoint.endpoint_id,
            epoch=epoch,
            requested_at=requested_at,
            operator=operator,
            outcome=outcome,
            request_hex=encode_frame(frame).hex(),
            response_hex=encode_frame(response).hex() if response is not None else None,
            object_matches=object_matches,
            echo_matches=echo_matches,
            error_code=error_code,
            capture=excerpt,
        )
        probe_id = self._store.record_probe(record)
        log.info("Diagnostic probe %s on %s: %s", kind.value, device_id, outcome.value)
        return ProbeResult(
            probe_id,
            kind,
            device_id,
            outcome,
            record.request_hex,
            record.response_hex,
            object_matches,
            echo_matches,
            error_code,
        )

    def _frame(self, network_id: int | None, kind: ProbeKind, requested_at: datetime):
        if kind is ProbeKind.SERIAL:
            return make_frame(network_id, Command.READ, INVERTER_SERIAL_OBJECT_ID)
        entry = self._catalog.object_entry(LOGGER_PROBE_METRIC)
        if entry.response_type is not DataType.TIMESERIES:
            raise InboundSendRefused(reason="probe_not_available")
        payload = encode_value(entry.data_type, int(requested_at.timestamp()))
        return make_frame(network_id, Command.WRITE, entry.object_id, payload)
