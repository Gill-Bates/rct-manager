<!-- Parent: ../AGENTS.md -->

# tools/ — Development and release tooling

**Purpose:** Own verification runners, artifact checks, publication helpers and diagnostic probes.

## Key files

- `private_wheels.py`: shared manifest/lock, artifact hash, wheel-set and all-native import checks.
- `release_publish.py`: recorded-image-ID guard, push digest and multi-platform publication helpers.
- `trivy_report.py`, `install_trivy.py`: scan coverage/verdicts and checksum-verified scanner extraction.
- `ci_output.py`: shared script log and output formatting.
- `docs_nav_check.py`: documentation navigation and root-absolute link checks.
- `run-limited.sh`, `test-budget.mjs`, `run-node-tests.mjs`: local resource-limited test execution.
- `probe_consumption_history.py`: guarded history diagnostics; `diagnostics/` owns battery probing.

## Contracts and checks

- Preserve `private_wheels.py` unchanged during consumer integration; its shared contract is not a local extension point.
- Keep artifact verification, full scan retention, verdict filtering and ID-guarded publishing separate and ordered.
- Relevant owners are `../tests/test_private_wheels.py`, `../tests/test_release_publish.py`,
  `../tests/test_trivy_report.py`, `../tests/test_install_trivy.py` and `../tests/test_probe_consumption_history.py`.
- Language checks follow the actual script type; do not execute a probe to inspect its interface.
- A real-device probe, even read-only, needs explicit target authorization and exclusive connection ownership.
- Check command contracts statically in restricted tasks; this guidance authorizes no test, install or publication run.
