<!-- Parent: ../AGENTS.md -->

# app/admin/static/vendor/ — Supplied browser libraries

**Purpose:** Self-hosted third-party browser distributions.

## Key files

- `bootstrap.min.css` and `bootstrap.bundle.min.js` provide Bootstrap styling and behavior.
- `chart.umd.min.js` and `chartjs-plugin-datalabels.min.js` provide chart rendering.
- `gridstack-all.js` and `gridstack.min.css` provide dashboard grid behavior.
- `material-icons.css`, `fonts/`, `licenses/` and `swagger-ui/` retain their supplied assets.

## Working rules

- Do not hand-edit minified/supplied bundles; implement application fixes in the handwritten owners.
- A replacement must preserve upstream provenance, matching distribution files and licenses/notices.
- Keep template script order and consumer APIs compatible; do not introduce remote script/font loading.
- Keep binary assets intact and generated dependencies or reports out of this tree.
- Coordinate changes with packaging and the consumers under the adjacent templates/scripts.

## Focused owners

`tests/test_admin_ui.py` checks UI contracts; `tests/e2e/admin-gridstack.spec.mjs` covers grid behavior.
Select chart or modal browser owners only when the changed distribution affects them.
Supplied-file inspection is not a browser execution result.
