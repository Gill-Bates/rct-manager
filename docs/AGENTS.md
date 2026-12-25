<!-- Parent: ../AGENTS.md -->

# docs/ — User documentation

**Purpose:** The Zensical site for installation, configuration, API use, energy management and operation.

## Key files

- `index.md`: site introduction and section links.
- `energy-manager.md`, `operation.md`, `troubleshooting.md`: cross-section user guides.
- `../zensical.toml`: the sole site configuration, navigation, theme and asset registrations.
- `../tools/docs_nav_check.py`: checks page membership in navigation and root-absolute Markdown links.
- `../.github/workflows/docs-build.yml`: source checks, generated pages, build, link check and Pages deployment.

## Contracts and checks

- Keep each setting in its configuration reference; link from introductory guides instead of copying tables.
- Use relative page links and register new published pages in the root navigation.
- `changelog.md` and `license.md` are generated copies of root sources by the docs workflow, not maintained pages.
- The existing `exclude_docs` pattern `AGENTS.md` excludes contributor guidance at every depth;
  `development/architecture.md` is also excluded. Do not add these files to navigation.
- The navigation checker explicitly skips AGENTS files and generated copies.
- For reader-page changes, retain the navigation check, strict clean Zensical build and rendered link check.
  A source inspection is not a successful build; this instruction file authorizes no build or deployment.
