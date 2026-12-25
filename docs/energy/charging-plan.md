# Charging Plan

The charging plan is a **read-only charging plan preview** (technically a *Dry-Run charging plan*). It
combines stored data into a proposed grid-charging schedule. It never sends an inverter command and
writes no register. Overview: [Energy Manager](../energy-manager.md). Control stays with the
[Energy Manager modes](battery-control.md).

The plan is computed from local data only. Opening it triggers **no** Energy-Charts or Open-Meteo
request and never queries the inverter. Spot prices and the solar forecast are
[fetched only while an inverter is Manual](../energy-manager.md#when-forecasts-are-fetched).

## Inputs

| Input                | Source                                                                           | Detail                                                                                        |
| -------------------- | -------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| Spot prices          | Stored day-ahead prices                                                          | Raw market price; informational and used to detect changes                                    |
| Solar forecast       | Stored Open-Meteo forecast                                                       | Quarter-hour energy per slot                                                                  |
| Consumption forecast | Local history, adaptive or median                                                | [Consumption](consumption.md), [Consumption Forecast](../development/consumption-forecast.md) |
| Battery state        | Cached SoC, automatic or operator-set capacity, configured power limits          | See [Usable battery capacity](#usable-battery-capacity)                                       |

## Usable battery capacity

The plan uses a rated usable capacity derived from a complete, supported module inventory, or a
per-device Expert override. The rated value describes a new battery; it does not measure
degradation.

!!! note "What \"verified\" means in `battery_capacity_source`"
    The capacity source value `verified` (API field `battery_capacity_source`) stays a stable
    contract value for the case where a capacity port does supply an evidence-backed automatic
    capacity derived from complete module-serial evidence and the battery datasheet. It does not
    mean the present-day usable kWh was measured or calibrated against an independent
    charge/discharge cycle. Read `verified` as "rated automatic estimate", not "measured current
    capacity".

| Used                                                                                                     | Not used                                                                                |
| -------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| Module count from populated serial slots                                                                 | Live battery voltage                                                                    |
| Rated baseline: 1.92 kWh per module at 90 % usable depth of discharge (six modules: 10.368 kWh when new) | A guessed nominal voltage                                                               |
| Ah register readings as raw diagnostics                                                                  | The raw `battery_soh` scale (unverified)                                                |
|                                                                                                          | `battery_stored_energy` and `battery_used_energy` (total energy flow, not a fill level) |

Rules for capacity diagnostics:

- The two Ah registers are read about daily for diagnostics only.
- A single tower may have 2 to 6 modules; two towers are accepted only as documented symmetric 4+4,
  5+5 or 6+6. Missing or unsupported data leaves capacity unavailable.
- Module serials are read once per device and then kept. After adding or removing modules, restart
  the service. Re-addressing a device reads them again.

??? info "Why the Ah registers cannot yet determine current capacity"
    The protocol names `battery_ah_capacity` and `power_mng_amp_hours_measured` as capacity in Ah and
    `battery_soh` as State of Health, but gives no usable Wh value, Ah-to-Wh conversion, nominal
    voltage, SoH scale or labels for the `power_mng_battery_type` codes. The Ah values are therefore
    not used as a capacity ratio or standalone Wh. Hardware reads showed 25.0/23.8531 Ah at
    79–87 % SoC and 16.9251/8.65005 Ah near 2.5 % SoC. A changed next calibration date and
    `battery_status2=0` did not establish a stable completed calibration.
    `battery_ah_capacity` x `battery_voltage` is gross,
    voltage-dependent and ignores module count and health. `battery_stored_energy` and
    `battery_used_energy` are total energy flow per the [RCT serial protocol](../reference/protocol.md).
    Per-tower versus device-wide semantics of `battery_placeholder_0_ah_capacity` and other battery
    registers still need characterization, so unsupported tower combinations stay unavailable. See
    [Hardware Verification](../reference/hardware-verification.md).

**Expert override.** A stored `usable_capacity_wh` (including one seeded from the legacy
`DISPATCH_USABLE_BATTERY_CAPACITY_WH`) stays effective. Saving other limits without the capacity field
keeps the override; an explicit `null` clears it. Without a capacity from either source the plan
reports `battery_state_unavailable`.

`GET /admin/api/energy/planning-devices` reports `battery_capacity_source` as `verified`,
`expert_override` or `unavailable`.

## How the plan is built

Over a dynamic horizon of up to 49 hours at 15-minute resolution the optimizer first simulates the
battery trajectory without grid charging. It then places only the grid energy needed to avoid
undercutting the reserve into the **latest permitted slots**, regardless of earlier cheaper slots,
never exceeding the maximum SoC or the charge-power limit.

The plan covers the remainder of today and, once the required forecasts and spot prices are
available, all of tomorrow in the site's local timezone. The two daily schedules share one battery
trajectory, so tomorrow starts from today's planned state. If tomorrow's spot prices have not been
published, planning stops at the end of today's available data and today's schedule remains visible.
The local-day boundary handles 23-hour and 25-hour daylight-saving days. A missing forecast interval
still ends the usable horizon; the planner never treats missing prices or solar data as zero.

- Reserve and maximum SoC are the Energy Manager's effective target window (configured minimum and
  maximum SoC narrowed to the hard product window), so the plan never proposes a target the Energy
  Manager would reject.
- A charge slot raises the SoC by the commanded battery charge power, independent of house load, as
  a real command would. Round-trip losses are not modelled.
- Scope: grid charging into cheap windows only. No grid export, speculative discharge-to-grid or
  arbitrage cycling.
- Without configured power limits the plan assumes **3 kW** for charging and discharging.
- Each slot carries a reason, for example `forecast deficit, charged as late as
  permitted` or `forecast PV covers demand`.
- The stored spot price is the raw day-ahead price. It never moves charging into an earlier slot; no
  absolute household cost is computed, and grid fees, taxes, levies and supplier margin are not
  included.

### Charge policy, reserve and target

Three things stay separate: the **required energy**, the **permitted power** (hard limit: the static
device limit, lowered by a verified, fresh live limit) and the **preferred power** (an optional,
confirmed range inside it). Charging below the preferred range is not assumed to be gentler, and
nothing about battery lifetime is derived from a few measurements.

| Policy             | Behaviour                                                                                                                                 |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `gentle` (default) | Keeps the hard limits and the preferred range for the target; secures the reserve; reports an unreachable target and the missing energy   |
| `meet_deadline`    | Always keeps the hard limits; stays in the preferred range when possible; otherwise raises power up to the hard limit to reach the target |

| Concept                                        | Kind                                        | Result fields                                   |
| ---------------------------------------------- | ------------------------------------------- | ----------------------------------------------- |
| Reserve                                        | Hard lower bound along the whole trajectory | `reserve_satisfied`, `reserve_shortfall_wh`     |
| Target (`target_soc_percent` at `target_time`) | Optional goal                               | `target_reachable`, `unserved_target_energy_wh` |

The flags are independent. Both policies may exceed the preferred range to secure the reserve
(reported as a limiting reason). Priority: secure the reserve, then preferred range and policy, then
reach a high SoC as late as possible, then few power changes, and only then price and efficiency.

Placement is **as late as permitted**: a cheaper slot further back never wins. The target charge sits
directly before the target time. Partial power is allowed, and neighbouring charge slots are merged
where this keeps all limits.

### Assumptions

Also listed in the plan's `assumptions`:

- The charge power is assumed to be measured at the battery (`power_reference_verified` is `false`).
- No live charge limit is available; the static device limit applies.
- A charge efficiency of 90 % is assumed (not a verified device property) to estimate grid energy:
  grid energy = battery energy / 0.90. It does not reduce the simulated SoC again.
- No preferred power range is configured.

The plan reports four energy values per charge: `commanded_charge_energy_wh` (setpoint times
duration), `battery_terminal_energy_wh`, `stored_energy_delta_wh` (SoC change times usable capacity)
and `grid_charge_energy_wh` (AC draw for charging only, without house load). It also reports
`static_charge_limit_w`, `live_charge_limit_w` (`null` if absent) and `live_limit_available`.

## Energy Manager Off

Off is the factory/default Energy Manager state. While every inverter is Off, Energy Manager forecast
refresh and charging-plan computation are suspended: no spot-market or weather provider call, no
background plan recompute and no replanning. Stored configuration and forecast/history data remain
intact. An Off inverter gets no plan, an existing plan is dropped when the inverter is switched Off,
and switching to Manual or External resumes planning immediately. Spot prices and the solar forecast
are fetched only while at least one inverter is Manual, so a plan for an External inverter can run out
of forecast data. The Charging
plan, Spot Market and Weather tabs are shown together only while at least one inverter is Manual and
are hidden otherwise; External does not count. The charging-plan inverter select offers only Manual
inverters. If one of these three tabs is open when the last Manual inverter leaves Manual, the page
returns to the Inverter tab.

## Replanning

A plan is marked stale when one of these triggers fires. Triggers and thresholds are returned in the
`replan` field of the preview.

| Trigger                                   | Threshold             |
| ----------------------------------------- | --------------------- |
| SoC deviation from the planned trajectory | 5 points              |
| Verified charge limit changed             | 50 W                  |
| Price change                              | 0.01 EUR/kWh          |
| PV or consumption forecast change         | 10 %, at least 250 Wh |
| Planned charge slot delivered less than   | half of its energy    |

## Preview API

| Route                                                    | Use                                                                      |
| -------------------------------------------------------- | ------------------------------------------------------------------------ |
| `GET /admin/api/energy/devices/{device_id}/dynamic-plan` | Admin preview (admin session or read token; separate from the public route) |
| `GET /api/v1/devices/{device_id}/plan`                   | Runtime plan, same policy, stable enums (see [API](../api/endpoints.md)) |

The public route accepts a read token. Admin preview reads accept an admin session or read token;
saving planning limits requires a signed-in admin cookie session and CSRF header. A read/write PAT
cannot change those limits.

The preview route accepts `policy`, and the pair `target_soc_percent` / `target_time` (with UTC
offset), as query parameters. The response carries plan status, `created_at`, `valid_until`, forecast
basis and confidence, horizon, slots (action, target SoC, power, reason), the underlying forecast time
ranges and a preview-only note. It also reports `timezone` and `today` / `tomorrow` objects, each
with a local `date`, `status` (`ok`, `pending`, or `unavailable`) and that day's `slots`. When today's
plan and tomorrow's weather forecast are ready, an unpublished or incomplete tomorrow price curve
gives tomorrow `pending` while today remains `ok`.

### Planner status codes

Missing hard preconditions return a status with HTTP 200, never a 500 or raw hardware detail.

| Status                       | Meaning                                                          |
| ---------------------------- | ---------------------------------------------------------------- |
| `energy_manager_off`         | Inverter is Off; nothing was read or computed                    |
| `battery_state_unavailable`  | No verified battery state or capacity                            |
| `spot_disabled`              | Spot market not set up (no zone saved); waiting does not help    |
| `spot_prices_unavailable`    | Spot market configured, no usable prices yet                     |
| `solar_not_configured`       | Solar forecast missing or incomplete; waiting does not help      |
| `solar_forecast_unavailable` | Solar forecast configured, no usable data yet                    |

### Forecast basis

Consumption history is a preview-quality input, not an availability gate. A fresh device shows a plan
as soon as battery, price and solar preconditions are met.

| Field                           | Values                                                                                                         |
| ------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `forecast_basis`                | `bootstrap_baseline` (configured `baseline_household_load_w`), `history_fallback` (median), `adaptive_history` |
| `consumption_history_available` | whether history exists                                                                                         |
| `forecast_confidence`           | stable enum; low for bootstrap and median fallback                                                             |

Missing consumption history never blocks a plan; a missing usable battery capacity does. The
free-form description in the plan assumptions is not a stable API field.

### BatteryState block

The `battery` block is the battery snapshot the plan was computed from.

| Field                                         | Meaning                                                 |
| --------------------------------------------- | ------------------------------------------------------- |
| `soc_percent`                                 | State of charge                                         |
| `usable_capacity_wh`                          | Evidence-backed automatic or overridden usable capacity |
| `remaining_energy_wh`                         | Usable capacity x SoC / 100, never the nominal total    |
| `max_charge_power_w`, `max_discharge_power_w` | Configured limits                                       |
| `measured_at`                                 | Time of the snapshot                                    |

The block is `null` when no evidence-backed or overridden battery capacity is available
(`battery_state_unavailable`); remaining capacity is never estimated and no extra inverter or
provider query is made.

## Charging plan tab

Basic mode shows the capacity source and the read-only preview ("Dynamic charging plan (Dry-Run
preview)"):

- Header: title with the forecast confidence (not shown for a plan on the configured baseline),
  inverter select and Expert switch.
- Four tiles: Target SoC, Charge power, total plan grid energy and **Next grid charge**. The last tile
  shows the next charge window (or "No grid charging") and one line each for today and tomorrow: the
  number of charging windows, "No grid charging", "Waiting for spot prices" while tomorrow's auction is
  unpublished, or "Not available yet". Below, SoC and remaining/usable energy (or "Not available").
- The schedule as a time-series chart: grid charge power (kW) and target SoC (%). The tooltip shows
  "No grid charging" or "Grid charging" with power and target SoC, plus the reason.
- **Show all intervals**: every interval with Time, Action, Power, Target SoC and Reason. Identical
  adjacent intervals are merged. This table is the text alternative to the chart.
- Purpose is the short form of the planner reason: "Protect battery reserve", "Reach target SoC",
  "Use negative price", "Solar covers demand", "Battery covers demand".
- Below it, the consumption bar chart ([Consumption](consumption.md#daily-consumption-api)).
- The forecast windows (consumption, solar, price) and the note that prices are raw day-ahead prices
  only.

### Loading behaviour

| Situation                                                                                   | Behaviour                                                                                                                                                                                                                                                         |
| ------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Normal                                                                                      | Loads when an inverter is selected, then every 5 minutes and when the browser tab becomes visible; no Refresh button                                                                                                                                              |
| Input only pending (spot prices, solar forecast, consumption model)                         | Rotating "Please wait ..." spinner; the plan is re-requested every 10 s, at most 30 times per status, then the status text with the readiness checklist stays. A new load, a device change or a hidden tab stops the polling; a changed status restarts the count |
| Battery state missing or unverifiable                                                       | Not pending: explanation shows at once, also in Basic mode ("Check that the inverter is connected and reports its battery state and capacity"); plan re-requested quietly                                                                                         |
| Cannot be fixed by waiting (spot market disabled, solar forecast not configured) and errors | Explanatory text with the readiness checklist (battery capacity, spot prices, solar forecast, consumption model, each with a text state such as "disabled in settings")                                                                                           |

Expert mode also shows the checklist, including "Battery data could not be verified automatically.",
below the spinner.

### Expert mode

Expert mode adds **Advanced diagnostics** (Battery capacity: status, source, override; Power limits:
charge, discharge; Battery calibration history; Forecast inputs: consumption, solar, prices) and the
**Battery data override** form for operator-verified charge and discharge power (kW) and usable
capacity (kWh).
It saves through `PUT /admin/api/energy/devices/{device_id}/planning-limits`; an empty capacity clears
the override.

Preview and override work with write access off and do not activate battery control. The Inverter
Setup limits form keeps a stored capacity when its capacity field is empty; that field is visible
only in Expert mode. Capacity is a planner prerequisite, never a prerequisite for manual control.

## Battery diagnostics

### Battery register comparison

`GET /admin/api/energy/devices/{device_id}/battery-characterization` returns cached raw battery
registers with their catalog units, age and freshness, plus the stabilized module count for each
tower. It never reads the inverter on its own. To request a bounded device read, call
`POST /admin/api/energy/devices/{device_id}/battery-characterization/refresh` with a `names` array of
one to four listed numeric or enum registers. A read-only admin token may use both routes; a cookie
session needs its CSRF header for `POST`. A second tower is not probed until its module inventory
confirms that it exists. The result reports raw observations only and never derives usable Wh from
them. The Ah readings remain unsuitable for a current-capacity claim until a completion signal and
stable post-calibration values are verified against the RCT app.

### Battery calibration history

The service currently records no calibration points: a changed Ah reading does not prove that a
calibration completed. Older points derived from the Ah ratio are not shown. The chart stays empty
until a reliable calibration signal is known.

The curve starts at a commissioning date. Enter it yourself; after a battery replacement, enter the
replacement date. Automatic derivation from the inverter's logs is **unverified on hardware** and
switched off (see [Hardware Verification](../reference/hardware-verification.md)).

| Method   | Path                                                                | Effect                                                                                                                                                                                                                                                                                                       |
| -------- | ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `GET`    | `/admin/api/energy/devices/{device_id}/battery-calibration-history` | History, commissioning date and baseline for the inverter's current battery series (`limit` 1 to 5000, default 1200). Local store only, no device I/O. `baseline_unavailable_reason` is `inverter_serial_unknown`, `no_commissioning_date`, `no_measurement` or `battery_replaced` when there is no baseline |
| `PUT`    | `/admin/api/energy/devices/{device_id}/battery-commissioning`       | Sets the manual commissioning date (body `{"commissioned_on": "YYYY-MM-DD"}`, between 2010-01-01 and today; 409 while the inverter serial is unknown, 422 outside the range)                                                                                                                                 |
| `DELETE` | `/admin/api/energy/devices/{device_id}/battery-commissioning`       | Removes the manual date; a derived one (only with the derivation enabled) applies again                                                                                                                                                                                                                      |

All three need an admin session (read-only for `GET`; `PUT` and `DELETE` need the CSRF header).

The dashboard offers the data as selectable widgets (off by default, added through **Edit Widgets**):
the tiles *Usable capacity*, *Capacity vs datasheet*, *Battery cycles*, *Last calibration* and
*Commissioned*, and the *Battery degradation* chart (remaining capacity in % over time, one curve per
inverter serial, starting at the commissioning date when it is known). Without data they show "Serial
unknown", "No data yet" or "No inverter available". A commissioning date derived from the logs is
labelled "derived, unverified".

The *Battery Health* tile combines both: the stored remaining capacity of the latest calibration
point in % (one decimal, not clamped at 100 %) and its basis, current / datasheet usable capacity in
kWh (for example "94.7 %" and "9.82 / 10.37 kWh"). With several inverters it shows one row per
inverter, never an average. Without a calibration point it reads "n/a" with "Awaiting battery
calibration", or "Battery capacity unavailable" when not even the datasheet capacity is known; a
known datasheet capacity alone is the 100 % reference, not a health value.
