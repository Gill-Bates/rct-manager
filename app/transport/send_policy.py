#!/usr/bin/env python3
#
# app/transport/send_policy.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""Frame-class send policy in front of the SendGate (inbound mode)."""

from collections.abc import Iterable
from enum import StrEnum

from gillbates_rct_protocol.frames import Frame
from gillbates_rct_protocol.types import Command

from app.config import TransportMode
from app.errors import InboundSendRefused

PAS_PERIOD_OBJECT_ID = 0x9C8FE559
INVERTER_SERIAL_OBJECT_ID = 0x7924ABD9


class FrameClass(StrEnum):
    READ_PERIODICALLY = "read_periodically"
    WRITE_PAS_PERIOD = "write_pas_period"
    READ_PAS_PERIOD = "read_pas_period"
    LOGGER_QUERY = "logger_query"
    READ_SERIAL = "read_serial"
    DIAGNOSTIC_PROBE = "diagnostic_probe"
    OTHER = "other"


class ProfileComponent(StrEnum):
    RECEIVE_ONLY = "receive_only"
    REGISTERED_PUSH = "registered_push"
    HISTORY_QUERIES_ENABLED = "history_queries_enabled"
    DIAGNOSTIC_PROBE = "diagnostic_probe"


type SendProfile = frozenset[ProfileComponent]

_PERIODIC_COMMANDS = frozenset({Command.READ_PERIODICALLY, Command.READ_PERIODICALLY_M})
_READ_COMMANDS = frozenset({Command.READ, Command.READ_M})
_QUERY_COMMANDS = frozenset({Command.WRITE, Command.WRITE_M})


def sends_to_inverter(profile: SendProfile) -> bool:
    """False exactly when the profile contains only ``receive_only``."""
    return bool(profile - {ProfileComponent.RECEIVE_ONLY})


def allowed_classes(
    profile: SendProfile, *, pas_period_write: bool
) -> frozenset[FrameClass]:
    """Frame classes the profile allows; ``diagnostic_probe`` is armed per trigger."""
    allowed: set[FrameClass] = set()
    if ProfileComponent.REGISTERED_PUSH in profile:
        allowed.add(FrameClass.READ_PERIODICALLY)
        if pas_period_write:
            allowed |= {FrameClass.WRITE_PAS_PERIOD, FrameClass.READ_PAS_PERIOD}
    if ProfileComponent.HISTORY_QUERIES_ENABLED in profile:
        allowed |= {FrameClass.LOGGER_QUERY, FrameClass.READ_SERIAL}
    if ProfileComponent.DIAGNOSTIC_PROBE in profile:
        allowed.add(FrameClass.DIAGNOSTIC_PROBE)
    return frozenset(allowed)


def classify(
    frame: Frame,
    *,
    periodic_object_ids: frozenset[int],
    timeseries_object_ids: frozenset[int],
) -> FrameClass:
    """Class of an outgoing frame; an unlisted periodic object counts as ``other``."""
    command, object_id = frame.command, frame.object_id
    if command in _PERIODIC_COMMANDS:
        if object_id in periodic_object_ids:
            return FrameClass.READ_PERIODICALLY
        return FrameClass.OTHER
    if command in _READ_COMMANDS:
        if object_id == PAS_PERIOD_OBJECT_ID:
            return FrameClass.READ_PAS_PERIOD
        if object_id == INVERTER_SERIAL_OBJECT_ID:
            return FrameClass.READ_SERIAL
        return FrameClass.OTHER
    if command in _QUERY_COMMANDS:
        if object_id == PAS_PERIOD_OBJECT_ID:
            return FrameClass.WRITE_PAS_PERIOD
        if object_id in timeseries_object_ids:
            return FrameClass.LOGGER_QUERY
    return FrameClass.OTHER


class SendPolicy:
    """Checked in the endpoint before ``SendGate.send``; outbound allows every frame."""

    def __init__(
        self,
        mode: TransportMode,
        profile: SendProfile = frozenset({ProfileComponent.RECEIVE_ONLY}),
        *,
        pas_period_write: bool = False,
        periodic_object_ids: Iterable[int] = (),
        timeseries_object_ids: Iterable[int] = (),
        capture_enabled: bool = False,
    ) -> None:
        self._mode = mode
        self._profile = frozenset(profile - {ProfileComponent.DIAGNOSTIC_PROBE})
        self._pas_period_write = pas_period_write
        self._periodic_ids = frozenset(periodic_object_ids)
        self._timeseries_ids = frozenset(timeseries_object_ids)
        self._capture_enabled = capture_enabled
        self._armed_probe: FrameClass | None = None
        self._serial_read_epoch: int | None = None

    @property
    def profile(self) -> SendProfile:
        """Effective profile, including ``diagnostic_probe`` while a probe is armed."""
        if self._armed_probe is None:
            return self._profile
        return self._profile | {ProfileComponent.DIAGNOSTIC_PROBE}

    @property
    def sends_to_inverter(self) -> bool:
        return sends_to_inverter(self.profile)

    def allowed_classes(self) -> frozenset[FrameClass]:
        return allowed_classes(self.profile, pas_period_write=self._pas_period_write)

    def arm_probe(self, kind: FrameClass) -> None:
        """Allow exactly one frame of ``kind`` (``read_serial`` or ``logger_query``)."""
        if self._mode is not TransportMode.INBOUND or not self._capture_enabled:
            raise InboundSendRefused(reason="probe_not_available")
        if kind not in {FrameClass.READ_SERIAL, FrameClass.LOGGER_QUERY}:
            raise ValueError(f"not a probe frame class: {kind}")
        self._armed_probe = kind

    def disarm_probe(self) -> None:
        self._armed_probe = None

    def check(self, frame: Frame, epoch: int) -> None:
        """Raise ``InboundSendRefused`` unless the frame may be sent in this session."""
        if self._mode is TransportMode.OUTBOUND:
            return
        frame_class = classify(
            frame,
            periodic_object_ids=self._periodic_ids,
            timeseries_object_ids=self._timeseries_ids,
        )
        if self._armed_probe is frame_class and frame_class is not FrameClass.OTHER:
            self._armed_probe = None  # one request per trigger
            return
        if frame_class not in self.allowed_classes():
            raise InboundSendRefused(frame_class=frame_class.value)
        if frame_class is FrameClass.READ_SERIAL:
            if self._serial_read_epoch == epoch:
                raise InboundSendRefused(
                    frame_class=frame_class.value, reason="once_per_session"
                )
            self._serial_read_epoch = epoch
