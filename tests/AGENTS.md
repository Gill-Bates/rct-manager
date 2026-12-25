<!-- Parent: ../AGENTS.md -->

# tests/ — Application and tooling checks

**Purpose:** Python contracts/properties/integration checks, Node script checks and browser E2E tests.

## Shared setup and owners

- `conftest.py` isolates Settings environment variables and provides `ManualClock`, `AutoClock` and `clock`.
- Its test-only Argon2 setup lowers cost for temporary stores and restores the production hasher afterward.
- `api_helpers.py` and `fakes.py` provide existing API and transport doubles.
- `fixtures/` holds protocol/catalogue/planning inputs; `js/` and `e2e/` have separate runner contracts.
- `test_admin_ui.py`, `test_admin_design_rules.py` and `test_dashboard_widget_registry.py` inspect UI sources too.
- `test_structure_smoke.py` asserts ownership/security boundaries; `test_private_wheels.py` owns wheel contracts.

## Working rules

- Use pytest configuration from `pyproject.toml`: Python 3.14, testpaths tests and automatic asyncio mode.
- Extend the existing owner at the lowest layer that proves the changed behavior; avoid duplicate cases.
- Use `ManualClock` for deadline/wall-clock separation and existing doubles for deterministic inputs.
- Keep time progression, async completion and cleanup observable; do not hide races with longer waits.
- Keep fixture credentials isolated and never use a live inverter, operator database or secret as test input.
- Preserve assertion strength and test boundaries; do not add retries or raise timeouts to mask failures.
- Look for tests that read shipped files, not only callers of the changed implementation.

## Execution and evidence

From the repository root, focused Python checks use uv run --no-sync pytest with the affected selection.
Heavy local pytest, Node and Playwright runs use `tools/run-limited.sh`; do not duplicate an active run.
Redirect disposable caches/data/reports outside the repository and preserve other sessions' processes.
`package.json` owns Node/Playwright scripts. Distinguish unit, simulated integration, browser and live evidence.
Documentation-only edits require static claim/reference checks, not mandatory application execution.
