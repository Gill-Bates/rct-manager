<!-- Parent: ../AGENTS.md -->

# API documentation assets

**Purpose:** Self-hosted Swagger UI initialization, navigation and theme controls.

## Entry files

- `docs-init.js`: initializes Swagger UI and publishes the `window.ui` instance.
- `docs-nav.js`: builds navigation from OpenAPI and controls the documentation theme.
- `docs-nav.css`: sidebar, theme-toggle and narrow-viewport styling.

## Boundaries

- Assets are served under `/docs-assets`; `../docs_nav.py` builds their containing page.
- Preserve script ordering and the shared Swagger UI instance used by navigation.
- Keep initialization and styling self-hosted rather than requiring inline CSP exceptions.
- Build endpoint labels from the specification without inserting untrusted HTML.
- Keep documentation access policy in application assembly, not in browser controls.

## Owning tests

Paths are repository-root-relative: `tests/test_api_examples.py` covers asset serving,
CSP and documentation access; `tests/test_admin_ui.py` checks shipped English text.
