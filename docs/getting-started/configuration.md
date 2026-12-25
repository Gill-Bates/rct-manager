# Configuration

Copy `settings.env.example` to `settings.env`. It holds only the start parameters `HMAC_SECRET`,
`BIND_ADDRESS`, `BIND_PORT`, `ALLOW_NON_LOOPBACK_BIND` and optionally `ADMIN_DB_PATH` and `LOG_LEVEL`. Other
settings are managed in the admin GUI and persisted in `data/rct.db`; the
[optional environment variables](../configuration/environment.md) only seed the very first start.
Internal tuning (timeouts, retries, cache, limits, intervals) is fixed in code.

On **Settings**, edit the fields and select **Apply changes** to save them together. The
writable-parameter selection and TSDB fields also use **Apply changes**. Confirmed inverter
add/edit/remove actions save immediately (see [Devices](#devices)). Saved changes take effect on their own; a changed listen address or port is switched in
the background and the page reconnects. The TSDB **Enable export** switch applies
immediately. Leaving a page with unapplied changes discards them without a warning.

## Secret and database

`HMAC_SECRET` encrypts the admin database `data/rct.db` (default location; `ADMIN_DB_PATH` overrides
it). A local start generates the secret; Docker requires it up front. Back up database and secret
together. Details: [Environment Variables](../configuration/environment.md#admin-database-and-secret),
backup and WAL rules: [Operation](../operation.md#backup-and-restore).

The log prints a generated `admin` password at each start until you change it, see
[Authentication](../configuration/authentication.md#administration-login).

## Device and Network

### Devices
Add inverters on the **Overview** dashboard with **Add inverter** in the Inverters card. The modal editor stores devices encrypted in `data/rct.db`.

- Each confirmed add, edit or removal saves immediately and rebuilds the connections without a restart. A list the server rejects is not applied; refresh an outdated list before retrying.
- Re-addressing or removing an inverter resets its verification evidence, engineering mode and Energy Manager mode (back to Off) and asks for confirmation.
- A device is an IP address or host name plus a port. The service assigns the id (`main`, then `inverter-2`, `inverter-3`, ...) and keeps it while the device exists, so API paths and exports stay stable. Editing the host keeps the id; duplicate addresses are rejected.
- Display name precedence: saved name, inverter-reported name, device id.
- A `DEVICES` environment variable is ignored (INFO note at startup).

### Listener, reverse proxy and trusted proxies
Defaults: `BIND_ADDRESS=127.0.0.1`, `ALLOW_NON_LOOPBACK_BIND=false`, `BIND_PORT=8000`. A non-loopback
address requires `ALLOW_NON_LOOPBACK_BIND=true`, which enables neither TLS nor secure cookies: put a
TLS-terminating reverse proxy in front and enable the GUI option "behind reverse proxy". Behind a
proxy set the trusted proxies and the forwarded header. In a container the GUI port moves only the
internal listener. Details: [Network and TLS](../configuration/network.md).

## Authentication and Tokens

### Authentication and tokens
GUI only: **Require authentication** (default on) and the personal access tokens (`pat_...`) live in the admin database. `AUTH_REQUIRED`, `API_TOKENS` and `API_TOKENS_FILE` are ignored with a warning. Changing settings always needs an admin session or a `read/write` token, regardless of the switch. The scrape token of [`GET /metrics`](../api/prometheus.md) is independent of it too: turning authentication off does not make a token-free scrape from an untrusted peer acceptable.

## API Behavior

### DOCS_PUBLIC
Default: off (`DOCS_PUBLIC` sets the value at the first start)

Serves `/docs` (Swagger UI) and `/openapi.json` without a token. Off disables both, including on loopback.

### Write support
GUI only (default off); the **Inverters** page controls write access and the approved write targets (none are approved on a fresh install). `ENABLE_WRITE_SUPPORT` is ignored with a warning.

### ENABLE_METRICS_ENDPOINT
Default: off (`ENABLE_METRICS_ENDPOINT` sets the value at the first start)

Serves the Prometheus endpoint `GET /metrics`; switch it on on the GUI **Prometheus** page. Off answers 404.

## Metrics storage (optional)

Records numeric snapshots in Internal (the default choice), or pushes them to InfluxDB 2 or QuestDB
OSS. On **TSDB → Settings**, enable recording/export and apply the interval, retention and target
settings; **Caching** reports local history or persistent delivery queues, and **Log** shows activity.
Recording/export is off until enabled and independent of Prometheus. See [Metrics storage](../configuration/export.md).
The corresponding environment values only seed the first start.

## Logging and Debugging

### LOG_LEVEL
Configure server log verbosity through `LOG_LEVEL` in the environment or `settings.env`.
See [Environment Variables](../configuration/environment.md) for values and precedence.

### TZ
Default: `Etc/UTC`

Set this container/process environment value only if needed by its runtime. RCT Manager's text
and JSON logs and internal timestamps use UTC; `TZ` is not an application setting.
