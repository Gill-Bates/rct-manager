<!-- Parent: ../AGENTS.md -->

# Battery dispatch

**Purpose:** Execute and recover bounded battery-control operations.

## Entry files

- `controller.py`: dispatch state machine, guarded writes and restoration.
- `gating.py`: deadband and write-interval suppression.
- `soc_policy.py`: per-device conversion of business targets to device SoC targets.
- `live_limit.py`: live charge-limit freshness and clamping contract.
- `store.py`: encrypted, crash-durable dispatch intent and device configuration.

## Boundaries

- Preserve intent and snapshot persistence before hardware-changing sequences.
- Restore and confirm device state before reporting idle or handing control back.
- Keep raw writes serialized against dispatch ownership; cancellation must finish protected sequences.
- Retain capability, sign, telemetry-freshness and static/live power-limit checks.
- Preserve authenticated records, transaction durability and rejection of incompatible schemas.

## Owning tests

Paths are repository-root-relative: `tests/test_dispatch_core.py`,
`tests/test_dispatch_live_limit.py`, `tests/test_dispatch_hold.py`,
`tests/test_dispatch_capabilities.py`, `tests/test_soc_target_policy.py`.
