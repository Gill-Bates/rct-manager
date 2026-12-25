<!-- Parent: ../AGENTS.md -->

# .github/ — Repository automation and presentation

**Purpose:** Hold the current workflows, repository images and maintained review notes.

## Key files

- `workflows/ci.yml`, `workflows/gate.yml`: code checks and reusable gate.
- `workflows/release.yml`: gated image publication and release.
- `workflows/docs-build.yml`: documentation verification and Pages deployment.
- `actionlint.yaml`: registered concrete runner labels.
- `img/`: logo variants and screenshots referenced by repository presentation.
- `skills/`: maintained review notes, not runtime-loaded Agent Skills.

## Contracts and checks

- Preserve this four-workflow layout; do not invent separate wheel, image or security workflows.
- Workflow-specific guidance belongs in `workflows/AGENTS.md`, not duplicated here.
- Runner label registrations follow the root agreement and removal rule.
- Keep assets public and review notes consistent with the implementation they discuss.
- Check local references from repository entry points and child guidance when paths change.
- Adding guidance or reading review notes grants no authority to trigger workflows, publish releases or change secrets.
