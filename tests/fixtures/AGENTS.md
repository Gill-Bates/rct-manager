<!-- Parent: ../AGENTS.md -->

# tests/fixtures/ — Durable test inputs

**Purpose:** Versioned protocol, catalogue, write-policy and planning inputs.

## Files and consumers

- `device_long_frames.hex` supplies frame data to `tests/test_stream.py`.
- `objects.json` supplies the test object catalogue through existing API/test helpers.
- `objects_write_allowed.json` supplies the corresponding test write policy.
- `dynamic_plan_tomorrow_pending.json` supplies pending-plan data to `tests/test_energy_api.py`.
- `tests/api_helpers.py` owns shared catalogue/write-policy setup.

## Working rules

- Preserve the exact input format and meaning expected by each consumer.
- Change expected data only for an independently established contract change, not to accept a failure.
- Keep fixture write permissions distinct from production hardware authorization.
- Use synthetic/non-sensitive data; never copy operator credentials, live settings or private records here.
- Do not store disposable databases, generated screenshots, logs or build output alongside durable fixtures.
- Verify affected consumers and catalogue/frame semantics when editing a fixture.
- A fixture's presence or JSON syntax alone is not integration or hardware evidence.
