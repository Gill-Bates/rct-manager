<!-- Parent: ../AGENTS.md -->

# tools/diagnostics/ — Battery hardware probes

**Purpose:** Characterize real inverter readings without treating observations as capability release evidence.

## Key files

- `rct_battery_probe.py`: battery target, capacity and topology observation tool.
- `README.md`: normal and invasive modes, required flags and output descriptions.
- `../../tests/test_rct_battery_probe.py`: fake-inverter contract coverage.

## Contracts and checks

- Real-device runs require explicit authorization naming the target and allowed mode.
- Require exclusive connection ownership and the existing app-stopped confirmation; do not stop an operator's app yourself.
- Normal mode permits READ only: no WRITE, periodic registration or PeriodicManager startup.
- Invasive periodic registration changes device state and requires its separate acknowledgement flags.
- Do not claim local subscription withdrawal cleans device subscriptions before the connection ends.
- Keep outputs free of secrets and serial numbers; module indices are not serial identifiers.
- Changes to private factory or gateway helpers must account for this caller and its fake-inverter tests.
- Put disposable JSON/CSV evidence outside the repository and keep model/firmware scope in retained observations.
- Reading these instructions grants no hardware access or probe execution permission.
