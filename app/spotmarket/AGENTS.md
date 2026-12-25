<!-- Parent: ../AGENTS.md -->

# Spot-market prices

**Purpose:** Fetch and cache normalized day-ahead prices for planning and dashboard use.

## Entry files

- `energy_charts.py`: Fraunhofer Energy-Charts provider and response validation.
- `models.py`: provider configuration and EUR/kWh interval/snapshot contracts.
- `metadata.py`: bidding-zone metadata handling.
- `snapshot_cache.py`: bounded last-known-good dashboard cache.

## Boundaries

- Provider endpoints are fixed HTTPS origins, not operator-editable URLs.
- Preserve same-origin redirects, bounded responses, timeout and retry limits.
- Keep source units explicit and normalize to EUR/kWh without guessing unknown units.
- Validate ordered quarter-hour coverage with timezone-aware timestamps, including DST days.
- Preserve last-known-good snapshots and distinguish unpublished tomorrow data from provider failure.

## Owning tests

Paths are repository-root-relative: `tests/test_spotmarket.py`,
`tests/test_optimizer_service.py`, `tests/test_forecast_refresh.py`.
