<!-- Parent: ../AGENTS.md -->

# Application

**Purpose:** RCT device access, public HTTP APIs, energy control and metrics export.

## Entry files

- `__main__.py`: command-line entry point for serving and validating configuration.
- `api/app_factory.py`: application assembly and resource lifecycle.
- `api/server.py`: HTTP runner and signal-driven application drain.
- `gateway/base.py`: vendor-neutral device access contract.

## Boundaries

- Keep HTTP adapters separate from protocol, transport and hardware-control implementation.
- Application assembly owns wiring; domain modules expose their ports and results to callers.
- Preserve RCT plausibility limits, device ownership and recovery around public package APIs.
- Keep resource cleanup and persisted-state contracts intact when changing lifecycle wiring.

## Owning tests

Paths are repository-root-relative: `tests/test_structure_smoke.py`,
`tests/test_server.py`, `tests/test_config_validation.py`, `tests/test_write_path.py`.
