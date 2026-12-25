<!-- Parent: ../AGENTS.md -->

# tests/e2e/ — Browser contracts

**Purpose:** Playwright specifications for administration workflows, layout and connection behavior.

## Key files and seams

- `playwright.config.mjs` discovers the local spec files and selects browser/theme projects.
- `support/fixtures.mjs` owns the worker gateway and fresh authenticated page fixtures.
- `support/fresh.mjs` gives stateful specs their own gateway instead of mutating the shared worker instance.
- `support/gateway.mjs`, `run_server.py` and `fake_inverter.py` provide isolated simulated services.
- `admin_flow.mjs` and `harness.mjs` are existing standalone-driver support, not the Playwright config.
- `admin-settings-form.spec.mjs`, `admin-auth.spec.mjs` and `listener-restart.spec.mjs` own those workflows.

## Working rules

- Reuse the existing support fixtures and choose the gateway mode appropriate to the contract.
- Keep mutable state isolated; a fresh browser context alone does not reset a worker's gateway state.
- Wait on observable page/API/geometry state; do not add waitForTimeout, retries or timeout increases.
- Preserve mocks' evidence boundary: simulated hardware and routed responses are not live-device proof.
- Keep authentication state and failure artifacts outside the repository; never commit session cookies.
- Use the pinned repository Playwright installation; do not fetch tools or install host browsers opportunistically.

## Execution and evidence

`package.json` supplies test:e2e and test:e2e:list with this configuration.
Run heavy local selections through `tools/run-limited.sh` from the repository root.
RCT_E2E_BROWSERS and RCT_E2E_SCHEMES select projects; RCT_E2E_OUTPUT, RCT_E2E_JUNIT and RCT_E2E_JSON
select artifact/report locations. Preserve configured budget, zero retries and project selection validation.
Report the selected specs, engines, tested state and actual outcome; a server start is not a passed suite.
No browser execution is required solely to validate directory instructions.
