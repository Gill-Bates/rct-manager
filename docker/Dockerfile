# syntax=docker/dockerfile:1

# Builder (docker/Dockerfile.wheels) and runtime share one Python base digest; the contract tests keep them equal.
ARG PYTHON_IMAGE=python:3.14-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f

# The tested gillbates-* wheels arrive as the named context `wheels` (the wheels/ directory of the
# verified artifact); this empty stage only keeps the file parseable without it.
FROM scratch AS wheels

# uv only exports the locked public requirements here; it never reaches the runtime image.
FROM ${UV_IMAGE} AS uv
FROM ${PYTHON_IMAGE} AS requirements
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
COPY --from=uv /uv /usr/local/bin/uv
RUN --mount=type=bind,source=pyproject.toml,target=/src/pyproject.toml \
    --mount=type=bind,source=uv.lock,target=/src/uv.lock \
    cd /src \
    && uv export --frozen --no-dev --no-emit-project --no-annotate --no-header | { grep -v '^gillbates-' || true; } > /requirements.txt \
    && test -s /requirements.txt

# --- Build stage: virtual environment with the runtime dependencies ---------
# Public packages install from the hashed export of uv.lock (wheels only); the gillbates-* packages
# are the stripped wheels the gate verified, checked against uv.lock. No git, compiler, token or uv here.
FROM ${PYTHON_IMAGE} AS build
SHELL ["/bin/sh", "-eu", "-c"]
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1
RUN python -m venv --without-pip /opt/venv
RUN --mount=type=bind,from=wheels,target=/tmp/libs-wheels \
    --mount=type=bind,from=requirements,source=/requirements.txt,target=/tmp/requirements.txt \
    --mount=type=bind,source=tools/private_wheels.py,target=/tmp/private_wheels.py \
    --mount=type=bind,source=uv.lock,target=/tmp/uv.lock \
    pip --python /opt/venv/bin/python install --require-hashes --only-binary :all: --no-deps -r /tmp/requirements.txt \
    && python /tmp/private_wheels.py --lock /tmp/uv.lock wheels /tmp/libs-wheels > /tmp/wheel-paths \
    && xargs -a /tmp/wheel-paths pip --python /opt/venv/bin/python install --no-deps \
    && rm -f /tmp/wheel-paths \
    && pip --python /opt/venv/bin/python check \
    && /opt/venv/bin/python -c 'import importlib, pathlib; [importlib.import_module(w.name.split("-")[0]) for w in pathlib.Path("/tmp/libs-wheels").glob("gillbates_*.whl")]' \
    && find /opt/venv -type d -name __pycache__ -path "*/gillbates_*" -prune -exec rm -rf {} +

# --- Runtime stage -----------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
SHELL ["/bin/sh", "-eu", "-c"]

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RCT_API_CONTAINER=1 \
    PATH=/opt/venv/bin:$PATH

# Pick up Debian security fixes already published for the base image and install
# gosu for the entrypoint's privilege drop. The docker-clean hook is removed so
# the BuildKit cache mounts keep the packages.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends gosu \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /opt/venv /opt/venv

# The service never installs anything at runtime; pip is a scanner-finding magnet.
RUN /usr/local/bin/python -m pip uninstall -y pip \
    && groupadd --gid 10001 rctapi \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin rctapi

WORKDIR /app
COPY app ./app
COPY run.py pyproject.toml LICENSE CHANGELOG.md ./
COPY --chmod=755 docker/entrypoint.sh /entrypoint.sh
# Fail the build on a syntax error or CRLF line endings (the shebang would break).
RUN bash -n /entrypoint.sh \
    && ! grep -q "$(printf '\r')" /entrypoint.sh
RUN python -m compileall -q /app/run.py /app/app \
    && chmod -R a+rX,a-w /app \
    && mkdir -p /app/data \
    && chown 10001:10001 /app/data \
    && chmod 0700 /app/data
# No USER: the container starts as root so /entrypoint.sh can repair the data
# volume ownership, then drops to rctapi (10001:10001) with gosu.

# Declared last so per-build values do not invalidate the layers above.
ARG APP_VERSION="unknown"
ARG GIT_SHA="unknown"
ARG BUILD_DATE="unknown"
ENV GIT_SHA=${GIT_SHA} \
    BUILD_DATE=${BUILD_DATE}
LABEL org.opencontainers.image.title="rct-api" \
      org.opencontainers.image.licenses="MPL-2.0" \
      org.opencontainers.image.description="Vendor-neutral REST gateway for RCT Power inverters" \
      org.opencontainers.image.source="https://github.com/Gill-Bates/docker-repo" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      org.opencontainers.image.created="${BUILD_DATE}"

# /health is token-free. The probe targets the container's own address, not loopback, so a
# loopback BIND_ADDRESS (unreachable through any port mapping) turns the container unhealthy.
# The port follows BIND_PORT from settings.env; the image ships no HTTP client tools.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os,socket,urllib.request as u; u.urlopen('http://%s:%s/health' % (socket.gethostbyname(socket.gethostname()), os.environ.get('BIND_PORT', '8000')), timeout=3)"]

# Exec form; the entrypoint ends in `exec gosu`, so the server is PID 1 and receives SIGTERM
# directly for its graceful shutdown.
ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
