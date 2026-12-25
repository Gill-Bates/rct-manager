<!-- Parent: ../AGENTS.md -->

# Energy management

**Purpose:** Translate business energy modes into safe dispatch ownership and commands.

## Entry files

- `manager.py`: Energy Manager mode transitions and handback.
- `readings.py`: business readings and their availability/freshness contract.
- `plan_handoff.py`: gated handoff from an active plan slot to the manager.
- `soc_window.py`: effective target window shared with planning.
- `characterization.py`: measured battery characterization data.

## Boundaries

- Keep device writes in dispatch; business actions must pass its safety and restore checks.
- Preserve the default-disabled plan handoff and per-device command deduplication.
- Do not report successful handback while dispatch still requires restoration.
- Keep unavailable measurements distinct from numeric zero and retain freshness metadata.
- Preserve persisted mode authentication and the shared planner/executor SoC window.

## Owning tests

Paths are repository-root-relative: `tests/test_energy_manager.py`,
`tests/test_energy_plan_handoff.py`, `tests/test_energy_store.py`,
`tests/test_energy_readings.py`, `tests/test_characterization.py`.
