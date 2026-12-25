<!-- Parent: ../AGENTS.md -->

# app/admin/templates/ — Jinja2 pages

**Purpose:** Server-rendered administration pages enhanced by handwritten browser scripts.

## Key files and seams

- `base.html` owns navigation, shared dialogs, theme/assets and script ordering.
- `dashboard.html`, `energy.html`, `inverters.html` and `prometheus.html` expose operational views.
- `settings.html` and `tsdb.html` supply settings/Apply and TSDB page structure.
- `login.html`, `change_password.html` and `tokens.html` expose authentication/token controls.
- `_param_table.html` owns shared parameter-table markup; `about.html` renders product information.
- `app/admin/ui.py` owns routes/context; `app/admin/api.py` owns request and session contracts.

## Working rules

- Preserve inheritance, escaping, DOM hooks, form names and native submit semantics.
- Keep executable behavior in local scripts; do not add inline handlers or weaken CSP for convenience.
- Match controls and serialized data to the API, including CSRF and first-use gates.
- Preserve accessible labels, disclosure/dialog focus behavior and explicit button types.
- Keep settings/card/table conventions in shared owners rather than duplicating page-specific geometry.
- Dashboard widget IDs follow `app/admin/widget_ids.json` and its registry parity contract.

## Focused owners

`tests/test_admin_ui.py`, `tests/test_admin_design_rules.py`, `tests/test_parameter_help.py` and
`tests/test_dashboard_widget_registry.py` cover source/rendered contracts.
`tests/e2e/admin-settings-form.spec.mjs`, `tests/e2e/admin-shell.spec.mjs` and the existing page specs
own browser behavior. Template inspection is not runtime accessibility or layout evidence.
