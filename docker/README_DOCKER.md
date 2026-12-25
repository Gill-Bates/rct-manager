![RCT Manager logo](https://raw.githubusercontent.com/Gill-Bates/rct-manager/main/.github/img/rct-logo-black.svg)

# RCT Manager

Self-hosted monitoring and safe battery control for RCT Power inverters, with a REST API and web GUI.

[![Docker Pulls](https://img.shields.io/docker/pulls/giiibates/rct-manager?logo=docker&logoColor=white)](https://hub.docker.com/r/giiibates/rct-manager)
[![Platforms](https://img.shields.io/badge/Platform-linux%2Famd64%20%7C%20linux%2Farm64-lightgrey?logo=linux&logoColor=white)](https://hub.docker.com/r/giiibates/rct-manager/tags)

[Full documentation](https://gill-bates.github.io/rct-manager/)

## Features

| Area | Detail |
| --- | --- |
| Inverters | Multi-device monitoring, live dashboard and token-protected REST API |
| Energy Manager | Charge, hold or discharge; spot prices, solar forecast and a read-only charging-plan preview |
| Metrics | Internal local history, InfluxDB 2 or QuestDB with persistent outage buffers; optional Prometheus |
| Access | Admin login, read/read-write API tokens and encrypted settings |

![RCT Manager dashboard](https://raw.githubusercontent.com/Gill-Bates/rct-manager/main/.github/img/screenshot_01.png)

## Quick Start

From a checkout of the [repository](https://github.com/Gill-Bates/rct-manager):

```sh
export HMAC_SECRET=$(openssl rand -base64 32)   # generate once and keep it for subsequent starts
RCT_API_TAG=latest docker compose -f docker/docker-compose.yaml up -d
```

1. Use a Linux host that can reach your inverter on TCP port 8899; close other inverter clients.
2. Open `http://127.0.0.1:8000/`, log in as `admin` with the password from `docker compose -f docker/docker-compose.yaml logs rct-api`, and change it. Until changed, the initial password is replaced on each restart.
3. Add your inverter in the GUI. Battery control stays off until write access and hardware verification are complete; metrics recording/export is also disabled by default.

Keep `HMAC_SECRET` and the data volume across upgrades. Replacing the key makes encrypted settings and dispatch records unreadable. Port mapping, remote access and upgrades are covered in the [Docker guide](https://gill-bates.github.io/rct-manager/getting-started/docker/).

## Documentation

- [Quick start](https://gill-bates.github.io/rct-manager/getting-started/quick-start/)
- [Environment variables](https://gill-bates.github.io/rct-manager/configuration/environment/)
- [Energy Manager](https://gill-bates.github.io/rct-manager/energy-manager/)
- [Metrics storage](https://gill-bates.github.io/rct-manager/configuration/export/)
- [Changelog](https://gill-bates.github.io/rct-manager/changelog/)

## License

RCT Manager is released under the [Mozilla Public License 2.0](https://github.com/Gill-Bates/rct-manager/blob/main/LICENSE). The image also contains proprietary `gillbates-*` libraries as compiled modules: personal, non-commercial use as part of this image is allowed; commercial use needs prior written permission from the copyright holder.

This independent project is not affiliated with or endorsed by RCT Power GmbH. Product names identify compatibility only.
