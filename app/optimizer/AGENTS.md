<!-- Parent: ../AGENTS.md -->

# Charging plans and forecasts

**Purpose:** Produce read-only charging plans from prices, forecasts and battery state.

## Entry files

- `planner.py`: pure dry-run optimizer and explicit planning parameters.
- `greedy.py`: deterministic greedy optimization strategy.
- `service.py`: source wiring, recomputation and plan freshness.
- `consumption.py`: measured-history aggregation and consumption forecasting.
- `scheduler.py`: current-plan scheduling and active-slot selection.

## Boundaries

- Keep algorithms pure; execution belongs to the Energy Manager's gated handoff.
- Preserve quarter-hour alignment, effective SoC limits and non-overlapping slot contracts.
- Retain each algorithm's explicit missing-input rules rather than inventing measured zeroes.
- Reject stale required inputs and expired plans at the planning-service boundary.
- Consumption integration must preserve gaps, per-device separation and coverage bounds.

## Owning tests

Paths are repository-root-relative: `tests/test_dynamic_optimizer.py`,
`tests/test_optimizer_greedy.py`, `tests/test_optimizer_service.py`,
`tests/test_optimizer_scheduler.py`, `tests/test_consumption_forecast.py`.
