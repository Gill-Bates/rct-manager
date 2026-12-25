<!-- Parent: ../AGENTS.md -->

# Public API security

**Purpose:** Authenticate callers and enforce roles, rate limits and write policy.

## Entry files

- `dependencies.py`: read, write-enabled, write-role and vendor authorization dependencies.
- `tokens.py`: token authentication and principal records.
- `pat.py`: personal access token generation and format checks.
- `allowlist.py`: approved write targets and value validation.
- `client_ip.py`: trusted-proxy-aware caller address resolution.

## Boundaries

- Missing or invalid security context denies access; do not infer authorization from UI state.
- Preserve keyed token digests and authenticated records; never expose token material in logs.
- Explicit authentication opt-out does not excuse validation of a supplied token.
- Keep live write support, role and allowlist gates distinct and server-enforced.
- Resolve forwarded addresses only through the configured trust policy before rate limiting.

## Owning tests

Paths are repository-root-relative: `tests/test_auth.py`,
`tests/test_client_security.py`, `tests/test_ratelimit.py`,
`tests/test_write_path.py`, `tests/test_dispatch_register_catalog.py`.
