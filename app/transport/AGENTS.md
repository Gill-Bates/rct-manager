<!-- Parent: ../AGENTS.md -->

# RCT transport

**Purpose:** Own TCP connections and classify framed responses for serialized device work.

## Entry files

- `endpoint.py`: sole TCP connection owner per endpoint.
- `receiver.py`: sole connection reader and stream-parser user.
- `send_gate.py`: outgoing-frame pause and write commit point.
- `demux.py`: response/periodic/unexpected-frame classification.
- `types.py`: transport request and response contracts.

## Boundaries

- Use the public protocol frame and stream APIs rather than copying their implementation.
- Keep socket opening in the endpoint and writes/drains behind the send gate.
- Preserve one transaction per connection, minimum send pauses and arrival-time classification.
- Do not drain buffers wholesale or match responses using value magnitude.
- Retain bounded reconnect, endpoint lock and shutdown abort semantics.

## Owning tests

Paths are repository-root-relative: `tests/test_structure_smoke.py`,
`tests/test_stream.py`, `tests/test_stream_properties.py`,
`tests/test_send_gate_properties.py`, `tests/test_endpoint_lock.py`.
