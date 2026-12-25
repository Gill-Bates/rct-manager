<!-- Parent: ../AGENTS.md -->

# .github/workflows/ — Current CI and release pipelines

**Purpose:** Own the existing code gate, advisory browsers, documentation and image-release graph.

## Key files

- `ci.yml`: code-relevant main/feature pushes and main PRs call the reusable gate; branch creation skips jobs.
- `gate.yml`: wheels, Python, actions, source-scan, container and manifest jobs.
- `release.yml`: gate/meta, per-platform build, manifest, attest, cleanup and release jobs.
- `docs-build.yml`: source navigation, generated pages, strict build, link check and main-only Pages deployment.

## Contracts and checks

- Keep CI and release on the same reusable gate; browser jobs need gate artifacts and remain advisory.
- Preserve ordered path filters, including reinclusions of code/tool/Docker/workflow inputs and CHANGELOG.md.
- Preserve one checked wheel artifact per platform and the recorded-image-ID path through smoke, tree/import and scan gates.
- Publish platform digests before index assembly; attest the returned index digest without rebuilding verified images.
- Retain full scanner JSON before verdict filtering and keep attestation permissions confined to their owning job.
- Docs copies root CHANGELOG.md and LICENSE before building; PR docs checks never deploy Pages.
- Workflow owners include `../../tests/test_ci_triggers.py`, `../../tests/js/workflow-contracts.test.js`,
  `../../tests/test_private_wheels.py` and `../../tests/test_release_publish.py`.
- For workflow edits, use actionlint or YAML parsing plus affected contract checks; inline scripts follow their language skills.
- Do not trigger a workflow, fetch/install tools, publish or change secrets merely because this file describes those paths.
