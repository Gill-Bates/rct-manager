# API Overview

The REST API is versioned under `/api/v1`. Responses are JSON; errors follow RFC 9457 problem
details (`application/problem+json`, see [Errors](errors.md)). Every response, including `/health`,
`/metrics`, `/docs` and errors, carries `Cache-Control: no-store`.

## Authentication

Public device routes use `Authorization: Bearer <token>` by default. `GET /health` is token-free;
enabled documentation is public, and `/metrics` has its own token and trusted-peer policy. Admin
cookie sessions do not authorize public device routes. See
[Authentication](../configuration/authentication.md) and [Prometheus Metrics](prometheus.md).

## Interactive documentation

With documentation enabled (GUI **Settings**, `DOCS_PUBLIC`) Swagger UI (`/docs`) and the OpenAPI document (`/openapi.json`) are served
without a token; both count against the rate limit. Disabling documentation returns 404 for these
routes and their self-hosted `/docs-assets` files immediately.

## Request bounds

Explicit metric batches contain at most 32 distinct names; `fresh=true` batches require an explicit
list of at most 8. The catalog's default preselected set is bounded separately at startup. Request
bodies are limited to 512 KiB, and daily-consumption ranges to 60 inclusive days. Limits are checked
before the associated device work. See [Endpoints](endpoints.md).

Internal TSDB recording does not add a public history-query API. The metric routes return current
readings, the consumption routes return local daily totals, and the plan route returns a read-only
charging plan.

## Vendor-neutral contract

Paths, error keys and status codes do not depend on the vendor; another adapter fills the same
fields.
Vendor-specific data (object ids, protocol types, frame counters, slave discovery) lives only under
`/api/v1/vendor/rct/`.

| Resource | Fields |
| --- | --- |
| Metric descriptor | `name`, `unit`, `value_type` (`boolean`, `integer`, `number`, `string`, `enum`, `object`), `writable`, `preselected` |
| Device | `device_id`, `display_name`, `role` (`master`, `slave`, `standalone`), `ready` |
| Metric value | `name`, `value`, `unit`, `timestamp` (UTC), `age_seconds`, `stale`, `source` (`device`, `cache`); optional `stale_reason`, `freshness`, `enum_value`, `enum_label` |
| Write result | `device_id`, `name`, `written_value`, `readback_value`, `confirmed`, `send_unconfirmed`, `timestamp` |
| Action result | `device_id`, `name`, `requested_value`, `readback_value`, `action_confirmed` (always `false`), `action_note`, `timestamp` |
| Readiness | `device_id`, `state`, `last_success_at`, `last_heartbeat_at`, `consecutive_failures`, `queue_length`, `foreign_access_suspected`, `liveness_source`, `transactions`, `failures`, `cache_hits`, `cache_misses`, `periodic_available` (`null`: periodic reads not configured), `periodic_setup_failures` |
