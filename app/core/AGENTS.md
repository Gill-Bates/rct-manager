<!-- Parent: ../AGENTS.md -->

# Core configuration and contracts

**Purpose:** Shared settings, time sources, error types and product limits.

## Entry files

- `config.py`: settings validation, device identities and configuration loading.
- `clock.py`: wall-clock and monotonic time port.
- `errors.py`: application exceptions shared across adapters.
- `limits.py`: common bounds used by planning and execution.

## Boundaries

- Preserve configuration-source precedence and the separation of operator settings from tuning.
- Keep endpoint identity normalization and duplicate-device validation consistent.
- Use monotonic time for deadlines and timezone-aware values for wall-clock records.
- Check planning and execution consumers together when changing a shared safety limit.
- Configuration changes must retain non-loopback consent and shutdown-budget validation.

## Owning tests

Paths are repository-root-relative: `tests/test_config_validation.py`,
`tests/test_contract_properties.py`, `tests/test_shutdown_properties.py`.
