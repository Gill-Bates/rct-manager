# rct-manager

`pyproject.toml` declares the application version and dependencies. `uv.lock` records the resolved
set for CI and Docker. The application is MPL-2.0. The compiled `gillbates-*` releases are
proprietary.

## Build and release artifacts

Use the `ci-pipelines` release and Trivy gate rules for pipeline changes. Build each release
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
  version means changing the workflows, the places that mirror the label (`gate.yml` (matrix) and `release.yml` (matrix literal in the `meta` step); no script or test mirrors the label), the actionlint
  entries and this bullet together.

**Current implementation**

`.github/workflows/ci.yml` and `.github/workflows/release.yml` call `gate.yml`. Its wheel job builds the
private wheels in `docker/Dockerfile.wheels` from the commits in `uv.lock` with a BuildKit secret. The
artifact is `wheels/`, `checker/` (shared checker, pinned once as `SHARED_CHECKER_COMMIT`) and `SHA256SUMS`;
every consumer runs `tools/private_wheels.py verify` before it uses anything, and the named build context
`wheels` is only the `wheels/` directory. `tools/private_wheels.py` is identical in every repository: change it
upstream, never here. Builder and runtime image share one Python base, pinned by digest (`ARG PYTHON_IMAGE`,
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
