<!-- Parent: ../AGENTS.md -->

# Public API routers

**Purpose:** Map HTTP requests to the runtime's device, dispatch and planning ports.

## Entry files

- `health.py`: token-free liveness and authenticated device-readiness responses.
- `values.py`: single and batch metric reads.
- `writes.py`: metric writes and device actions.
- `energy.py`: Energy Manager status and commands.
- `plan.py`: read-only charging plans and active-slot responses.

## Boundaries

- Use the runtime and security dependencies; do not import the RCT gateway adapter.
- Keep write routes registered while disabled and enforce their live request-time gates.
- Preserve role, allowlist, value-validation and device-control ownership checks.
- Keep public problem responses and partial-batch results consistent with the API models.
- Plan reads must not become implicit hardware commands.

## Owning tests

Paths are repository-root-relative: `tests/test_api_examples.py`,
`tests/test_write_path.py`, `tests/test_dispatch_api.py`, `tests/test_energy_api.py`,
`tests/test_plan_api.py`, `tests/test_structure_smoke.py`.
