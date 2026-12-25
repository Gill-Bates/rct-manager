# Environment Variables

Environment variables and `settings.env` set start values. Settings managed in the admin GUI are
saved in `data/rct.db` at the **first start**; after that the saved value wins and changing the
variable has no effect. `LOG_LEVEL`, `HMAC_SECRET`, `ADMIN_DB_PATH`, `DISPATCH_DB_PATH`,
`ALLOW_NON_LOOPBACK_BIND` and the variables marked "every start" below are read at each start.
Timeouts, retries, cache, limits and API rate limits are fixed.

A set variable that names one of these fixed internal settings is logged once at start
(never its value); unknown variables are ignored.

| Variable | Default | Meaning |
| --- | --- | --- |
| `HMAC_SECRET` | generated locally | Stable secret, at least 32 characters (`openssl rand -base64 32`); provide before Docker startup. The old name `ADMIN_SECRET` still works but logs a deprecation warning |
| `ADMIN_DB_PATH` | `<project>/data/rct.db` | Location of the encrypted admin database |
| `DISPATCH_DB_PATH` | `<project>/data/rct-dispatch.db` | Location of the encrypted, crash-durable dispatch state database |
| `DISPATCH_MAX_CHARGE_POWER_W` | unset | Every start. Verified maximum grid-charge power; seeds a device without stored limits. Without it (and without a stored value) dispatch uses a conservative 3 kW fallback until limits are stored in Expert mode |
| `DISPATCH_MAX_DISCHARGE_POWER_W` | unset | Every start. Verified maximum load-following discharge power; same seeding and 3 kW fallback as above |
| `DISPATCH_USABLE_BATTERY_CAPACITY_WH` | unset | Every start, deprecated: initial usable capacity (Wh) of a device without a stored value, treated as an Expert override. Without an override, rated capacity comes from completed module counts (see [Charging Plan](../energy/charging-plan.md#usable-battery-capacity)); when neither is available the Dry-Run plan reports `battery_state_unavailable` |
| `GEOCODING_PROVIDER` | `photon` | Every start. Location search on the Weather tab: `photon` (OpenStreetMap) or `open_meteo`. No API key |
| `DISPATCH_LIVE_CHARGE_LIMIT_MAX_AGE_SECONDS` | `5` | 1 to 15. Maximum age of a live charge-power limit; this build reports no such limit |
| `BIND_ADDRESS` | `127.0.0.1` | Listen address |
| `BIND_PORT` | `8000` | Listen port, 1024 to 65535 |
| `ALLOW_NON_LOOPBACK_BIND` | `false` | Every start. Explicit consent for a non-loopback listener; does not provide TLS or secure cookies. Compose sets it while publishing only on host loopback |
| `DOCS_PUBLIC` | `false` | `true`: serve `/docs` and `/openapi.json` without a token; `false`: both return 404 |
| `LOG_LEVEL` | `INFO` | Every start. Server log verbosity: `DEBUG`, `INFO`, `WARNING` or `ERROR`. Set in the environment or `settings.env`; not editable in the GUI |
| `LOG_FORMAT` | `text` | Every start. `text` or structured `json` output on stdout; timestamps are UTC |
| `TRUSTED_PROXIES` | empty | Networks (CIDR, comma separated, at most 32) of reverse proxies whose forwarding header is trusted |
| `FORWARDED_HEADER` | empty | Single-address header set by the proxy, for example `X-Forwarded-For`; requires `TRUSTED_PROXIES`. `Forwarded` (RFC 7239) is rejected |
| `ENABLE_METRICS_ENDPOINT` | `false` | `true`: serve `GET /metrics`; otherwise it answers 404 |
| `DB_TYPE`, `INTERNAL_RETENTION_DAYS`, `METRICS_EXPORT_*`, `INFLUXDB_*`, `QUESTDB_*` | Internal selected; recording off | Local history or external export, see [Metrics storage](export.md#variables) |

For `LOG_LEVEL`, an exported environment variable takes precedence over `settings.env`,
which takes precedence over the default. Restart the application after changing it.

**Breaking change:** `DISPATCH_SOC_STRATEGY_EXTERNAL_CODE`, `DISPATCH_BATTERY_DISCHARGE_POSITIVE`
and `DISPATCH_GRID_IMPORT_POSITIVE` are no longer environment variables. They are fields of a
persisted per-device capability record, set through the admin dispatch API after hardware
verification. A set value is ignored with a `WARNING` naming the variable (never its value). See
[Battery Control](../energy/battery-control.md#capability-gates-and-evidence). Back up the dispatch database together
with `HMAC_SECRET`, like `data/rct.db`.

## GUI-only settings

Authentication, API tokens, devices, write support and reverse-proxy mode are set in the admin GUI. `AUTH_REQUIRED`, `API_TOKENS`, `API_TOKENS_FILE`, `BEHIND_REVERSE_PROXY` and `ENABLE_WRITE_SUPPORT` are ignored with a startup warning; `DEVICES` with an `INFO` note.

## Validate a configuration

```sh
uv run --no-sync python -m app validate
```

Checks settings, object registry and write allowlist; exits non-zero on an invalid configuration.

## Admin database and secret

`HMAC_SECRET` is a stable random secret of at least 32 characters (`openssl rand -base64 32`; the
deprecated name `ADMIN_SECRET` is still read). A local start generates it and appends it to
`settings.env` when absent; Docker requires it up front (read-only root file system). Keep it in
`settings.env`, never in version control.

The database stores settings and credentials with Fernet authenticated encryption (AES with
HMAC-SHA256). Passwords use a salted hash; PAT secrets are shown once and only their digests are
kept. The GUI never displays the secret. `ADMIN_DB_PATH` overrides the location (default
`<project>/data/rct.db`). Backup, restore and WAL details: [Operation](../operation.md#backup-and-restore).

`SECRET_KEY` is not supported. Keep `HMAC_SECRET` unchanged across upgrades and restarts; replacing
it makes the existing encrypted admin and dispatch databases unreadable.

Until you change the initial password, every start prints a replacement, see
[Authentication](authentication.md#administration-login).
