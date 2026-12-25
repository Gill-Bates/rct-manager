<!-- Parent: ../AGENTS.md -->

# app/admin/static/css/ — Administration styles

**Purpose:** Shared UI styling and page-specific presentation.

## Key files

- `admin.css` owns shared shell, settings grids, controls, tables and modal presentation.
- `dashboard.css` styles dashboard widgets and their layout.
- `about.css` styles the About page.
- `app/admin/templates/base.html` establishes the shared stylesheet order.

## Working rules

- Reuse existing theme tokens and shared component rules rather than duplicating page variants.
- Preserve light/dark states and selectors used by templates and handwritten scripts.
- Keep settings grids and parameter-table geometry in their shared owners.
- TSDB uses shared settings/card typography; its log console has its own permitted styling.
- Preserve the shared stacked-table convention instead of squeezing wide tables on phones.
- Keep fonts and image URLs aligned with the adjacent asset directories.
- Do not alter vendored CSS to resolve an application cascade problem.

## Focused owners

`tests/test_admin_design_rules.py`, `tests/test_admin_design_rules_badges.py` and
`tests/test_admin_ui.py` assert source contracts. Browser owners include
`tests/e2e/admin-layout-contract.spec.mjs`, `tests/e2e/mobile-layout.spec.mjs` and
`tests/e2e/contrast.spec.mjs`; static checks do not prove their runtime results.
