<!-- Parent: ../AGENTS.md -->

# Metrics storage and delivery

**Purpose:** Capture internal metrics history and deliver durable external TSDB payloads.

## Entry files

- `lineprotocol.py`: tag grouping and float fields using backend-specific package formatters.
- `pusher.py`: capture, bounded delivery, retry and acknowledgement orchestration.
- `buffer.py`: target-specific FIFO backed by `gillbates-tsdb-sqlite`.
- `internal.py`: local numeric capture history independent of the delivery FIFO.
- `questdb_admin.py`: QuestDB provisioning and retention administration.

## Boundaries

- Use the public InfluxDB and QuestDB formatters, preserving backend-specific identity validation.
- Retain tag grouping, float columns and original capture timestamps before enqueueing.
- Persist before sending; acknowledge only confirmed delivery and retain rejected payloads in quarantine.
- Preserve target isolation and restart-safe FIFO order; internal history is not delivery backlog.
- Cancellation must join client/storage cleanup before another exporter takes ownership.

## Owning tests

Paths are repository-root-relative: `tests/test_export_pusher.py`,
`tests/test_export_config.py`, `tests/test_questdb_admin.py`, `tests/test_export_admin.py`.
