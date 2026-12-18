# Development Setup

The packages `gillbates-rct-protocol` and `gillbates-rct-history` come from the private repository
`Gill-Bates/python-libraries` and are pinned by git tag in `pyproject.toml`; `uv.lock` pins the rest.
Installing needs `git`, [uv](https://docs.astral.sh/uv/) and a token with read access to that
repository (`RELEASE_TOKEN` in CI, BuildKit secret `python_libraries_token` when building the wheels).
CI builds the compiled wheels once per run and architecture (`docker/Dockerfile.wheels`) from the commits
in `uv.lock`; the artifact holds `wheels/`, `checker/` and `SHA256SUMS`. The test job and the release image
verify it with `tools/private_wheels.py verify` and install those same wheels, so what is tested is what ships.
Locally, store git credentials once, for example with `gh auth setup-git`.

```sh
uv sync --extra dev
source .venv/bin/activate
```

After a change to the dependencies in `pyproject.toml`, run `uv lock`; CI fails on a stale
`uv.lock` (`uv lock --check`). Never edit the lock by hand.

## Checks

```sh
ruff check .
python -m pytest -q -n auto   # parallel (pytest-xdist), as in CI
python -m app validate
```

`validate` needs `HMAC_SECRET` (copy `settings.env.example` to `settings.env` or pass it in the
environment). Tests live in `tests/`; `pytest` runs with `asyncio_mode = "auto"`, property tests use
`hypothesis`.

## Browser E2E (manual)

`tests/e2e/admin_flow.mjs` drives the administration GUI with Playwright against an isolated
database and a simulated inverter (`tests/e2e/run_server.py`, `tests/e2e/fake_inverter.py`); it is
not part of `pytest` or CI. Playwright must be installed outside the repository:

```sh
PLAYWRIGHT_DIR=<dir with node_modules/playwright> PYTHON=.venv/bin/python \
  node tests/e2e/admin_flow.mjs <artifact-dir>
```

The driver reads the one-time admin password from the `One-time password:` line of the first-start
banner of its own test server. `BROWSER` (`chromium`, `webkit`, `firefox`), `VIEWPORT_WIDTH` and
`COLOR_SCHEME` (`light`, `dark`) select the matrix cell.

## Run locally

```sh
set -a && . ./settings.env && set +a && python -m app
```

## Build the documentation

The docs toolchain is the `docs` extra in `pyproject.toml`:

```sh
uv sync --extra docs
mkdocs serve -f docs/mkdocs.yml
mkdocs build -f docs/mkdocs.yml --strict -d /tmp/rct-site
```

## Continuous integration

| Workflow | Purpose |
| --- | --- |
| `.github/workflows/ci.yml` | calls `gate.yml`: the `gillbates-*` wheels (built once per architecture, secret `RELEASE_TOKEN`), then ruff and pytest (public dependencies from the hashed `uv export` of `uv.lock`, wheels only; the private packages from the verified wheel artifact), actionlint, shellcheck, `docker build --check`, manifest checks, source scan (Trivy CLI from `tools/install_trivy.py`: secrets and misconfiguration, verdict from `tools/trivy_report.py`) |
| `.github/workflows/security.yml` | weekly Trivy rescan of the published `giiibates/rct-manager:latest` image by platform digest (each expected platform exactly once), complete report and verdict from `tools/trivy_report.py`, read-only |
| `.github/workflows/docs-build.yml` | strict docs build, link check, Trivy scan (complete report, verdict from `tools/trivy_report.py`), deploy to GitHub Pages from `main` |
| `.github/workflows/release.yml` | tag-driven: validates the tag against `pyproject.toml`, builds native `linux/amd64` + `linux/arm64` images from the wheels the gate built and tested in the same run, smoke-tests and scans each by image ID, pushes it only while the tag still names that ID, builds the multi-arch index from the push digests on Docker Hub (`giiibates/rct-manager`), attests the index digest (own job), adds an SBOM and creates the GitHub Release with the scan verdicts |

Push a tag `v<version>` matching `[project].version` in `pyproject.toml` to trigger a release;
`docker/build.sh` stays the separate manual path for a local build or a push to a private
registry (see [Docker](../getting-started/docker.md)).
