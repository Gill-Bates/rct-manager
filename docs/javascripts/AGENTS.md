<!-- Parent: ../AGENTS.md -->

# docs/javascripts/ — Documentation enhancements

**Purpose:** Provide self-hosted Mermaid, diagram enlargement and page printing.

## Key files

- `mermaid.min.js`: vendored Mermaid bundle, pinned as 11.4.1 in the site configuration.
- `mermaid-zoom.js`: diagram activation, shadow-root capture and modal lifecycle.
- `print-page.js`: idempotent Print / PDF button insertion.
- `../../zensical.toml`: script registration and order.
- `../stylesheets/extra.css`: paired overlay and printing styles.

## Contracts and checks

- Keep the Mermaid global available before theme rendering; do not silently replace self-hosting with a CDN.
- Treat the minified bundle as vendor content, not a local helper to hand-edit.
- Preserve rebinding after instant navigation without duplicate controls or event handlers.
- Preserve dialog keyboard handling, focus restoration and stale-overlay cleanup across navigation.
- Changes to shadow-root interception must preserve normal attachShadow behavior for unrelated elements.
- For code changes, use syntax checks and authorized site runtime checks for initial load and navigation.
- Check keyboard, light/dark and print behavior when affected; static inspection alone proves none of these.
