<!-- Parent: ../AGENTS.md -->

# tests/js/ — Node script contracts

**Purpose:** node:test suites for handwritten administration scripts and workflow source contracts.

## Existing owners

- `admin-bootstrap-global.test.js` covers administration bootstrap/global behavior.
- `admin-settings-export.test.js` covers TSDB draft, payload and cache projection behavior.
- `admin-dashboard-poll.test.js` covers dashboard polling; `dashboard-widgets.test.js` covers widgets.
- `admin-energy-controls.test.js` and `admin-energy-setup.test.js` cover energy UI logic.
- `theme.test.js` covers theme logic; `workflow-contracts.test.js` covers workflow source contracts.

## Working rules

- Follow existing CommonJS node:test and node:assert/strict conventions, not Jest or Vitest.
- Existing owners read shipped scripts and execute them in Node VM contexts with explicit stubs.
- Preserve script order/global dependencies in harnesses; avoid testing a different copied implementation.
- Restore owned globals/timers and use deterministic async state rather than elapsed-time sleeps.
- Extend the existing owner for a durable behavior; do not add duplicate structural assertions.
- Keep mocks aligned with DOM/API contracts and keep security/error assertions intact.

## Execution and evidence

`package.json` defines npm test as node --test over the local test-file glob, and test:local uses
`tools/run-node-tests.mjs`. Select an owning file directly for a narrow Node check.
Heavy local runs go through `tools/run-limited.sh` from the repository root.
These tests do not launch a browser or prove rendered layout/accessibility; those owners are in `tests/e2e/`.
Documentation-only changes need static checks rather than a new mandatory Node run.
