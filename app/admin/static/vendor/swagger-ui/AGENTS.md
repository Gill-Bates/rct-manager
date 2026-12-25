<!-- Parent: ../AGENTS.md -->

# app/admin/static/vendor/swagger-ui/ — Swagger UI distribution

**Purpose:** Supplied Swagger UI browser assets and their license.

## Key files and seam

- `swagger-ui-bundle.js` is the supplied JavaScript bundle.
- `swagger-ui.css` is its supplied stylesheet.
- `LICENSE` retains the distribution license.
- `app/api/` owns API documentation integration; do not change it from an asset-only task.

## Working rules

- Do not hand-edit the supplied bundle or stylesheet to implement application behavior.
- Replace assets only as a coherent upstream distribution, preserving provenance and license.
- Coordinate local URLs and initialization with the API documentation owner.
- Preserve CSP compatibility and local delivery; do not introduce a remote CDN fallback.
- `tests/test_api_examples.py` owns documentation endpoint contracts, not proof of every vendored byte.
- No runtime verification is implied by an asset or license inspection.
