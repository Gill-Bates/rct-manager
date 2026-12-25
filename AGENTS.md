# rct-manager

`pyproject.toml` declares the application version and dependencies. `uv.lock` records the resolved
set for CI and Docker. The application is MPL-2.0. The compiled `gillbates-*` releases are
proprietary.

## Directory guidance

Each directory containing tracked project files has an `AGENTS.md` with its local responsibilities,
entry points and verification owners. Read the root rules and the guidance along the path to a file
before changing it. Child files add local context; they do not duplicate or override root safety,
dependency or authorization rules. Keep their references current when their owning code changes.

| Directory | Responsibility |
| --- | --- |
| `app/` | Backend, hardware adapters, scheduling, persistence and web UI; each component has local guidance. |
| `tests/` | Python contracts, Node tests, Playwright specs, support and fixtures. |
| `tools/` | Build verification, release tooling, test budgets and explicitly authorized diagnostics. |
| `docker/` | Runtime and wheel images, local verified publication, entrypoint and Compose. |
| `docs/` | Zensical reader documentation, references and site assets. |
| `grafana/` | QuestDB dashboard assets; no live publication is implied. |
| `.github/` | Workflows, runner configuration, repository assets and maintained review notes. |

Generated dependencies, caches, build outputs, local data and ignored session state are not part of
this hierarchy. Agent guidance must not enter runtime images, Python package data or the reader site.

## Private package integration

The private distributions come from `Gill-Bates/python-libraries`, under `packages/`. When its local
checkout is available at `/opt/python-libraries`, read its `AGENTS.md` before working on package
integration. Compare APIs at the exact source commits recorded in `uv.lock`, not the current checkout.
Keep release tags in dependency declarations and resolved commits in the lockfile; preserve both
unless a dependency update is requested.

Use documented public package APIs instead of parallel generic implementations. Keep RCT-specific
orchestration, metric grouping, plausibility limits and hardware safety in the application. Do not
remove a required package merely because its integration is missing, copy private implementations
into the application, or change producer sources as part of a consumer-only task.

Current responsibilities:
- `gillbates-rct-protocol` owns frames, parsing, value codecs and the shipped object catalogue.
- `gillbates-rct-history` owns history query encoding, point hygiene and backward paging.
- The InfluxDB and QuestDB clients own their respective line-protocol formatting; the application
  selects the backend and preserves float columns, tag grouping and durable delivery records.
- `gillbates-tsdb-sqlite` owns internal metrics storage and the external delivery FIFO; its private
  dependency on `gillbates-sqlite-toolkit` must match the locked package metadata.
- `gillbates-shutdown-handler` owns signal registration and restoration. The application owns the
  ordered RCT shutdown phases and stops new export starts and watchdog restarts when shutdown begins.
- `gillbates-watchdog` supervises metrics export only. Do not extend automatic restarts to hardware,
  dispatch or transport jobs without evaluating their safety contracts. Export hang detection is not
  enabled; cancellation must finish resource cleanup before another exporter takes FIFO ownership.
- Watchdog records enter the TSDB logstream only for `metrics-export`; unrelated services stay excluded.

SQLite connection, path and digest helpers are not interchangeable by name alone. Preserve existing
ancestor-directory checks, transaction semantics, encrypted records and persisted digest formats.
Never change live data or weaken those contracts just to replace an application helper.

## Local verification and documentation

Use Python 3.14 and the installed environment for focused checks (`uv run --no-sync`). Run heavy
local pytest, Node and Playwright selections only through `tools/run-limited.sh`; do not duplicate an
active equivalent run or change another session's processes. CI uses its own runner capacity and
does not use this wrapper. Put disposable caches, reports and test data in a fresh task-specific
temporary directory outside the repository and remove them afterward.

Extend the existing test module that owns the contract; do not name tests after review findings or
task IDs, weaken assertions, add retries or raise timeouts to hide failures. Keep targeted tests,
mocked Docker/scanner checks, live TSDB/hardware checks and finished-image verification distinct.
A passing mock or unit test does not establish production readiness or live device behavior.

User documentation lives in Markdown under `docs/`, rendered by `zensical.toml`. The root README and
`docker/README_DOCKER.md` serve their existing entry-point audiences. Keep shipped text and comments
in English; keep agent progress and open verification tasks in ignored `.agents/` state, not reader docs.

## Build and release artifacts

Use the `ci-pipelines` release and Trivy gate rules for pipeline changes. For CI releases, build each
image once per target platform. Smoke-test and scan that image in the local Docker store, verify
its image ID before pushing, and build the multi-arch index from the platform digests returned by
the pushes. Attach attestations to the published digest. Use the scanner supplied by a reviewed,
SHA-pinned Trivy action, or a release CLI verified by checksum or signature. Retain the full
vulnerability report before filtering the blocking verdict.

