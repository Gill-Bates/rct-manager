#!/usr/bin/env python3
#
# app/dispatch/gating.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""Write suppression for the battery control loop (REQ-050..REQ-052)."""

from datetime import datetime

from app.dispatch.models import DispatchConfig, PowerDirection, PowerSetpoint


def should_write(
    desired: PowerSetpoint,
    current: PowerSetpoint,
    *,
    now: datetime,
    last_write_at: datetime | None,
    config: DispatchConfig,
    export_cut: bool = False,
    charge_derate: bool = False,
) -> bool:
    if desired.direction != current.direction:
        return True
    # Grid export is a safety boundary: a reduction must not wait for deadband or interval.
    if export_cut and desired.watts < current.watts:
        return True
    # A live charge limit that drops while charging is a safety derate: lower the setpoint
    # immediately, bypassing deadband and min-write interval, exactly like the export cut above. An
    # INCREASE of the limit is not urgent and falls through to the normal deadband/interval path.
    if charge_derate and desired.direction is PowerDirection.CHARGE and desired.watts < current.watts:
        return True
    if abs(desired.watts - current.watts) < config.power_write_deadband_w:
        return False
    if last_write_at is None:
        return True
    return (now - last_write_at).total_seconds() >= config.min_write_interval_seconds

