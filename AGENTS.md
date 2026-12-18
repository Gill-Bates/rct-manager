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
vulnerability report before filtering the blocking verdict. A scheduled rescan, where configured,
scans the published platform digests.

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

**Current implementation**

`.github/workflows/ci.yml` and `.github/workflows/release.yml` call `gate.yml`. Its wheel
job builds and checks private wheels in `docker/Dockerfile.wheels` with a BuildKit secret, and
pytest uses `wheels-amd64`. Release builds consume the matching `wheels-<arch>`, check the
installed tree, scan the loaded image and record its digest from the push. The wheel builder
still reads the manifest tags, the handoff still needs a file hash list, and Trivy uses a moving
scanner version and filtered reports.
