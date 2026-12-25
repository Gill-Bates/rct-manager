# Endpoints

| Method | Path                                                                       | Token          | Purpose                                                                                                           |
| ------ | -------------------------------------------------------------------------- | -------------- | ----------------------------------------------------------------------------------------------------------------- |
| GET    | `/health`                                                                  | no             | Liveness; 503 once the shutdown has begun                                                                         |
| GET    | `/metrics`                                                                 | yes by default | Prometheus text format, never touches a device; 404 until the endpoint is enabled                                 |
| GET    | `/docs`, `/openapi.json`                                                   | no             | Swagger UI and OpenAPI document; only with documentation enabled (`DOCS_PUBLIC`, GUI **Settings**), otherwise 404 |
| GET    | `/api/v1/readiness`                                                        | yes            | Readiness per device                                                                                              |
| GET    | `/api/v1/metrics`                                                          | yes            | Metric list from the object registry                                                                              |
| GET    | `/api/v1/devices`                                                          | yes            | Configured devices                                                                                                |
| GET    | `/api/v1/devices/{device_id}/metrics`                                      | yes            | Several metrics, partial success                                                                                  |
| GET    | `/api/v1/devices/{device_id}/metrics/{metric_name}`                        | yes            | One metric                                                                                                        |
| PUT    | `/api/v1/devices/{device_id}/metrics/{metric_name}`                        | read/write     | Write a metric (write access required)                                                                            |
| POST   | `/api/v1/devices/{device_id}/actions/{action_name}`                        | read/write     | Trigger an action variable (write access required)                                                                |
| POST   | `/api/v1/devices/{device_id}/battery/dispatch`                             | read/write     | Start or atomically replace grid charging or load-following discharge                                             |
| GET    | `/api/v1/devices/{device_id}/battery/dispatch`                             | read/write     | Read the current dispatch and restore state                                                                       |
| DELETE | `/api/v1/devices/{device_id}/battery/dispatch`                             | read/write     | Stop dispatch and restore the previous inverter settings                                                          |
| GET    | `/api/v1/devices/{device_id}/energy`                                       | read/write     | Energy Manager state, readings, target window and action availability                                             |
| POST   | `/api/v1/devices/{device_id}/energy/command`                               | read/write     | One business action: charge, discharge, hold, auto                                                                |
| GET    | `/api/v1/devices/{device_id}/plan`                                         | yes            | Current read-only charging plan; `available=false` when none is valid                                             |
| GET    | `/api/v1/devices/{device_id}/consumption/day`                              | yes            | Consumption of one day, see [Daily consumption](#daily-consumption)                                               |
| GET    | `/api/v1/devices/{device_id}/consumption/days`                             | yes            | Consumption of a date range (at most 60 days)                                                                     |
| GET    | `/api/v1/vendor/rct/objects`, `/transports`, `/devices/{device_id}/slaves` | read/write     | RCT diagnostics                                                                                                   |

`/metrics` (Prometheus) and `/api/v1/metrics` (metric list) are different on
purpose.

!!! note "Vendor diagnostics are off"
    The vendor routes answer 404 in a standard installation and cannot be
    enabled by configuration. Likewise the write, dispatch and Energy Manager routes answer 404 `write_disabled`
    while write access is off in the GUI; switching it takes effect at once.

## Charging plan

`GET /api/v1/devices/{device_id}/plan` never sends a command. Besides the slots and `data_age`,
a plan carries two optional, stable enum fields that tell a consumer how far the consumption
input can be trusted. Both are absent when the plan has no such information, and new values
would be additive.

| Field                 | Value                | Meaning                                                                  |
| --------------------- | -------------------- | ------------------------------------------------------------------------ |
| `forecast_basis`      | `bootstrap_baseline` | No usable consumption history; a configured flat baseline load           |
|                       | `history_fallback`   | Thin history; a median of the stored history                             |
|                       | `adaptive_history`   | Sufficient history; the adaptive profile                                 |
| `forecast_confidence` | `low`                | Baseline or fallback forecast (`bootstrap_baseline`, `history_fallback`) |
|                       | `normal`             | Sufficient, well-covered history (`adaptive_history`)                    |

```json
{"available": true, "forecast_basis": "history_fallback", "forecast_confidence": "low", "...": "..."}
```

## Reading values

```sh
curl -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8000/api/v1/devices/main/metrics?names=battery_soc,inverter_state"
```

- Without `names` the request returns all preselected metrics and is exempt
  from the batch limit; explicit `names` are limited to 32.
- A partial success answers 200 with an `errors` list; a batch without a single
  value fails with 502 `device_unavailable`.
- `fresh=true` forces a device read instead of using the cache. It requires an
  explicit `names` list (at most 8 entries); without `names` the request is
  rejected with 422 `invalid_request`. Periodically delivered metrics are read from the device
  as well. A recoverable device-read failure may still return a retained value with `source=cache`,
  `freshness=cached` and `stale_reason`; check these fields and `age_seconds` before treating it as
  a new observation.
- `stale` and `stale_reason` mark a cached value that could not be refreshed.

## Writing values

```sh
curl -X PUT -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"value": 80}' \
  "http://127.0.0.1:8000/api/v1/devices/main/metrics/<metric_name>"
```

- Needs write access enabled in the GUI, a `read/write` token and a metric approved on the
  **Inverters** page (stored in `data/rct.db`).
- The body is `{"value": <scalar>}`; unknown fields are rejected.
- The value is always named in the unit the metric reports on read. For a metric the catalog
  scales (`battery_soc_target` is given in percent, the device holds a ratio) the gateway converts
  it back before sending, so `{"value": 80}` and `{"value": 80.0}` write the same value.
- The result reports `readback_value` and `confirmed`. If the value was sent
  but could not be confirmed, the request fails with 502
  `write_outcome_unknown`.
- A battery-dispatch control register answers 409 `dispatch_register_locked` while the inverter is
  under dispatch or its Energy Manager mode is not Off.
- Metrics that are actions answer 409 `metric_is_action`; use
  `POST /api/v1/devices/{device_id}/actions/{action_name}` with the same body.
  The protocol has no execution feedback, so `action_confirmed` is always
  `false` and the response carries an `action_note`.

## Readiness

`GET /api/v1/readiness` answers 200 with `ready: true` when every device is in a
ready state, and 503 `not_ready` (with a `devices` member) otherwise.

## Battery dispatch

Battery dispatch is available only when write support is enabled, all four `power_mng_*`
registers are approved on the **Inverters** page, and the device's required capabilities for the
requested mode are verified (or its engineering mode is on) — see
[Battery dispatch capabilities](../energy/battery-control.md#capability-gates-and-evidence). A device with an
unverified required capability answers `409 dispatch_unverified`, naming the missing
capabilities. Starting a dispatch when the device's control snapshot could not be read freshly
enough answers `503 dispatch_snapshot_stale`; retry. A persisted dispatch record that cannot be
read back (corrupt or incomplete) answers `503 dispatch_record_corrupt` for that device only —
other devices keep operating normally.

Grid charging:

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"mode":"charge_from_grid","target_soc_percent":80,"max_power_w":3000,"valid_until":"2026-10-05T23:00:00+02:00"}' \
  http://127.0.0.1:8000/api/v1/devices/main/battery/dispatch
```

Load-following discharge:

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"mode":"discharge_to_load","target_soc_percent":20,"max_power_w":5000,"valid_until":"2026-10-05T23:00:00+02:00"}' \
  http://127.0.0.1:8000/api/v1/devices/main/battery/dispatch
```

- `max_power_w` is an upper bound and is clamped to the configured device limit.
- `discharge_to_load` reduces the setpoint immediately when the grid is exporting; deadband and write interval do not delay the cut.
- `valid_until` is mandatory and must include a timezone offset. The service also caps it at six hours.
- A second `POST` replaces the active operation. Set `expected_operation_id` for compare-and-swap semantics.
- `DELETE` first requests 0 W and then restores the captured pre-dispatch register values.
- `FAULT_RESTORE_PENDING` means restoration could not be confirmed. New dispatches remain blocked until restore succeeds.
- `export_to_grid` is reserved but currently returns `409 dispatch_mode_unavailable`.
- `POST` and `DELETE` require the Energy Manager mode to be Off. Manual or External owns the
  inverter and rejects low-level mutations with `409 dispatch_register_locked`; `GET` remains
  available. Use the owning mode's Energy Manager action to stop its command.
- `hold` is a valid `mode` as well: it pins the battery at 0 W under our control, omits
  `target_soc_percent`, requires `max_power_w: 0` and a timezone-aware `valid_until`, and is gated per
  device like every other mode. It is
  **not verified on hardware** — see [Hardware Verification](../reference/hardware-verification.md).

## Energy Manager

Business-level control in front of battery dispatch, available while the operator has set the inverter
to mode **External**: one action (`charge`, `discharge`, `hold`,
`auto`) plus `target_soc_percent` where needed. Actions, errors and readings are described in
[Battery Control](../energy/battery-control.md).

```sh
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"action":"charge","target_soc_percent":80}' \
  http://127.0.0.1:8000/api/v1/devices/main/energy/command
```

- `409 energy_manager_off` - the inverter is switched off; an operator selects a mode in the admin GUI (the public API cannot).
- `409 energy_manager_not_external` - the inverter is in Manual mode, which only the admin GUI may command; an operator must switch it to External.
- The status carries `mode` and `accepts_commands_from`; `armed` is derived (`mode != "off"`). The expert
  endpoint `/battery/dispatch` above permits mutations only while the Energy Manager mode is Off.
- `409 energy_action_unavailable` - the action is not available right now, for example after its register approvals were revoked.

## Daily consumption

`GET /api/v1/devices/{device_id}/consumption/day?date=YYYY-MM-DD` and
`GET /api/v1/devices/{device_id}/consumption/days?from=YYYY-MM-DD&to=YYYY-MM-DD` (at most 60 days)
return the resolved consumption per local calendar day of the site time zone (reported as `timezone`).
They read the local store only and never access the device. `source` is `local_measured`
(15-minute profile available), `inverter_history` (day total only, `profile_available` false) or
`unavailable` (`energy_wh` is null; the running day is always unavailable).
