<!-- Parent: ../AGENTS.md -->

# docs/api/ — API reference

**Purpose:** Document the public HTTP and Prometheus contracts for clients.

## Key files

- `overview.md`: authentication, interactive documentation and request bounds.
- `endpoints.md`: read, write, readiness, dispatch, energy and consumption endpoints.
- `errors.md`: error responses.
- `prometheus.md`: exported metrics, freshness and scraping.

## Contracts and checks

- Compare routes and response fields with `../../app/api/routers/` and `../../app/api/models.py`.
- Compare error examples with `../../app/api/problems.py`; preserve status codes and machine-readable fields.
- Check metrics against `../../app/observability/exporter.py` and `../../app/observability/names.py`.
- Describe vendor-neutral APIs separately from vendor-specific operations and their write gates.
- Link authentication details to `../configuration/authentication.md` rather than duplicating them.
- Existing example coverage lives in `../../tests/test_api_examples.py`; metrics coverage is in
  `../../tests/test_metrics.py`. Runtime examples require an authorized test target.
- Apply the parent site's navigation and link checks when reference pages change.
