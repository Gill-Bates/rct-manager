<!-- Parent: ../AGENTS.md -->

# docs/reference/ — Protocol and hardware reference

**Purpose:** Preserve protocol context, transport diagnostics and scoped hardware observations.

## Key files

- `protocol.md`: catalogue and value semantics.
- `transport-diagnostics.md`: counters, frames and timeout investigation.
- `hardware-verification.md`: verification matrix and device-specific observations.
- `6707-RCT-Power-Serial-Communication-Protocol.pdf`: bundled protocol reference.

## Contracts and checks

- Compare protocol statements with the locked package contract and `../../app/gateway/` adapters.
- Transport counters and receive behavior are owned by `../../app/transport/`.
- Keep model, firmware, timestamp interpretation and observation scope explicit in hardware evidence.
- Do not generalize one device's calibration or capacity readings into a supported capability.
- Diagnostic instructions reference `../../tools/probe_consumption_history.py` and
  `../../tools/diagnostics/rct_battery_probe.py`; both require explicit authorization for a real target.
- Preserve the single-connection boundary and distinguish normal READ from invasive periodic registration.
- Validate references and parent site navigation; simulated tests are not real-device verification.
