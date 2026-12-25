<!-- Parent: ../AGENTS.md -->

# Device work scheduling

**Purpose:** Bound, serialize and drain device operations and periodic reads.

## Entry files

- `serializer.py`: one worker and bounded FIFO per transport endpoint.
- `periodic.py`: per-device periodic registrations and reconnect handling.
- `singleflight.py`: shared caller-triggered reads with a cache recheck.
- `shutdown.py`: ordered RCT shutdown phases and overall deadline.
- `budget.py`: device-work budget accounting.

## Boundaries

- Keep one transaction owner per endpoint and preserve queue admission/cancellation semantics.
- Retain monotonic deadlines and the periodic-teardown reserve during shutdown.
- Restore battery dispatch before transport teardown and stop accepting new work during drain.
- Count only completed periodic deregistration; failed teardown must remain observable.
- Signal installation belongs to the HTTP runner, not a second handler in this package.

## Owning tests

Paths are repository-root-relative: `tests/test_shutdown_properties.py`,
`tests/test_periodic_properties.py`, `tests/test_singleflight_properties.py`,
`tests/test_budget_and_liveness.py`, `tests/test_write_commit_properties.py`.
