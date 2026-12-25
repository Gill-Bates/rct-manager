<!-- Parent: ../AGENTS.md -->

# app/admin/static/vendor/fonts/ — Supplied webfonts

**Purpose:** Local font binaries accompanying the vendored frontend assets.

## Files and seams

- `MaterialIcons.woff2` supplies Material Icons.
- `RobotoFlex.woff2` supplies Roboto Flex.
- `../material-icons.css` owns the icon-font stylesheet seam.
- `../licenses/` retains the supplied attribution and license material.

## Working rules

- Do not hand-edit, recompress or regenerate these supplied binaries as an application fix.
- Preserve source provenance, license obligations and family/weight mappings when replacing assets.
- Keep filenames and loading paths coordinated with consuming stylesheets.
- Do not substitute hosted fonts or store downloaded caches and generated artifacts here.
- Font display must be judged through its consumers; file presence alone proves no rendering result.
