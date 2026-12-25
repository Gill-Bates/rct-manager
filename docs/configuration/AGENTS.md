<!-- Parent: ../AGENTS.md -->

# docs/configuration/ — Configuration references

**Purpose:** Own the detailed environment, authentication, networking and metrics-storage references.

## Key files

- `environment.md`: environment variables and GUI-only settings boundary.
- `authentication.md`: admin login, sessions and personal access tokens.
- `network.md`: caller addresses, listener, proxy and TLS guidance.
- `export.md`: Internal, InfluxDB and QuestDB storage, failure handling and downsampling.

## Contracts and checks

- Compare defaults and validation with `../../app/core/config.py` and `../../settings.env.example`.
- Keep environment-only settings distinct from persisted admin settings; LOG_LEVEL remains process-owned.
- Verify authentication and proxy claims against `../../app/security/` and `../../app/api/middleware.py`.
- Keep storage examples aligned with `../../app/export/`; failed or unavailable observations are not zero values.
- Link from `../getting-started/configuration.md` instead of maintaining a second detailed option table.
- Relevant owners include `../../tests/test_config_validation.py`, `../../tests/test_auth.py`,
  `../../tests/test_client_security.py`, `../../tests/test_export_config.py` and `../../tests/test_questdb_admin.py`.
- Apply parent documentation checks; service connectivity needs separate authorized runtime evidence.
