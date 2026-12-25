# Quick Start

## Prerequisites

- Python 3.14 or newer (or Docker, see [Docker](docker.md)).
- Network access to the inverter's TCP port 8899.
- The packaged protocol catalog (installed with the application).

## Install

The `gillbates-*` packages are fetched from the private repository
`Gill-Bates/python-libraries`, so installing needs `git` with read access to it (for example
`gh auth setup-git`) and [uv](https://docs.astral.sh/uv/):

```sh
uv sync --extra dev
```

Plain `uv sync` installs the runtime dependencies only.

## Configure

Copy `settings.env.example` to `settings.env`:

```sh
cp settings.env.example settings.env
```

The file holds only start parameters (`HMAC_SECRET`, `BIND_ADDRESS`, `BIND_PORT`,
`ALLOW_NON_LOOPBACK_BIND`, optionally `ADMIN_DB_PATH` and `LOG_LEVEL`); devices, authentication,
API tokens and metrics storage/export are set in the admin GUI. Docker needs a stable random `HMAC_SECRET`
(`openssl rand -base64 32`) before starting; a local start generates it in `settings.env` if absent.

`settings.env` at the project root is read automatically; `--env-file` selects another file and
environment variables take precedence. See [Environment Variables](../configuration/environment.md).

## Administration and tokens

Open `http://127.0.0.1:8000/` after starting the server. Until changed, each start prints a boxed
`FIRST START` block with a newly generated `admin` password (see
[Authentication](../configuration/authentication.md#administration-login)). The first login requires
a new password (at least 8 characters) before other pages become accessible.

Then accept the usage notice (**Enduser Agreement**) in the GUI. Until you do, the administration
API refuses requests, including those with a personal access token.

Until the password is changed, the service is idle: HTTP server and GUI are reachable, while periodic reads,
heartbeat polling, metric collection and local recording/external export stay stopped (warning
`Initial admin password not changed yet! ...`). They start automatically after the
change, without a restart.

Create a PAT on **API tokens** and copy it to your API client; the secret is shown only once. API
authentication is enabled by default even before a PAT exists.

## Add an inverter

On the **Overview** page choose **Add inverter** in the Inverters card and enter the inverter's host
name or IP address (port 8899). **Add inverter** saves and connects without a restart; the service assigns the
device id (`main`, then `inverter-2`, ...). See [Devices](configuration.md#devices).

## Validate and start

```sh
uv run --no-sync python -m app validate     # configuration, object registry and write allowlist
uv run --no-sync python -m app              # start the server (serve is the default mode)
```

Verify the connection:

```sh
curl http://127.0.0.1:8000/health
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8000/api/v1/devices
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8000/api/v1/readiness
```

`/health` only proves that the process runs; `readiness` is `ready: true` once every inverter answers.
If it does not, see [Troubleshooting](../troubleshooting.md).

## Optional: Energy Manager

Battery control and the read-only charging plan preview are off until you enable them in the GUI.
Start with the [Energy Manager overview](../energy-manager.md); the safety gates are described in
[Battery Control](../energy/battery-control.md#safety-gates).

## Administration menu

| Page           | Purpose                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| -------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Overview       | Configurable widgets with live values (solar, house consumption, grid, battery, TSDB export), optional spot-price, day-ahead, solar-forecast and charging-schedule widgets, one card per inverter (energy-flow graphic, online and operating state) and one per battery tower; inverters are added, edited and removed in the Inverters dialog. Values are whole numbers in the browser locale's format; a missing value (not configured, unreachable, no reading yet, export off) reads `n/a` |
| Inverters      | Write access and the writable parameters                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Energy Manager | Manual battery control (charge, keep idle, discharge) per inverter; Off returns control to the inverter's Internal strategy. Read-only day-ahead price (Spot Market) and Open-Meteo solar-forecast (Weather) previews; see [Energy Manager](../energy-manager.md) and [Charging Plan](../energy/charging-plan.md)                                                                                                                                                                              |
| TSDB           | Internal local history or InfluxDB 2 / QuestDB export; Settings, Caching and Log tabs                                                                                                                                                                                                                                                                                                                                                                                                              |
| Prometheus     | Metrics endpoint and the exposed metrics                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| API tokens     | Create and revoke personal access tokens                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Settings       | Documentation, authentication, server, network and the admin password                                                                                                                                                                                                                                                                                                                                                                                                                          |
| About          | Version, runtime, project and dependency information. The footer of every page shows the version and the build hash `(abc1234)` (`dev` outside an image)                                                                                                                                                                                                                                                                                                                                       |
