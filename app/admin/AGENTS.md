<!-- Parent: ../AGENTS.md -->

# app/admin/ — Administration

**Purpose:** Server-rendered administration, authenticated admin APIs and their persisted state.

## Key files

- `ui.py` registers pages, template context, local static assets and page security headers.
- `api.py` owns admin sessions, CSRF checks, settings application and dashboard layout validation.
- `store.py` owns admin persistence; `store_threads.py` coordinates offloaded store work.
- `energy_api.py`, `dispatch_api.py` and `battery_commissioning.py` expose their domain workflows.
- `widget_ids.json` is the canonical dashboard widget ID reference.
- `templates/` and `static/` carry the handwritten frontend; read their local instructions.

## Working rules

- Keep page routes, form values, JavaScript requests and API response shapes aligned.
- Preserve session/password/disclaimer gates, CSRF validation and CSP; UI visibility is not authorization.
- Keep widget IDs synchronized with the Python allowlist and browser registry without import-time file IO.
- Preserve bounded event streams and their disconnect/session-expiry cleanup.
- Settings application owns live reconfiguration and listener transitions; do not add manual restart steps.
- Keep hardware writes behind the existing domain validation and verification paths.

## Focused owners

Use `tests/test_admin_api.py`, `tests/test_admin_security.py`, `tests/test_admin_ui.py`,
`tests/test_dashboard_widget_registry.py`, `tests/test_settings_live_apply.py` and
`tests/test_export_admin.py` for their respective contracts. Energy workflows have
`tests/test_energy_api.py` and `tests/test_battery_commissioning.py`.
Select existing owners for the change; a documentation edit alone does not require runtime tests.
