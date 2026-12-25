<!-- Parent: ../AGENTS.md -->

# HTTP application assembly

**Purpose:** Assemble the FastAPI application, shared runtime and HTTP lifecycle.

## Entry files

- `app_factory.py`: device graph, service wiring, background jobs and lifespan cleanup.
- `runtime.py`: ports exposed through `app.state.runtime` and export shutdown state.
- `server.py`: `GracefulServer` and signal registration through `install_loop_handlers`.
- `models.py`: vendor-neutral response models.
- `write_surface.py`: classification of the write-only HTTP surface.

## Boundaries

- Keep vendor response types out of neutral models and adapter imports out of routers.
- Preserve the first-start password-change gate before starting background jobs.
- Supervise only metrics export with the watchdog; hang detection is not enabled.
- Set the export shutdown barrier before drain, including queued work not yet started.
- Join exporter cleanup before replacement can take delivery-FIFO ownership.
- Signal handler restoration does not replace the ordered RCT shutdown coordinator.

## Owning tests

Paths are repository-root-relative: `tests/test_server.py`,
`tests/test_shutdown_properties.py`, `tests/test_structure_smoke.py`,
`tests/test_api_examples.py`, `tests/test_tsdb_log_stream.py`.
