<!-- Parent: ../AGENTS.md -->

# app/admin/static/ — Browser assets

**Purpose:** Locally served administration styles, handwritten scripts, images and third-party assets.

## Layout and seams

- `js/` contains the scripts loaded directly by `app/admin/templates/base.html` and page templates.
- `css/admin.css` supplies shared UI rules; `css/dashboard.css` and `css/about.css` serve their pages.
- `img/` contains branding, favicons and inverter/battery illustrations.
- `fonts/` contains IBM Plex webfonts; `vendor/` contains supplied libraries, fonts and licenses.
- `app/admin/ui.py` mounts this tree at `/admin/static` and adds static-response security headers.

## Working rules

- These are shipped browser files, not framework components; preserve existing script order and globals.
- Coordinate DOM hooks and asset paths with templates and the admin API contract.
- Keep assets local and compatible with CSP; do not introduce CDN dependencies or inline executable code.
- Preserve light/dark styling, accessible controls and the established theme behavior.
- Follow the local vendor instructions instead of patching supplied bundles or binary fonts.
- Keep local state, dependency installations and generated reports out of the public asset tree.

## Focused owners

`tests/test_admin_ui.py`, `tests/test_admin_design_rules.py` and
`tests/test_dashboard_widget_registry.py` check rendered/source contracts.
`tests/js/` owns script logic; `tests/e2e/` owns browser behavior.
Source inspection is not evidence of browser compatibility or visual correctness.
