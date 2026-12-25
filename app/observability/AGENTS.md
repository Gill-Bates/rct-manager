<!-- Parent: ../AGENTS.md -->

# Metrics and in-process events

**Purpose:** Project cached state into metrics and publish bounded diagnostic events.

## Entry files

- `exporter.py`: Prometheus exposition from cache and counters.
- `event_hub.py`: typed pub/sub with bounded subscriber queues and replay buffers.
- `log_stream.py`: TSDB log filtering and plain event payloads.
- `logging_setup.py`: application logging configuration.
- `stats.py`: observable counters and statistics.

## Boundaries

- Metrics collection is a projection, not a trigger for hardware reads or writes.
- Keep TSDB logger selection in the producer; the hub remains domain-neutral.
- Accept watchdog records only from its supervisor logger for `metrics-export`.
- Preserve bounded replay and drop policies so slow subscribers cannot block producers.
- Keep the log handler additive to stdout and free of recursive logging.

## Owning tests

Paths are repository-root-relative: `tests/test_metrics.py`,
`tests/test_tsdb_log_stream.py`, `tests/test_export_pusher.py`.
