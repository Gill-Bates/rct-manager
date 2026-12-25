---
hide:
  - navigation
---

# rct-manager { .hero-title }

<div class="hero" markdown>

![rct-manager](assets/rct-logo-black.svg#only-light)
![rct-manager](assets/rct-logo-white.svg#only-dark)

<p class="hero__tagline">
Vendor-neutral REST gateway for RCT Power inverters, with Energy Manager and Prometheus metrics.
</p>

[Get started](getting-started/quick-start.md){ .md-button .md-button--primary }
[Run with Docker](getting-started/docker.md){ .md-button }

</div>

<p align="center">
  <a href="https://github.com/Gill-Bates/rct-manager/releases"><img src="https://img.shields.io/github/v/release/Gill-Bates/rct-manager?logo=github&logoColor=white" alt="GitHub Release"></a>
  <a href="https://hub.docker.com/r/giiibates/rct-manager"><img src="https://img.shields.io/docker/pulls/giiibates/rct-manager?logo=docker&logoColor=white" alt="Docker Pulls"></a>
  <a href="https://github.com/Gill-Bates/rct-manager/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MPL%202.0-green.svg" alt="License"></a>
</p>

---

## What is rct-manager?

rct-manager speaks the RCT serial protocol over TCP (port 8899) to one or more inverters and
exposes measurements, optional write access and a Prometheus endpoint over HTTP. All requests to
one inverter endpoint are serialized inside the process.

## Key Features

<div class="grid cards" markdown>

-   :material-api:{ .lg .middle } **REST API**

    ---

    Measurements and opt-in, allow-listed writes with personal access tokens, fail-closed by default, RFC 9457 problem details.

    [:octicons-arrow-right-24: API Overview](api/overview.md)

-   :material-battery-charging:{ .lg .middle } **Energy Manager**

    ---

    Battery actions (charge, hold, discharge), operating modes per inverter, and a read-only charging plan preview (Dry-Run, sends no inverter command).

    [:octicons-arrow-right-24: Energy Manager](energy-manager.md) · [:octicons-arrow-right-24: Charging Plan](energy/charging-plan.md)

-   :material-currency-eur:{ .lg .middle } **Spot Market & Solar Forecast**

    ---

    Quarter-hour day-ahead prices (Energy-Charts) and an Open-Meteo solar forecast, served from the database and fetched once per day.

    [:octicons-arrow-right-24: Spot Market](energy-manager.md#spot-market)

-   :material-chart-line:{ .lg .middle } **Monitoring & Export**

    ---

    Opt-in Internal local history or InfluxDB 2 / QuestDB with persistent outage buffers; Prometheus text format at `GET /metrics` is independent and off until enabled.

    [:octicons-arrow-right-24: Prometheus Metrics](api/prometheus.md)

-   :material-shield-lock:{ .lg .middle } **Secure by Default**

    ---

    Hardened container, encrypted admin and dispatch databases, loopback bind, and TLS terminated at your reverse proxy.

    [:octicons-arrow-right-24: Authentication](configuration/authentication.md)

-   :material-view-dashboard:{ .lg .middle } **Admin GUI**

    ---

    Overview, inverters, Energy Manager, time-series storage, API tokens and settings. Settings uses **Apply changes**; TSDB separates **Settings**, **Caching** and **Log**.

    [:octicons-arrow-right-24: Quick Start](getting-started/quick-start.md)

</div>

## Quick Start

```sh
git clone https://github.com/Gill-Bates/rct-manager.git
cd rct-manager
uv sync  # needs git access to the private Gill-Bates/python-libraries repository
cp settings.env.example settings.env
uv run --no-sync python -m app  # or run the container, see Docker
```

!!! success "First start"
    Open `http://127.0.0.1:8000/` and sign in as `admin`. Until changed, each start prints a new
    initial password in the boxed `FIRST START` block; earlier generated passwords stop working.

    !!! warning
        Write access, dispatch and the Energy Manager are off until you enable and verify them in the GUI.

## Screenshots

=== "Energy Manager"
    ![Energy Manager spot-market configuration and day-ahead price preview](assets/screenshot_02.png)

## At a glance

| Topic | Summary |
| --- | --- |
| Language | Python 3.14+, FastAPI, Uvicorn |
| Devices | 1 to 32 inverter endpoints, configured in the GUI |
| Authentication | Personal access tokens (`pat_...`) as bearer tokens, fail-closed by default |
| Administration | Web GUI: Overview, Inverters, Energy Manager, TSDB, Prometheus, API tokens, Settings, About |
| Writes | Opt-in (enabled in the GUI) and limited to the approved parameters |
| Errors | RFC 9457 problem details |
| Monitoring | Opt-in Internal local history, external delivery buffers and Prometheus at `GET /metrics` |
| Transport | Plain HTTP; TLS terminates at a reverse proxy |
| License | [MPL-2.0](https://github.com/Gill-Bates/rct-manager/blob/main/LICENSE) |

## Where to go next

- [Environment Variables](configuration/environment.md): process/start parameters, including `LOG_LEVEL`; operator settings are managed in the GUI.
- [Operation](operation.md): production constraints.
- [Hardware Verification](reference/hardware-verification.md): what is verified on real inverters.
- [Protocol Specification](reference/protocol.md): vendor protocol PDF.
- [Troubleshooting](troubleshooting.md): common problems.
