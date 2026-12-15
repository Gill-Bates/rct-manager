# Push Export

The service can push its metrics to a time-series database. Supported targets:

| Target | Notes |
| --- | --- |
| Prometheus | Existing `GET /metrics` endpoint, toggled on the GUI **Prometheus** page; independent of the push export |
| InfluxDB 2 | Writes to `/api/v2/write` with organization, bucket and token |
| QuestDB OSS 10.x | Writes to `/write` (ILP over HTTP); HTTP Basic Auth only |

Configure the target on the GUI **TSDB** page (secrets are write-only). Without a database type
nothing is exported. A saved change restarts the export at once. The fields of one backend are
saved together, once its required fields are filled. `DB_TYPE=influxdb_v2` or `DB_TYPE=questdb` and
the `INFLUXDB_*` / `QUESTDB_*` variables ([Environment Variables](environment.md)) only seed the
first start.

## What is exported

Every `interval` seconds (`METRICS_EXPORT_INTERVAL_SECONDS`) the samples that `/metrics`
shows are written as line protocol. Samples with the same labels form one point: the labels
(`device`, `endpoint`, `state`, `metric`) become tags and each series name becomes a float field.
Histogram buckets are not exported. Export health is part of `/metrics`
(`rct_export_pushes_total`, `rct_export_last_success_timestamp_seconds`).

## Event export

With `EVENT_EXPORT_ENABLED=true` every received sample is written with its own timestamp, and the
snapshot leaves the device value families out so no series has two writers. Service and transport
metrics stay in the snapshot. With `EVENT_SPOOL_ENABLED=true` events are stored durably in
`data/rct-events.db` and deleted only after the database confirmed the batch.

The at-least-once guarantee applies only to durably spooled events. Events that are still in the
memory queue (50 000 events, oldest dropped first) can be lost on a crash, and a repeated write can
leave duplicates in the QuestDB live table. In inbound mode with a TSDB setting the event export and the durable spool are on; during a TSDB
outage events are buffered and sent in order after recovery. Without a TSDB setting nothing is queued
or exported.
Queue, drops, spool and pushes are exported as
`rct_event_*` metrics. Details: [Inbound Push Gateway](../architecture/inbound-gateway.md#export-guarantees).

## History dataset

With `HISTORY_SYNC_ENABLED=true` the inverter's native logger series are written to a separate
dataset `<measurement>_history` (InfluxDB: bucket `INFLUXDB_HISTORY_BUCKET`; the live bucket only with
`INFLUXDB_HISTORY_SHARED_BUCKET=true`). Its retention is `HISTORY_RETENTION_DAYS` (default unlimited).
A longer retention found on the target is never applied silently; release it through the admin
dashboard or `POST /admin/api/history/approve-extension`. Materialized views are never written or
refreshed. QuestDB needs WAL tables with deduplication support. See
[retention semantics](../architecture/inbound-gateway.md#retention-semantics).

## Failures

An unreachable or rejecting database never affects the REST API or device polling. A failed
push is dropped (the next one carries current values), the delay doubles up to 300 s, and the
log shows the first failure and then each power of two, plus the recovery. QuestDB provisioning
(retention and rollup DDL) runs only when the set of metric columns changed and retries with its
own backoff; its failures do not mark the export as failed.

## QuestDB retention and downsampling

- `QUESTDB_DOWNSAMPLING=off` (the default) creates no rollup and applies `QUESTDB_RETENTION_DAYS`
  to the raw table. `0` keeps all data.
- `QUESTDB_DOWNSAMPLING=manual` creates no rollup and applies only the explicit
  `QUESTDB_RAW_RETENTION_DAYS` to the raw table. This value is required;
  `QUESTDB_RETENTION_DAYS` is ignored in this mode.
- `QUESTDB_DOWNSAMPLING=low` (1 min rollup, 30 days raw), `medium` (1 min, 7 days) or
  `high` (5 min, 1 day) creates a materialized view `<table>_rollup_<interval>_v<signature>` named
  from its interval and current column signature. `QUESTDB_RETENTION_DAYS` sets the view TTL.
- When that view definition would exceed 32 KiB per `/exec` request, the rollup is split across
  several views `<table>_rollup_<interval>_v<signature>_p<n>`. Each of them carries all tag
  columns and its own share of the metric columns; together they cover every metric. An existing
  single view for the same column set stays in use.
- With a rollup, `QUESTDB_RAW_RETENTION_DAYS` overrides the preset raw days and must not exceed
  the total retention unless the total is unlimited (`0`).
- The view is created after the first data arrived and covers the columns present at that time.
- A TTL that already exists and was not set by this service is never replaced.
  The raw TTL is only applied once every rollup view is refreshed.
- Rollup views replaced by a changed column set are reported in the log and never dropped.
