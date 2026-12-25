<!-- Parent: ../AGENTS.md -->

# app/admin/static/fonts/ — IBM Plex fonts

**Purpose:** Self-hosted IBM Plex Sans and Mono WOFF2 assets.

## Files and seam

- `IBMPlexSans-400.woff2` and the other Sans weights form the supplied Sans set.
- `IBMPlexMono-400.woff2` and `IBMPlexMono-500.woff2` form the supplied Mono set.
- `../css/admin.css` is the shared styling owner to check for font references.

## Working rules

- Treat font files as supplied binaries; do not hand-edit or casually regenerate them.
- Preserve upstream provenance, licensing and weight/file mappings on replacement.
- Keep loading self-hosted and CSP-compatible; do not replace local assets with a CDN.
- Coordinate any filename change with stylesheet references and packaging.
- Font/rendering behavior belongs to the existing browser suite, not a binary-file inspection.
