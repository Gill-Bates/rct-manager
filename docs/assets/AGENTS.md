<!-- Parent: ../AGENTS.md -->

# docs/assets/ — Site assets

**Purpose:** Store the documentation site's logos and screenshot.

## Key files

- `rct-logo-black.svg`, `rct-logo-white.svg`: existing logo variants.
- `screenshot_02.png`: documentation screenshot.
- `../../zensical.toml`: theme logo and favicon references.
- `../index.md`: homepage asset references.

## Contracts and checks

- Keep this directory for public assets, not reports, credentials or device captures.
- Preserve existing filenames unless all referring pages and configuration are updated together.
- Load the SVG skill before changing vector markup; preserve sizing and accessible use at callers.
- Check logo contrast in both configured theme schemes when a visual asset changes.
- Inspect screenshots for secrets, personal data and real device identifiers before replacement.
- Verify every relative asset reference and the root theme paths.
- Rendered visual checks apply to asset changes; adding this guidance is not visual evidence.
