#!/usr/bin/env python3
#
# app/gateway/sample_sink.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
#

"""A tiny observer port the gateway notifies after a decoded periodic value.

The gateway owns no knowledge of what the observer does with a sample. This keeps the historization
of household consumption (an optimizer concern, backed by SQLite) off the transport/receiver path
and out of the gateway's import graph: the gateway depends only on this protocol, never on the
optimizer, admin or dispatch packages. The sink must do only very light, non-blocking work; any
real I/O belongs behind a decoupling mechanism the concrete observer owns.
"""

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from gillbates_rct_protocol.values import ScalarValue

log = logging.getLogger(__name__)


class MetricSampleSink(Protocol):
    """Receives one already-decoded periodic metric value, passively, after the cache was filled.

    ``sample`` runs inside the frame-receiver path, so it must return quickly and must never raise:
    a failing observer must not be able to damage the gateway connection or stop the cache update.
    The concrete implementation is responsible for its own error isolation.
    """

    def sample(
        self,
        device_id: str,
        metric_name: str,
        value: ScalarValue,
        measured_at: datetime,
    ) -> None: ...


class CompositeSampleSink:
    """Fans one sample out to several sinks; a raising sink never stops the others (Requirement 11.3)."""

    def __init__(self, sinks: Sequence[MetricSampleSink]) -> None:
        self._sinks = tuple(sinks)

    def sample(
        self,
        device_id: str,
        metric_name: str,
        value: ScalarValue,
        measured_at: datetime,
    ) -> None:
        for sink in self._sinks:
            try:
                sink.sample(device_id, metric_name, value, measured_at)
            except Exception:
                log.debug("Sample sink %r failed for %s", sink, metric_name, exc_info=True)
