<!-- Parent: ../AGENTS.md -->

# app/admin/static/js/ — Handwritten browser scripts

**Purpose:** Administration interaction, data projection, charts and connection lifecycle.

## Key files and seams

- `admin-core.js` supplies shared request/UI helpers; `admin.js` initializes administration behavior.
- `connection.js` owns reconnect monitoring and listener-transition recovery.
- `admin-settings.js`, `admin-settings-view.js` and `admin-settings-export.js` own settings drafts and Apply.
- `admin-energy-controls.js` and `admin-energy-setup.js` drive energy workflows.
- `dashboard.js` and `dashboard-widgets.js` manage dashboard rendering and widgets.
- `theme.js` handles theme selection; templates establish its early loading and the remaining script order.

## Working rules

- Preserve classic-script globals and load dependencies; do not invent a framework or bundler migration.
- Match DOM IDs, form metadata, request payloads and error handling to templates and admin APIs.
- Keep dashboard IDs aligned with `app/admin/widget_ids.json` and the backend allowlist.
- Preserve shared CSRF/request handling, safe text rendering and CSP-compatible local scripts.
- Keep draft versus committed settings distinct, including edits made while Apply is in flight.
- Preserve stream, polling and reconnect cleanup across page visibility, navigation and session changes.
- Treat missing/unavailable observations distinctly from real zero values.

## Focused owners

`tests/js/` uses node:test with source/VM harnesses; select the existing module owner.
`tests/test_admin_ui.py` and `tests/test_admin_design_rules.py` also inspect shipped scripts.
Browser contracts live in `tests/e2e/`, including `tests/e2e/listener-restart.spec.mjs`.
Run only affected checks when implementation changes; documentation alone needs no browser launch.
