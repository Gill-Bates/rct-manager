# Metrics Storage

The service can record metrics locally or push them to a time-series database. Supported paths:

| Target | Notes |
| --- | --- |
| Prometheus | Existing `GET /metrics` endpoint, toggled on the GUI **Prometheus** page; independent of the push export |
| Internal (default) | Persistent local numeric history in `metrics-internal.db`; no external connection or credentials |
| InfluxDB 2 | Writes to `/api/v2/write` with organization, bucket and token |
| QuestDB OSS 10.x | Writes to `/write` (ILP over HTTP); HTTP Basic Auth only |

Configure the target on the GUI **TSDB** page's **Settings** tab (secrets are write-only) and switch **Enable export**
on. With recording/export switched off (the default), no metrics are captured. A saved change restarts the recorder or exporter at once. The fields of one backend are
saved together, once its required fields are filled. The variables below only set the values at the
first start.

The **TSDB** page has three tabs:

| Tab | Contents |
| --- | --- |
| **Settings** | Export control, target database settings, connection and export settings. Apply related changes together with **Apply changes** |
| **Caching** | Internal history observations, or the selected external target's pending/quarantined batches and last confirmed export |
| **Log** | Live export log with a bounded recent history |

## Variables

| Variable | Default | Meaning |
| --- | --- | --- |
| `DB_TYPE` | `internal` | `internal`, `influxdb_v2` or `questdb`; an empty value selects Internal |
| `METRICS_EXPORT_ENABLED` | `false` | `true` starts local recording or external pushing; `false` retains settings and stored data |
| `INTERNAL_RETENTION_DAYS` | `7` | Local numeric-history retention, 1 to 36,500 days |
| `METRICS_EXPORT_INTERVAL_SECONDS` | `30` | 5 to 3600 |
| `INFLUXDB_HOSTNAME`, `QUESTDB_HOSTNAME` | unset | Host name or `http(s)` URL (required for the chosen target) |
| `INFLUXDB_PORT`, `QUESTDB_PORT` | `8086`, `9000` | Port, unless the URL names one |
| `INFLUXDB_TLS_ENABLED`, `QUESTDB_TLS_ENABLED` | `false` | Use TLS |
| `INFLUXDB_VERIFY_TLS`, `QUESTDB_VERIFY_TLS` | `true` | Verify the server certificate |
| `INFLUXDB_MEASUREMENT_NAME`, `QUESTDB_MEASUREMENT_NAME` | `rct` | Measurement or table name |
| `INFLUXDB_ORGANIZATION`, `INFLUXDB_BUCKET`, `INFLUXDB_TOKEN` | unset | All required for InfluxDB |
| `QUESTDB_USERNAME`, `QUESTDB_PASSWORD` | unset | Set both or neither |
| `INFLUXDB_ALLOW_PLAINTEXT_CREDENTIALS`, `QUESTDB_ALLOW_PLAINTEXT_CREDENTIALS` | `false` | See the warning below |
| `QUESTDB_DOWNSAMPLING`, `QUESTDB_RETENTION_DAYS`, `QUESTDB_RAW_RETENTION_DAYS` | `off`, `365`, unset | See [QuestDB retention](#questdb-retention-and-downsampling) |

!!! warning "Credentials over plain HTTP"
    Credentials are refused for a non-loopback target without TLS. Enable TLS, or set the matching
    `*_ALLOW_PLAINTEXT_CREDENTIALS=true` on a trusted network only.

## What is exported

Internal records bounded numeric snapshots at the capture time in UTC microseconds. It uses the
same metric names and labels as the periodic metrics collector, but stores values as gauge
observations because that collector does not supply original event timestamps or counter kinds.
The local file is beside the admin database and survives process restarts. Completed hours are
compressed; retention advances an hour-aligned raw floor. Reducing retention removes old history;
increasing it does not restore removed data.

The Caching tab reports observed series, uncompressed points, compressed chunks, retention and
last confirmed local write. Uncompressed points are not the total historical sample count.
Paused or failed observations stay Unknown. External modes retain their own FIFO queues and
do not add to Internal history; acknowledging external delivery never deletes local history.

Every `interval` seconds (`METRICS_EXPORT_INTERVAL_SECONDS`) the samples that `/metrics`
shows are written to the selected external target as line protocol. Samples with the same labels form one point: the labels
(`device`, `endpoint`, `state`, `metric`) become tags and each series name becomes a float field.
Histogram buckets are not exported. Export health is part of `/metrics`
(`rct_export_pushes_total`, `rct_export_last_success_timestamp_seconds`).

## Failures

The following delivery and queue rules apply to InfluxDB 2 and QuestDB. Internal history does not
use a delivery queue; a failed local write is reported as unavailable, never as a successful capture.

An unreachable or rejecting database never stops the REST API or device polling. Every sampled
payload is persisted with its original timestamp before transmission, using `gillbates-tsdb-sqlite`.
Sampling continues at the configured interval during an outage; failed delivery attempts back off
up to 300 seconds. Queued records are replayed in order and removed only after confirmed delivery
or a durable quarantine copy of a permanently rejected payload.

The queue survives application restarts and disabling export. Re-enabling the same target resumes
delivery. Each backend, endpoint and destination has a separate queue under `metrics-buffer/` next
to the admin database. Changing targets leaves the previous queue intact; credential rotation does
not select a new queue. Keep this directory on the persistent local data volume, not on NFS or SMB.

InfluxDB payloads explicitly rejected for retention, invalid content or an unsplittable request size
are retained unchanged in a separate `<target-hash>.rejected.db` store. They no longer block newer
metrics and are not automatically resent. Authentication, destination configuration and transport
failures remain in the active queue for recovery. Quarantine records and bytes are exposed in the
buffer status; they do not count as successful delivery. Quarantining copies the record durably
before acknowledging its active entry. A crash between those operations can duplicate the
quarantine copy, but does not discard the source payload.

Delivery is at least once. A crash after external acceptance but before local acknowledgement can
send the same timestamped payload again. InfluxDB overwrites an identical series and timestamp;
QuestDB can retain duplicate rows unless its table has appropriate deduplication enabled.

The queue has no automatic age or row eviction. Provision enough disk space for the expected outage.
A full disk or unavailable local store is reported as a buffer error; metrics that cannot be
persisted are not sent or reported as successfully buffered. The TSDB status API exposes buffer
availability, queued records, payload bytes and the oldest enqueue time, shown on **TSDB** under **Caching**. The corresponding
[Prometheus metrics](../api/prometheus.md#service-metrics) are available on `/metrics`.
Buffered records do not count as successful exports.

Buffer counts refer to payload batches, not individual metric samples. Payload sizes exclude
SQLite file overhead. The oldest timestamp is the local enqueue time. When export is paused,
the buffer remains on disk but is not freshly measured; unavailable or unobserved values are not
reported as zero. Local buffer availability does not establish external database health.

The log reports the first delivery failure, subsequent powers of two and recovery. QuestDB
provisioning uses its own backoff; its failures do not mark a confirmed write as failed. Rollup
health is checked periodically, even when the set of metric columns is unchanged.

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
