<!-- Parent: ../AGENTS.md -->

# app/admin/static/img/ — UI images

**Purpose:** Branding, favicons and illustrations used by administration pages.

## Key files

- `favicon.svg` and `favicon.ico` provide browser icons.
- `rct-logo-white.svg`, `rct-logo-black.svg` and `rct-logo-original.svg` are branding variants.
- `rct-inverter.svg` and `battery_top.svg`, `battery_middle.svg`, `battery_bottom.svg` illustrate devices.
- `warning-symbol.svg` supplies the disclaimer warning graphic.

## Working rules

- Preserve asset provenance and any applicable license or attribution.
- Coordinate filenames with templates, CSS masks and script references; do not rename assets in isolation.
- Keep meaningful accessible names in the consuming markup and decorative images appropriately hidden.
- Use the owning SVG skill for SVG changes; do not treat vector markup as an opaque raster file.
- Do not hand-edit the binary favicon or add generated inspection artifacts here.

## Focused owners

`tests/test_admin_ui.py` covers asset/page contracts; dashboard illustration behavior is exercised by
`tests/e2e/admin-dashboard-towers.spec.mjs` and `tests/e2e/admin-dashboard-flow.spec.mjs`.
An asset's existence does not establish its rendered appearance.