Use the `python` compiled-distributions, `docker`, and `ci-pipelines` rules for `gillbates-*`.
Build the stripped Cython wheels once per run, source revision, target platform and Python ABI.
Use the locked source commit or an explicitly pinned commit for the build. Release tags name the
versions. Before export, check the expected names and versions, the wheel content allowlist,
and native ELF modules without `.symtab`, `.debug_*` or `.zdebug_*` sections. Use the producer
repository's versioned wheel and installed-tree checker. Where a local copy is still needed,
generate it from the shared source and check it for drift. Tests and the image build reuse the
same artifact for their variant and verify the exact file set and SHA-256 hashes.
Pass wheels as a named build context and scope Git credentials to the wheel builder as a BuildKit
secret. Keep private implementation sources out of all shipped layers. Check the installed
packages and native imports in the finished image on each shipped platform. Align the builder
and runtime base by digest. Use the same locked public runtime dependencies and install them
from hash-checked wheels in tests and the image.

- **Runner labels:** `runs-on` and matrix runners use concrete OS-version labels, never `-latest`.
  x64 and arm64 run on the same Ubuntu version (currently `ubuntu-26.04` and `ubuntu-26.04-arm`).
  Take the newest stable label from the GitHub runner table and re-check it with each pipeline
  change. Both labels are registered in `.github/actionlint.yaml` (maintainer-approved exception,
  because the pinned actionlint predates them); remove the entries once it knows them. Changing the
  version means changing `gate.yml` (matrix), `release.yml` (matrix literal in the `meta` step),
  the actionlint entries and this bullet together; no script or test mirrors the label.

**Current implementation**

`.github/workflows/ci.yml` and `.github/workflows/release.yml` call `gate.yml`. Its wheel job builds the
private wheels in `docker/Dockerfile.wheels` from the commits in `uv.lock` with a BuildKit secret. The
artifact is `wheels/`, `checker/` (shared checker, pinned once as `SHARED_CHECKER_COMMIT`) and `SHA256SUMS`;
every consumer runs `tools/private_wheels.py verify` before it uses anything, and the named build context
`wheels` is only the `wheels/` directory. The producer owns the pinned wheel/tree checker and its allowlist;
do not edit or duplicate that contract in a consumer. Keep `tools/private_wheels.py` unchanged during
integration tasks; a shared-contract change needs its owning source and affected consumers identified.
Builder and runtime image share one Python base, pinned by digest (`ARG PYTHON_IMAGE`,
kept equal by `tests/test_private_wheels.py`). Tests and the image install the public dependencies from
`uv export --frozen` with `--require-hashes --only-binary :all:`; the private wheels follow as file paths in a
separate `--no-deps` step, then `pip check`. uv is pinned (`0.14.0`): `astral-sh/setup-uv` in CI and a
digest-pinned `ghcr.io/astral-sh/uv` stage in `docker/Dockerfile` that never reaches the runtime image. The gate
runs `uv lock --check`. The release build records the local image ID right after the build; the smoke test, the
shared `tree` check, `private_wheels.py imports` and Trivy use it. `tools/release_publish.py` re-checks that the tag
still names that ID directly before the push, takes the one digest the push reports, builds the index only from
the digest files and the expected platforms, and returns the index digest that `release.yml` attests (the `attest`
job alone holds the attestation scopes). Trivy always runs the complete report first (SHA-pinned
`aquasecurity/trivy-action`, no `version` input, `TRIVY_IGNOREFILE: /dev/null`); `tools/trivy_report.py` derives the
verdict with `.trivyignore` (every entry needs `exp:YYYY-MM-DD`) and binds the image report to the scanned reference.
The source scan uses the CLI from `tools/install_trivy.py` (checksum-verified release).

Local publication in `setup.conf` uses direct `docker buildx build` commands for `linux/amd64`.
It exports the checked private wheels to a temporary directory outside the checkout, verifies
the artifact, and passes only its `wheels/` directory as the named build context. The runtime build
pushes the manifest version and `latest` tags with version, revision and build-date metadata.
This user-approved local path omits the finished-image smoke checks and Trivy scan; CI release
gates remain mandatory. The subshell removes the wheel artifact on exit.

`docker/build.sh` remains available for gated local publication: it builds with `--load`, checks
the exact image ID with the producer tree checker and native imports, runs health/UID/version
smoke checks, scans the local image, and publishes through the ID-guarded publisher. Aliases use
the returned push digest; this gated path never rebuilds after verification.

The script requires `RELEASE_TOKEN`, `TRIVY_BINARY`, `TRIVY_SHA256` and an existing external
`BUILD_EVIDENCE_DIR`. `PLATFORM` selects `linux/amd64` or `linux/arm64`; `IMAGE` and `IMAGE_TAGS` select
the publication target. Only `--no-cache` and `--progress=plain` are accepted as extra flags.
The scanner must use a controlled configuration and an unfiltered vulnerability report, with database
updates enabled; inherited filters, exclusions and update-disable settings must not weaken the gate.
Creating or editing this path does not authorize a real build, push, deployment or hardware test.
