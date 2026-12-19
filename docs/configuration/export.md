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
  from its interval and the hash of its definition and current columns. `QUESTDB_RETENTION_DAYS`
  sets the view TTL. Views and the ownership ledger `_rct_export_retention` start empty: views
  and the `_rct_export_state` table of earlier builds are neither read nor adopted, stay in the
  database and can be dropped by the administrator.
- When that view definition would exceed 32 KiB per `/exec` request, the rollup is split across
  several views `<table>_rollup_<interval>_v<signature>_p<n>`. Each of them carries all tag
  columns and its own share of the metric columns; together they cover every metric. An existing
  single view for the same column set stays in use.
- With a rollup, `QUESTDB_RAW_RETENTION_DAYS` overrides the preset raw days and must not exceed
  the total retention unless the total is unlimited (`0`).
- The view is created after the first data arrived and covers the columns present at that time.
- A TTL that already exists and was not set by this service is never replaced.
  The raw TTL is only applied once every rollup view has refreshed past the data written.
- Rollup views replaced by a changed column set are reported in the log and never dropped.
