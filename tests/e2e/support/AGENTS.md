<!-- Parent: ../AGENTS.md -->

# tests/e2e/support/ — Browser fixtures and helpers

**Purpose:** Shared simulated gateway setup, page readiness, mocks and observation helpers.

## Key files

- `fixtures.mjs` exports the Playwright test/expect fixtures, gateway modes and authenticated pages.
- `gateway.mjs` starts/stops gateways and seeds admin state.
- `fresh.mjs` isolates gateways for stateful specs; `dashboard.mjs` supports dashboard interactions.
- `energy-mocks.mjs` and `energy-setup.mjs` support energy-specific scenarios.
- `settle.mjs` waits for fonts and stable layout; `timing.mjs` supports timing scenarios.
- `problems.mjs` collects browser problems for owning specs.

## Working rules

- Preserve fixture scope, gateway ownership and teardown; stop only processes the fixture started.
- Keep per-test contexts fresh and reset mutable gateway state when a test changes it.
- Reuse state-based readiness helpers rather than fixed sleeps or network-idle waits on SSE pages.
- Mock only the boundary a scenario needs and keep mock payloads aligned with actual API shapes.
- Do not erase genuine console/network errors or weaken geometry checks to obtain a passing result.
- Shared-helper changes reach every importing spec; identify those consumers before choosing checks.
- Keep storage state, logs and artifacts in task-specific external temporary directories.

Execution follows `../playwright.config.mjs` and the parent instructions, including the root heavy-run wrapper.
Helper inspection alone provides no browser/runtime verification.
