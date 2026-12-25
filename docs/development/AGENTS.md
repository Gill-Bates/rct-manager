<!-- Parent: ../AGENTS.md -->

# docs/development/ — Contributor guides

**Purpose:** Explain source setup and consumption-forecast behavior for contributors.

## Key files

- `setup.md`: environment setup, focused checks, browser E2E and documentation commands.
- `consumption-forecast.md`: forecast rules, scenarios and limitations.
- `architecture.md`: existing architecture notes, excluded from site publication.

## Contracts and checks

- Compare setup commands with `../../pyproject.toml`, `../../package.json` and `../../tools/run-limited.sh`.
- Keep interpreter and dependency guidance consistent with the manifest and current CI, not calendar assumptions.
- Forecast behavior belongs to `../../app/optimizer/consumption.py` and `../../app/optimizer/adaptive.py`;
  scenario evidence has owners in `../../tests/test_consumption_forecast.py` and `../../tests/test_consumption_adaptive.py`.
- Distinguish simulated scenarios from real-device observations.
- Do not publish the excluded architecture page by adding it to navigation or weakening exclusion rules.
- Keep contributor progress, investigation output and pending checks outside reader guides.
- Preserve the parent site's source, rendering and link checks for guide changes.
- Commands described here do not authorize installs, heavy suites or live hardware runs.
