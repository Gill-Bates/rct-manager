# syntax=docker/dockerfile:1

# Keep the same Python minor version in the build and runtime stages.
ARG PYTHON_IMAGE=python:3.14-slim

# --- Private packages: built as stripped wheels and checked before any layer is kept ---
FROM ${PYTHON_IMAGE} AS libs
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    build-essential ca-certificates git \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY pyproject.toml ./
COPY docker/check_private_packages.py /opt/check_private_packages.py
# The token is a BuildKit secret (`--secret id=python_libraries_token,env=RELEASE_TOKEN`), scoped by a
# credential helper to this RUN; the check runs in the same RUN, so no unchecked layer is cached.
RUN --mount=type=secret,id=python_libraries_token,required=true \
    set -euo pipefail; \
    export GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=2 \
        GIT_CONFIG_KEY_0=credential.https://github.com/Gill-Bates/python-libraries.git.helper \
        GIT_CONFIG_VALUE_0='!f() { echo username=x-access-token; echo "password=$(cat /run/secrets/python_libraries_token)"; }; f' \
        GIT_CONFIG_KEY_1=credential.useHttpPath GIT_CONFIG_VALUE_1=true; \
    python -c 'import tomllib; print("\n".join(r for r in tomllib.load(open("pyproject.toml", "rb"))["project"]["dependencies"] if r.lower().startswith("gillbates-")))' \
        > /tmp/private-requirements.txt; \
    expected="$(wc -l < /tmp/private-requirements.txt)"; \
    (( expected > 0 )) || { echo "pyproject.toml lists no gillbates-* requirement" >&2; exit 1; }; \
    tr '\n' '\0' < /tmp/private-requirements.txt \
        | xargs -0 -n1 -P"$expected" pip wheel --no-cache-dir --no-deps --wheel-dir /wheels; \
    built="$(find /wheels -name 'gillbates_*.whl' | wc -l)"; \
    (( built == expected )) || { echo "built ${built} gillbates wheels, expected ${expected}" >&2; exit 1; }; \
    python /opt/check_private_packages.py --require-stripped wheels /wheels; \
    rm -f /tmp/private-requirements.txt

# --- Build stage: virtual environment with the runtime dependencies ---------
FROM ${PYTHON_IMAGE} AS build
SHELL ["/bin/sh", "-eu", "-c"]
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src

# uv.lock is the dependency manifest and pins every package, so the image installs
# what CI tested; only the runtime dependencies are installed (no extras, no project).
# The gillbates-* packages arrive as checked stripped wheels from the libs stage; --no-install-package
# keeps uv from refetching them by git tag, so this stage needs no git or token.
ARG UV_VERSION=0.13.15
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
COPY pyproject.toml uv.lock ./
RUN --mount=type=bind,from=libs,source=/wheels,target=/tmp/libs-wheels \
    apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends build-essential ca-certificates \
    && pip install --no-cache-dir "uv==${UV_VERSION}" \
    && skip="" \
    && for w in /tmp/libs-wheels/gillbates_*.whl; do \
         n="$(basename "$w")"; skip="$skip --no-install-package $(printf '%s' "${n%%-*}" | tr _ -)"; \
       done \
    && uv sync --locked --no-install-project --no-cache $skip \
    && uv pip install --python /opt/venv/bin/python --no-cache --no-deps /tmp/libs-wheels/gillbates_*.whl \
    && /opt/venv/bin/python -c "import gillbates_rct_history, gillbates_rct_protocol" \
    && find /opt/venv -type d -name __pycache__ -path "*/gillbates_*" -prune -exec rm -rf {} + \
    && find /opt/venv -path "*/gillbates_*.dist-info/uv_cache.json" -delete \
    && rm -rf /var/lib/apt/lists/*

# --- Runtime stage -----------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime
SHELL ["/bin/sh", "-eu", "-c"]

ENV PYTHONUNBUFFERED=1 \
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
