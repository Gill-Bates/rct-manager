<!-- Parent: ../AGENTS.md -->

# .github/img/ — Repository images

**Purpose:** Store logos and screenshots used by repository-facing presentation.

## Key files

- `rct-logo-black.svg`, `rct-logo-white.svg`: existing logo variants.
- `screenshot_01.png`, `screenshot_02.png`: repository screenshots.
- `../../README.md`: repository entry-point presentation and asset references.

## Contracts and checks

- Preserve existing image names and relative caller paths unless all callers change together.
- Keep screenshot replacements free of credentials, personal data and real device identifiers.
- Load the SVG skill before editing vector markup; retain viewBox and caller sizing contracts.
- Preserve light/dark logo use at the referring document rather than assuming one universal fill color.
- Check that referenced assets exist and remain readable at their displayed size.
- Do not copy documentation assets here merely to normalize directory layout.
- Image changes need appropriate rendered checks; this guidance is not screenshot or rendering evidence.
