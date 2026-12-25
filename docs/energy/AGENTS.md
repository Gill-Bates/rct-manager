<!-- Parent: ../AGENTS.md -->

# docs/energy/ — Energy management guides

**Purpose:** Explain charging plans, consumption history and battery-control operation.

## Key files

- `charging-plan.md`: plan inputs, capacity, preview and diagnostics.
- `consumption.md`: history capture, backfill and daily reconciliation.
- `battery-control.md`: modes, safety gates, restore behavior and capability evidence.
- `../energy-manager.md`: shared overview and links into this section.

## Contracts and checks

- Check plan claims against `../../app/optimizer/` and `../../app/energy/plan_handoff.py`.
- Check control and restoration claims against `../../app/dispatch/` and `../../app/energy/manager.py`.
- Keep preview, planning and active inverter writes distinct; capability evidence must not imply hardware approval.
- Preserve freshness, manual override, maintenance and restore boundaries in examples.
- Compare consumption behavior with `../../app/admin/consumption_backfill.py` and `../../app/gateway/rct_history.py`.
- Existing owners include `../../tests/test_plan_api.py`, `../../tests/test_dispatch_core.py`,
  `../../tests/test_energy_manager.py` and `../../tests/test_consumption_history.py`.
- Apply parent documentation checks; real-device instructions require explicit target authorization.
