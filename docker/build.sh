#!/usr/bin/env bash
#
# docker/build.sh
# Copyright (C) 2026 Gill-Bates http://github.com/Gill-Bates
# SPDX-License-Identifier: MPL-2.0
#

# Local publication uses the same finished-image gates as the release workflow.

set -euo pipefail

usage() {
    printf '%s\n' 'Usage: docker/build.sh [--no-cache] [--progress=plain]' \
        'Environment: RELEASE_TOKEN, TRIVY_BINARY, TRIVY_SHA256, BUILD_EVIDENCE_DIR (existing external directory)' \
        'Optional: IMAGE (docker.cirrio.de/rct-manager), IMAGE_TAGS (dev), PLATFORM (linux/amd64)' \
        'Dependencies: docker, git, date, python3, sha256sum, mktemp, realpath, sleep'
}

ARTIFACT_DIR=""
SMOKE_CONTAINER=""
cleanup() {
    local rc=$?
    if [[ -n "$SMOKE_CONTAINER" ]]; then
        docker rm -f "$SMOKE_CONTAINER" >/dev/null 2>&1 || printf '%s\n' 'WARNING: smoke container cleanup failed' >&2
    fi
    if [[ -n "$ARTIFACT_DIR" ]]; then
        rm -rf -- "$ARTIFACT_DIR"
    fi
    return "$rc"
}

main() {
for argument in "$@"; do
    case "$argument" in
        --no-cache|--progress=plain) ;;
        --help|-h) usage; return 0 ;;
        *) printf 'ERROR: unsupported build argument: %s\n' "$argument" >&2; return 1 ;;
    esac
done
for command in docker git date python3 sha256sum mktemp realpath sleep; do
    if ! command -v "${command}" >/dev/null 2>&1; then
        echo "ERROR: required command not found: ${command}" >&2
        exit 1
    fi
done

configure_build
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
build_image "$@"
verify_image
publish_image
}

configure_build() {
if [ -z "${RELEASE_TOKEN:-}" ]; then
    echo "ERROR: RELEASE_TOKEN is not set (read access to the private gillbates-* packages)" >&2
    exit 1
fi
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
IMAGE="${IMAGE:-docker.cirrio.de/rct-manager}"
PLATFORM="${PLATFORM:-linux/amd64}"
case "$PLATFORM" in
    linux/amd64|linux/arm64) ;;
    *) printf 'ERROR: unsupported single platform: %s\n' "$PLATFORM" >&2; exit 1 ;;
esac
read -r -a TAGS <<< "${IMAGE_TAGS:-dev}"
for tag in "${TAGS[@]}"; do
    [[ "$tag" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]] || { printf 'ERROR: invalid tag: %s\n' "$tag" >&2; exit 1; }
