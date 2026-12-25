<!-- Parent: ../AGENTS.md -->

# Device gateways

**Purpose:** Adapt vendor-neutral device and battery ports to RCT transport and catalogue data.

## Entry files

- `base.py`: neutral device readings, status and write/action outcomes.
- `rct.py`: RCT metric access through shared endpoint and serializer bindings.
- `rct_history.py`: daily-consumption history and commissioning-date proxy.
- `rct_dispatch.py`: RCT implementation of the battery dispatch port.
- `energy_readings.py`: cache-backed business readings and sign/unit conversion.

## Boundaries

- Use public protocol codecs/catalogue and history query, hygiene and paging APIs.
- Keep RCT daily grouping, local-clock interpretation and plausibility ceilings in the adapter.
- A commissioning proxy is not a proven installation date; preserve completeness checks and overrides.
- Preserve cache freshness and sign conventions; do not infer missing hardware capabilities.
- Device load goes through endpoint serialization, not new sockets or parallel write paths.

## Owning tests

Paths are repository-root-relative: `tests/test_values_properties.py`,
`tests/test_consumption_history.py`, `tests/test_battery_commissioning.py`,
`tests/test_energy_readings.py`, `tests/test_write_path.py`.
