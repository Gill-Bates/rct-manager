<!-- Parent: ../AGENTS.md -->

# docs/stylesheets/ — Site presentation

**Purpose:** Customize the documentation theme, diagram overlay and print presentation.

## Key files

- `extra.css`: the site's custom stylesheet.
- `../../zensical.toml`: stylesheet registration and default/slate palettes.
- `../javascripts/mermaid-zoom.js`: paired dialog classes and open-state behavior.
- `../javascripts/print-page.js`: paired print-button behavior.

## Contracts and checks

- Keep site styling scoped to documentation components rather than importing admin application CSS.
- Respect the theme toggle's color scheme; OS preference alone does not identify the active scheme.
- Preserve overlay geometry, scroll behavior and the class contract with diagram JavaScript.
- Keep print rules coherent with the page's content and Print / PDF control.
- Load the CSS and responsive skills for the corresponding visual or viewport changes.
- Check light/dark, narrow viewports, keyboard focus and printing when affected.
- Verify root asset registration and rendered pages for stylesheet changes.
- Adding contributor guidance does not establish any rendered or browser behavior.
