# Docker

The repository ships `docker/Dockerfile`, `docker/docker-compose.yaml` and `docker/build.sh`. Tagged
releases are published multi-arch (`linux/amd64`, `linux/arm64`) to Docker Hub as
[`giiibates/rct-manager`](https://hub.docker.com/r/giiibates/rct-manager), with Trivy scanning, an
SBOM and provenance attestation (`.github/workflows/release.yml`). `docker/docker-compose.yaml` defaults
to that image; set `RCT_API_TAG` to the release to run.

## Run with Compose

```sh
export HMAC_SECRET=$(openssl rand -base64 32)   # keep it: it encrypts the database
RCT_API_TAG=latest docker compose -f docker/docker-compose.yaml up -d
RCT_API_TAG=latest docker compose -f docker/docker-compose.yaml logs rct-api
RCT_API_TAG=latest docker compose -f docker/docker-compose.yaml run --rm rct-api validate
```

`RCT_API_TAG` selects the version (for example `latest` or `1.3.0`).

!!! note "Self-hosted mirror or local build"
    Override the image repository with `RCT_API_IMAGE` (keep `RCT_API_TAG`):

    ```sh
    RCT_API_IMAGE=docker.cirrio.de/rct-manager RCT_API_TAG=latest \
      docker compose -f docker/docker-compose.yaml up -d
    ```

Compose reads no `settings.env`. It passes these values to the container:

| Variable in the container | Value                                             |
| ------------------------- | ------------------------------------------------- |
| `HMAC_SECRET`             | your `HMAC_SECRET` (required)                     |
| `BIND_ADDRESS`            | `0.0.0.0`                                         |
| `ALLOW_NON_LOOPBACK_BIND` | `true`                                            |
| `TRUSTED_PROXIES`         | `RCT_TRUSTED_PROXIES`, default `127.0.0.1,::1`    |
| `FORWARDED_HEADER`        | `X-Forwarded-For`                                 |

Export `HMAC_SECRET` in the shell or put it in `docker/.env`, which Compose reads next to the compose
file; it must stay the same across restarts (see [Configuration](configuration.md)). Address, port and
proxy values are applied at the first start only; afterwards change them on the GUI **Settings** page.
A reverse proxy on the host usually reaches the container from the Docker network gateway, not from
`127.0.0.1`: set `RCT_TRUSTED_PROXIES` to that address or network. GUI settings, passwords and token
records persist in the `rct-data` volume at `/app/data/rct.db`.
Internal history (`metrics-internal.db`), external delivery queues and the dispatch database also
live in this volume. Keep it across upgrades and do not change `HMAC_SECRET`.

!!! warning "Bind address inside the container"
    Compose sets `BIND_ADDRESS=0.0.0.0` and `ALLOW_NON_LOOPBACK_BIND=true` while publishing the
    host port on `127.0.0.1`. Enable the GUI option "behind reverse proxy" when serving through a
    TLS proxy. Keep `BIND_PORT` equal to the container side of the port mapping (default `8000`).
    A loopback bind makes the service unreachable through the published port; the start logs a
    warning and the health check fails. See [Network and TLS](../configuration/network.md#listener-and-container-port).

!!! warning "Changing the port in the GUI"
    The GUI port setting moves only the listener inside the container, not the published port
    mapping or the health check's `BIND_PORT`. The container then reports unhealthy and the
    published port stops reaching the service until `BIND_PORT` and the mapping match the new
    port. The GUI warns before applying the change.

The shell variables `RCT_API_PORT` (host port, default `8000`), `RCT_API_TAG` (image tag, required: Compose stops
without it) and `HMAC_SECRET` (required) are read by `docker/docker-compose.yaml` itself.

## Tokens

Set `HMAC_SECRET` before starting the container. Until changed, each start prints a replacement initial `admin`
password in the `FIRST START` block of the container logs (see
[Authentication](../configuration/authentication.md#administration-login)):

```sh
docker compose -f docker/docker-compose.yaml logs rct-api
```

Log in as `admin`, change the password, accept the usage notice and create a PAT on **API tokens**. The container runs as
uid 10001 and the volume is writable by that user. Keep volume and secret across upgrades. Devices,
tokens, authentication and write support are GUI settings. Server verbosity remains a process
setting through `LOG_LEVEL`; the former operator environment variables are
ignored (warning at startup, devices on INFO). See [Configuration](configuration.md).

## Hardening in `docker-compose.yaml`

| Setting                           | Value                                                                      |
| --------------------------------- | -------------------------------------------------------------------------- |
| `ports`                           | `127.0.0.1:${RCT_API_PORT:-8000}:8000` (TLS terminates at a reverse proxy) |
| `read_only`                       | `true`, with `/tmp` as tmpfs (`noexec,nosuid,nodev`)                       |
| `cap_drop`, `cap_add`             | `ALL`; `CHOWN`, `SETUID`, `SETGID` (entrypoint only)                       |
| `security_opt`                    | `no-new-privileges:true`                                                   |
| `pids_limit`, `mem_limit`, `cpus` | `128`, `256m`, `1.0`                                                       |
| `stop_grace_period`               | `1m`                                                                       |
| `logging`                         | json-file, 50 MB, 5 files                                                  |

## Startup and volume ownership

The container starts as root only to prepare the data volume, then runs the server as user
`rctapi` (uid/gid 10001), which receives SIGTERM directly.

- `DATA_DIR` (default `/app/data`) must be an absolute path and not a system directory such as `/`,
  `/etc` or `/app`. Change it only together with a matching volume mount and `ADMIN_DB_PATH`.
- A missing directory is created. Files owned by another user are handed to uid 10001; a fresh named
  volume already has the right owner.
- The directory gets mode 0700. The start fails if it is not writable or if files stay unreadable or
  owned by another user. In that case run `chown -R 10001:10001 <dir>` on the host, for example for
  a bind mount owned by another user.
- `serve` (the default), `validate` and options such as `--env-file` are passed to the application;
  any other command runs as `rctapi`.

## Health check

The image probes `GET /health` on the container's own address and `BIND_PORT`
with a Python one-liner; it contains neither curl nor wget.

## Build

Published images come from the release workflow. To build and push your own image, use
`docker/build.sh`. It needs `docker`, `git`, `python3` and `RELEASE_TOKEN`, a token with read access
to the private `Gill-Bates/python-libraries` repository. It builds `linux/amd64` only and pushes
`docker.cirrio.de/rct-manager:dev` (needs `docker login`; set `IMAGE=` to push elsewhere). The image
version, git SHA and build date are recorded in the image; the admin footer and startup banner show
the SHA as build hash `(abc1234)`.

The same steps without the script, building locally without pushing:

```sh
export RELEASE_TOKEN=<token-with-read-access>
docker buildx build -f docker/Dockerfile.wheels --target export \
  --secret id=python_libraries_token,env=RELEASE_TOKEN --output type=local,dest=wheel-artifact .
python3 tools/private_wheels.py verify wheel-artifact >/dev/null
docker build --build-context wheels=wheel-artifact/wheels -f docker/Dockerfile .
```

The token never enters an image layer.
