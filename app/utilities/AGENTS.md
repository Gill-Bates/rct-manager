<!-- Parent: ../AGENTS.md -->

# Shared utilities

**Purpose:** Shared hostname, outbound-HTTP, SQLite-path and startup-banner helpers.

## Entry files

- `sqlite_safety.py`: private SQLite opening and opt-in ancestor-directory trust checks.
- `hostnames.py`: host normalization, including IPv6 bracket removal.
- `net.py`: same-origin redirects and bounded Retry-After parsing.
- `banner.py`: startup banner support.

## Boundaries

- Preserve the explicit strict-path opt-in; do not describe unchecked default paths as validated.
- Keep file-type checks, checked-inode permission handling and cleanup on SQLite setup failure.
- Leave store-specific WAL, synchronous and transaction policy with each owning store.
- Do not substitute similarly named package helpers that lose ancestor checks or lock semantics.
- Redirect handling must not cross origins or downgrade HTTPS; retry delays stay bounded.

## Owning tests

Paths are repository-root-relative: `tests/test_sqlite_safety.py`,
`tests/test_config_validation.py`, `tests/test_spotmarket.py`, `tests/test_weather.py`.
