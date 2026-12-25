# Development Setup

Use Python 3.14 (the project currently requires `>=3.14,<3.15`).

The `gillbates-*` packages come from the private repository
`Gill-Bates/python-libraries` and are pinned by git tag in `pyproject.toml`; `uv.lock` pins the rest.
Installing needs `git`, [uv](https://docs.astral.sh/uv/) and a token with read access to that
repository (`RELEASE_TOKEN` in CI, BuildKit secret `python_libraries_token` when building the wheels).
CI builds the compiled wheels once per run and architecture (`docker/Dockerfile.wheels`) from the commits
in `uv.lock`; the artifact holds `wheels/`, `checker/` and `SHA256SUMS`. The test job and the release image
verify it with `tools/private_wheels.py verify` and install those same wheels, so what is tested is what ships.
Locally, store git credentials once, for example with `gh auth setup-git`.

```sh
uv sync --locked --extra dev
source .venv/bin/activate
```

After a change to the dependencies in `pyproject.toml`, run `uv lock`; CI fails on a stale
`uv.lock` (`uv lock --check`). Never edit the lock by hand.

## Checks

```sh
uv run --no-sync ruff check .
tools/run-limited.sh uv run --no-sync python -m pytest -q -n auto
uv run --no-sync python -m app validate
```

`validate` checks configuration, the object registry and the write allowlist without contacting an
inverter. Local startup creates `HMAC_SECRET` in `settings.env` if needed. Tests live in `tests/`;
`pytest` runs with `asyncio_mode = "auto"`, property tests use
`hypothesis`.

## Browser E2E

The Playwright suite in `tests/e2e/` drives the administration GUI against an isolated database and a
simulated inverter. It is not part of `pytest` or the release gate; the `browser` job of
the CI workflow runs it. It needs Node.js 22 or newer and the dev
dependencies from `package.json`.

```sh
npm ci --ignore-scripts
tools/run-limited.sh npx playwright test --config tests/e2e/playwright.config.mjs --project chromium
```

`tools/run-limited.sh npm test` runs the Node unit tests within the shared local resource budget.
Use the wrapper for full Python, Node and Playwright runs; select affected tests while implementing.
The header of `tests/e2e/playwright.config.mjs` lists the
environment variables (browsers, color schemes, workers, output and reports).

`tests/e2e/admin_flow.mjs` and `harness.mjs` are the superseded walkthrough; nothing runs them.

## Run locally

```sh
uv run --no-sync python -m app
```

## Build the documentation

The docs toolchain is the `docs` extra in `pyproject.toml`:

```sh
uv sync --locked --extra docs
cp CHANGELOG.md docs/changelog.md && cp LICENSE docs/license.md
uv run --no-sync python tools/docs_nav_check.py
uv run --no-sync zensical serve --config-file zensical.toml
uv run --no-sync zensical build --config-file zensical.toml --strict --clean
```

## Continuous integration

| Workflow | Purpose |
| --- | --- |
| `.github/workflows/ci.yml` | calls `gate.yml`: the `gillbates-*` wheels (built once per architecture, secret `RELEASE_TOKEN`), then Ruff, pytest and Node unit tests (public Python dependencies from the hashed `uv export` of `uv.lock`, wheels only; the private packages from the verified wheel artifact), actionlint, shellcheck, `docker build --check`, manifest checks, source scan (Trivy CLI from `tools/install_trivy.py`: secrets and misconfiguration, verdict from `tools/trivy_report.py`); separate advisory browser jobs |
| `.github/workflows/docs-build.yml` | strict docs build, link check, Trivy scan (complete report, verdict from `tools/trivy_report.py`), deploy to GitHub Pages from `main` |
| `.github/workflows/release.yml` | tag-driven: validates the tag against `pyproject.toml`, builds native `linux/amd64` + `linux/arm64` images from the wheels the gate built and tested in the same run, smoke-tests and scans each by image ID, pushes it only while the tag still names that ID, builds the multi-arch index from the push digests on Docker Hub (`giiibates/rct-manager`), attests the index digest (own job), adds an SBOM and creates the GitHub Release with the scan verdicts |

Push a tag `v<version>` matching `[project].version` in `pyproject.toml` to trigger a release;
`docker/build.sh` stays the separate manual path for a local build or a push to a private
registry (see [Docker](../getting-started/docker.md)).
