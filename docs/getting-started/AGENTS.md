<!-- Parent: ../AGENTS.md -->

# docs/getting-started/ — First-use guides

**Purpose:** Take a new operator from installation to configuration and a running manager.

## Key files

- `quick-start.md`: source installation, admin access, inverter setup and startup.
- `docker.md`: Compose, tokens, ownership, health and local-build guidance.
- `configuration.md`: initial configuration and links to detailed references.

## Contracts and checks

- Check source commands against `../../run.py`, `../../pyproject.toml` and `../../settings.env.example`.
- Check container commands against `../../docker/docker-compose.yaml` and `../../docker/entrypoint.sh`.
- Local publication is owned by `../../docker/build.sh`; its required scanner and evidence inputs
  are part of the command's prerequisites, not optional image settings.
- Link detailed settings to `../configuration/` instead of duplicating defaults and constraints.
- Keep initial admin access, token creation and device connection steps in their actual order.
- Use placeholders for secrets and device addresses, never working credentials or real targets.
- Validate paths and examples statically before requesting runtime evidence; guide text grants no execution permission.
- Preserve parent navigation, rendering and link checks when these guides change.
