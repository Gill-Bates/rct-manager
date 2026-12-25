#!/usr/bin/env python3
#
# app/gateway/energy_readings.py
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

"""RCT adapter for the Energy Manager's readings port (design 2.3.2).

The only place the register names behind the five published figures appear, and the only place the
grid sign convention is applied to them. It reads the **cache** exclusively: a status GET must never
queue a device transaction, because the GUI polls and the device budget must not depend on how many
browsers are open.

Nothing here raises. A missing device, an unknown metric, a non-numeric value or an absent cache
entry yields ``DeviceReading(None, None, stale=True)``: these figures are advisory, and a stale one
must not be able to block a stop command.
"""

from app.dispatch.capabilities import CapabilityName, CapabilityRegistry
from app.energy.readings import ABSENT, DeviceReading, EnergyReadings
from app.gateway.cache import CacheFreshness
from app.gateway.conventions import (
    BATTERY_SOC_UNIT,
    RctBatteryPowerConvention,
    RctGridPowerConvention,
    battery_business_watts,
    finite_sample_value,
    soc_percent,
)
from app.gateway.rct import RctGateway

_BATTERY_SOC = "battery_soc"
_GRID_POWER = "grid_power"
_SOLAR_POWER = ("solar_a_power", "solar_b_power")
_HOUSE_LOAD = "household_load_power"
_BATTERY_POWER = "battery_power"


class RctEnergyReadings:
    def __init__(
        self, gateway: RctGateway, *, capabilities: CapabilityRegistry
    ) -> None:
        self._rct = gateway
        # Read per call and per device: the convention differs between the devices of one process,
        # and a verification has to take effect live, without a restart. An empty registry answers
        # with the same assumption defaults the dispatch adapter already works with.
        self._capabilities = capabilities
        # (device_id, string) pairs that have delivered a value at least once. In memory only: a
        # restart relearns it. Set.add is atomic, and readings() runs on the event loop anyway.
        self._seen_strings: set[tuple[str, str]] = set()

    def reset_devices(self, device_ids: list[str]) -> None:
        """Forget learned PV strings after a device is removed or re-addressed."""
        reset_ids = set(device_ids)
        self._seen_strings = {
            pair for pair in self._seen_strings if pair[0] not in reset_ids
        }

    def readings(self, device_id: str) -> EnergyReadings:
        return EnergyReadings(
            battery_soc_percent=self._soc(device_id),
            grid_power_w=self._grid(device_id),
            pv_power_w=self._pv(device_id),
            house_load_w=self._sample(device_id, _HOUSE_LOAD),
            battery_power_w=self._battery(device_id),
        )

    def _sample(self, device_id: str, name: str) -> DeviceReading:
        sample = self._rct.cached_sample(device_id, name)
        if sample is None:
            return ABSENT
        value, age, freshness = sample
        number = finite_sample_value(value)
        if number is None:
            return ABSENT
        # GRACE is a usable but ageing figure, and the published age says how ageing it is.
        return DeviceReading(number, age, freshness is not CacheFreshness.FRESH)

    def _soc(self, device_id: str) -> DeviceReading:
        reading = self._sample(device_id, _BATTERY_SOC)
        if reading.value is None:
            return reading
        # battery_soc is declared a ratio in the object catalog; the conversion follows that
        # declared unit, not the value's magnitude. An unexpected unit yields an absent advisory
        # figure rather than an exception, because this status path must never raise.
        try:
            percent = soc_percent(reading.value, BATTERY_SOC_UNIT)
        except ValueError:
            return ABSENT
        return DeviceReading(percent, reading.age_seconds, reading.stale)

    def _grid(self, device_id: str) -> DeviceReading:
        reading = self._sample(device_id, _GRID_POWER)
        if reading.value is None:
            return reading
        record = self._capabilities.record(device_id, CapabilityName.GRID_POWER_SIGN)
        watts = RctGridPowerConvention(record.grid_import_positive).import_watts(
            reading.value
        )
        return DeviceReading(watts, reading.age_seconds, reading.stale)

    def _battery(self, device_id: str) -> DeviceReading:
        reading = self._sample(device_id, _BATTERY_POWER)
        if reading.value is None:
            return reading
        record = self._capabilities.record(device_id, CapabilityName.BATTERY_POWER_SIGN)
        watts = battery_business_watts(
            RctBatteryPowerConvention(record.battery_discharge_positive), reading.value
        )
        return DeviceReading(watts, reading.age_seconds, reading.stale)

    def _pv(self, device_id: str) -> DeviceReading:
        parts = [(name, self._sample(device_id, name)) for name in _SOLAR_POWER]
        present = [part for _name, part in parts if part.value is not None]
        for name, part in parts:
            if part.value is not None:
                self._seen_strings.add((device_id, name))
        if not present:
            return ABSENT  # None only when neither string is present
        # A string that never reported (single-string plant) does not count against freshness; one
        # that did report before and is gone now makes the partial sum stale.
        vanished = any(
            part.value is None and (device_id, name) in self._seen_strings
            for name, part in parts
        )
        return DeviceReading(
            sum(part.value for part in present),
            max(
                (part.age_seconds for part in present if part.age_seconds is not None),
                default=None,
            ),
            vanished or any(part.stale for part in present),
        )
