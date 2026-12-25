<!-- Parent: ../AGENTS.md -->

# docker/ — Container build and startup

**Purpose:** Own the private-wheel builder, manager image, entrypoint, Compose example and local publisher.

## Key files

- `Dockerfile.wheels`, `Dockerfile.wheels.dockerignore`: isolated private build and checked artifact export.
- `Dockerfile`: wheels, uv, requirements, build and runtime stages; digest-pinned Python base and locked installs.
- `entrypoint.sh`: validated data path, ownership repair and gosu drop to rctapi (10001:10001).
- `docker-compose.yaml`: rct-api service, required tag/secret, loopback publishing and persistent data volume.
- `build.sh`: single-platform build, finished-image checks and guarded publication.
- `README_DOCKER.md`: existing container overview; keep its renderer contract when updating it.

## Contracts and checks

- Build context is the repository root; the runtime consumes the verified named wheels context, not private sources.
- Preserve builder/runtime base alignment, locked hash installs and the producer-owned wheel/tree checker.
- Preserve entrypoint path guards and privilege drop for every argv path, including overridden commands.
- Compose's read-only root, data volume, capabilities and grace period must remain coherent with startup and shutdown.
- Local publication requires RELEASE_TOKEN, TRIVY_BINARY, TRIVY_SHA256 and an existing external BUILD_EVIDENCE_DIR;
  PLATFORM is one of linux/amd64 or linux/arm64. IMAGE and IMAGE_TAGS select the publication target.
- The local path loads one image, records its ID, checks tree/imports/health/UID/version and the full scan,
  then uses the existing ID-guarded publisher. Aliases use its digest; never rebuild or bypass checks with --push.
- `../setup.conf` delegates its Manual Build block here. Preserve controlled scanner configuration and full reports.
- Existing owners are `../tests/test_private_wheels.py` and `../tests/test_docker_entrypoint.py`.
- For changes, use Bash syntax/ShellCheck and Docker/Compose checks as authorized; mocked checks are not live-image proof.
- These instructions authorize no build, image run, scan, push, deployment or hardware execution.
