<!-- Parent: ../AGENTS.md -->

# grafana/ — QuestDB dashboard

**Purpose:** Maintain the importable Grafana dashboard for exported RCT telemetry.

## Key files

- `dashboard_questdb.json`: dashboard, datasource/table/device variables and raw/rollup SQL panels.
- `../app/observability/names.py`: metric names.
- `../app/export/lineprotocol.py`: backend field grouping and encoding.
- `../app/export/questdb_admin.py`: materialized-view and retention provisioning.
- `../tests/test_questdb_admin.py`: rollup-column discovery contract.

## Contracts and checks

- Preserve timestamp, device and exported field names; confirm units before changing panel transformations.
- Keep table and device selection coherent across panels and variable queries.
- Discover the valid rollup view holding rct_grid_power_watts_avg through materialized_views();
  content-hashed view names and split column sets must not be hardcoded.
- Keep long-range queries on the rollup and export gaps visible rather than filling them with fabricated samples.
- Validate JSON and cross-check SQL with the exporter and provisioner when the dashboard changes.
- A JSON parse or fake QuestDB test does not establish live query results or visual rendering.
- No live Grafana import, publish or QuestDB query is authorized by this file.