done
[[ ${#TAGS[@]} -gt 0 ]] || { printf '%s\n' 'ERROR: no publication tag' >&2; exit 1; }
: "${TRIVY_BINARY:?provide a checksum-verified Trivy release binary}"
: "${TRIVY_SHA256:?provide the SHA-256 of the reviewed Trivy release binary}"
: "${BUILD_EVIDENCE_DIR:?provide an existing external directory for retained build evidence}"
[[ "$TRIVY_SHA256" =~ ^[0-9a-f]{64}$ && -x "$TRIVY_BINARY" ]] || { printf '%s\n' 'ERROR: invalid scanner input' >&2; exit 1; }
SCANNER_HASH="$(sha256sum "$TRIVY_BINARY")"
[[ "${SCANNER_HASH%% *}" == "$TRIVY_SHA256" ]] || { printf '%s\n' 'ERROR: Trivy binary checksum mismatch' >&2; exit 1; }
EVIDENCE_PARENT="$(realpath "$BUILD_EVIDENCE_DIR")"
[[ -d "$EVIDENCE_PARENT" && "$EVIDENCE_PARENT" != "$REPO_ROOT" && "$EVIDENCE_PARENT" != "$REPO_ROOT/"* ]] \
    || { printf '%s\n' 'ERROR: build evidence must be outside the repository' >&2; exit 1; }
EVIDENCE_DIR="$(mktemp -d "$EVIDENCE_PARENT/rct-build.XXXXXXXX")"
printf 'Build evidence: %s\n' "$EVIDENCE_DIR" >&2

if ! APP_VERSION="$(python3 -c '
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    version = tomllib.load(f).get("project", {}).get("version")
if not isinstance(version, str) or not version:
    raise SystemExit(1)
print(version)
' "${REPO_ROOT}/pyproject.toml")"; then
    echo "ERROR: could not read [project].version from ${REPO_ROOT}/pyproject.toml" >&2
    exit 1
fi

GIT_SHA="$(git -C "${REPO_ROOT}" rev-parse HEAD 2>/dev/null || echo unknown)"
BUILD_DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

echo "Building ${IMAGE} for ${TAGS[*]} (APP_VERSION=${APP_VERSION} GIT_SHA=${GIT_SHA} BUILD_DATE=${BUILD_DATE})" >&2

# A push's OCI revision label must match what is actually built: no
# "unknown" sha silently standing in for a resolvable one.
if [ "${GIT_SHA}" = "unknown" ] || [ -z "${GIT_SHA}" ]; then
    echo "ERROR: refusing to push with an unresolved GIT_SHA; the image's OCI revision label would be meaningless" >&2
    exit 1
fi
}

build_image() {
ARTIFACT_DIR="$(mktemp -d)"
BUILD_REF="${IMAGE}:verified-${EVIDENCE_DIR##*/}"
docker buildx build \
    --platform "$PLATFORM" \
    --pull \
    --target export \
    --secret id=python_libraries_token,env=RELEASE_TOKEN \
    --output "type=local,dest=${ARTIFACT_DIR}" \
    -f "${SCRIPT_DIR}/Dockerfile.wheels" \
    "${REPO_ROOT}"
python3 "${REPO_ROOT}/tools/private_wheels.py" --lock "${REPO_ROOT}/uv.lock" verify "${ARTIFACT_DIR}" >/dev/null
python3 "${REPO_ROOT}/tools/private_wheels.py" --lock "${REPO_ROOT}/uv.lock" expected > "$ARTIFACT_DIR/expected.txt"
docker buildx build \
    --platform "$PLATFORM" \
    --target runtime \
    --pull \
    --build-context "wheels=${ARTIFACT_DIR}/wheels" \
    --build-arg APP_VERSION="${APP_VERSION}" \
    --build-arg GIT_SHA="${GIT_SHA}" \
    --build-arg BUILD_DATE="${BUILD_DATE}" \
    -f "${SCRIPT_DIR}/Dockerfile" \
    -t "$BUILD_REF" \
    --load \
    "$@" \
    "${REPO_ROOT}"
IMAGE_ID="$(docker image inspect --format '{{.Id}}' "$BUILD_REF")"
[[ "$IMAGE_ID" =~ ^sha256:[0-9a-f]{64}$ ]] || { printf '%s\n' 'ERROR: invalid built image ID' >&2; exit 1; }
printf '%s\n' "$IMAGE_ID" > "$EVIDENCE_DIR/image-id"
}

verify_image() {
site=/opt/venv/lib/python3.14/site-packages
docker run --rm --platform "$PLATFORM" --network none --entrypoint python \
    -v "$ARTIFACT_DIR/checker:/check:ro" -v "$ARTIFACT_DIR/expected.txt:/expected.txt:ro" \
    "$IMAGE_ID" /check/check_private_packages.py tree "$site" \
    --expected /expected.txt --local-wheel-prefix file:///tmp/libs-wheels/
docker run --rm --platform "$PLATFORM" --network none --entrypoint python \
    -v "$REPO_ROOT/tools/private_wheels.py:/check/private_wheels.py:ro" \
    "$IMAGE_ID" /check/private_wheels.py imports "$site" > "$EVIDENCE_DIR/native-imports"
SMOKE_CONTAINER="$(docker run -d --platform "$PLATFORM" --network none \
    -e BIND_ADDRESS=0.0.0.0 -e ALLOW_NON_LOOPBACK_BIND=true \
    -e "HMAC_SECRET=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" "$IMAGE_ID")"
healthy=false
for ((attempt=0; attempt<60; attempt++)); do
    state="$(docker inspect --format '{{.State.Status}} {{.State.Health.Status}}' "$SMOKE_CONTAINER")"
    if [[ "$state" == 'running healthy' ]]; then healthy=true; break; fi
    if [[ "$state" != running* ]]; then break; fi
    sleep 1
done
docker logs "$SMOKE_CONTAINER" > "$EVIDENCE_DIR/smoke.log" 2>&1
[[ "$healthy" == true ]] || { printf '%s\n' 'ERROR: finished image did not become healthy' >&2; exit 1; }
[[ "$(docker exec "$SMOKE_CONTAINER" stat -c '%u' /proc/1)" == 10001 ]] \
    || { printf '%s\n' 'ERROR: server did not drop privileges' >&2; exit 1; }
docker exec "$SMOKE_CONTAINER" python -c 'import app.core.config, app.api.app_factory'
[[ "$(docker exec "$SMOKE_CONTAINER" python -c "import tomllib; print(tomllib.load(open('/app/pyproject.toml','rb'))['project']['version'])")" == "$APP_VERSION" ]] \
    || { printf '%s\n' 'ERROR: image version differs from the manifest' >&2; exit 1; }
run_scanner --version > "$EVIDENCE_DIR/scanner-version"
printf '{}\n' > "$ARTIFACT_DIR/trivy.yaml"
# Source secrets and misconfiguration remain owned by gate.yml; this scan covers all image vulnerabilities.
run_scanner image --config "$ARTIFACT_DIR/trivy.yaml" --image-src docker \
    --scanners vuln --vuln-type os,library --list-all-pkgs --severity UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL \
    --ignore-unfixed=false --skip-db-update=false --skip-java-db-update=false --offline-scan=false --exit-code 0 \
    --ignorefile /dev/null --format json --output "$EVIDENCE_DIR/trivy.json" --cache-dir "$ARTIFACT_DIR/trivy-cache" "$IMAGE_ID"
python3 "$REPO_ROOT/tools/trivy_report.py" status "$EVIDENCE_DIR/trivy.json" \
    --expect-class os-pkgs --expect-class lang-pkgs --expect-artifact "$IMAGE_ID" \
    --ignorefile "$REPO_ROOT/.trivyignore" --fail-on-findings --verdict-file "$EVIDENCE_DIR/trivy.status"
}

run_scanner() (
    local scanner="$TRIVY_BINARY" variable
    # Only database mirror locations may vary; standard proxy and CA environment stays available.
    for variable in "${!TRIVY_@}"; do
        case "$variable" in
            TRIVY_DB_REPOSITORY|TRIVY_JAVA_DB_REPOSITORY) ;;
            *) unset "$variable" ;;
        esac
    done
    "$scanner" "$@"
)

publish_image() {
# The existing publisher checks the unique local tag against the scanned ID immediately before pushing.
PYTHONPATH="$REPO_ROOT/tools" python3 -c \
    'import argparse, sys; from release_publish import run_push; run_push(argparse.Namespace(ref=sys.argv[1], expect_id=sys.argv[2], out=sys.argv[3]))' \
    "$BUILD_REF" "$IMAGE_ID" "$EVIDENCE_DIR/digest"
read -r DIGEST < "$EVIDENCE_DIR/digest" || [[ -n "$DIGEST" ]]
for tag in "${TAGS[@]}"; do
    docker buildx imagetools create --prefer-index=false --tag "$IMAGE:$tag" "$IMAGE@$DIGEST"
    [[ "$(docker buildx imagetools inspect "$IMAGE:$tag" --format '{{.Manifest.Digest}}')" == "$DIGEST" ]] \
        || { printf 'ERROR: published tag %s differs from the verified digest\n' "$tag" >&2; exit 1; }
done
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi
