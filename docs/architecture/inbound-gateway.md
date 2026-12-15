# Inbound Push Gateway

In `inbound` transport mode the inverter connects to RCT Manager instead of RCT Manager dialling the
inverter. This page records which protocol assumptions the mode rests on, how a session runs, what the
gateway may send, how live telemetry and native logger history reach a time-series database, and how to
verify the mode on real hardware.

!!! warning "No production-readiness claim"
    Nothing on this page has been confirmed on real hardware yet. Gate G1 (connectivity) and the gate of
    the push mode in use (G2, G3 or G4) are `open`. Treat the mode as experimental until an operator has
    set the matching gates to `go` with a capture as evidence (see [Hardware gates](#hardware-gates)).

!!! danger "Do not expose port 8899 to the internet"
    The inbound listener accepts unauthenticated TCP connections from the inverter. Bind it to a LAN
    address, reach it only over the LAN or a VPN, and add a firewall rule that allows only the inverter
    address to connect. **Allowed peers** is a second line of defence, not a replacement. NAT between
    inverter and gateway hides the real peer address; it is not supported for installations with more than
    one inverter.

## Protocol assumptions

Status values: `verified` (confirmed by a measurement on hardware), `documented` (vendor document, project
documentation or open-source implementation), `hypothesis` (plausible, no evidence). Only `verified` and
`documented` assumptions are built as fixed behaviour; a `hypothesis` is observed, made configurable or
settled by a capture.

| No. | Assumption | Status | Consequence |
| --- | --- | --- | --- |
| P1 | Frame layout, CRC, escaping and data types follow the RCT Serial Communication Protocol 1.14 | documented, verified on the local port | Parser unchanged |
| P2 | The former portal gateway was `rctgw.buildsys.cz`, TCP 8899 | documented (no primary source found) | Default port 8899, configurable |
| P3 | The inverter opens the portal connection outbound | documented | Basis of the mode; test H1 |
| P4 | The gateway channel uses the same frame format as the local port | hypothesis | Parser counts foreign bytes; capture H2 |
| P5 | The sequence `AT+\r` comes from the inverter's WLAN/serial module (modem command mode) | hypothesis, direction unknown | Never answered; shows up as `discarded_bytes` and in the capture |
| P6 | After connecting, the inverter sends measurement frames unprompted | hypothesis | `receive_only` may stay empty; capture H3 (gate G2) |
| P7 | Alternatively the portal takes the client role after connecting (back channel, inverter answers requests) | hypothesis | Reason for `registered_push` and history queries; H4, H7 (gate G3) |
| P8 | `READ_PERIODICALLY` and `pas.period` work on the local port, first answer arrives at once | verified (local) | `PeriodicManager` reused |
| P9 | The same holds on the gateway channel | hypothesis | `registered_push` stays explicit; H5 (gate G4) |
| P10 | `WRITE` is not answered by the device; confirmation is by readback | verified (local) | Also applies to `pas.period` inbound |
| P11 | Logger query: `WRITE` of an INT32 timestamp, answer echoes it and carries (time, float) pairs "before" it; stores nothing | documented (python-rctclient), verified for `logger_day_eload_log_ts` | History discovery via `query_history_series` |
| P12 | Day logger: Wh per local calendar day, timestamp is local wall-clock labelled UTC, day end 23:59:59, 8 to 16 repeated points | verified (one device) | Existing resolution reused, time-zone conversion |
| P13 | Minute, month and year loggers: unit, period semantics (start or end), time encoding, grid width | hypothesis | Stored per family as `unverified`; grid is measured |
| P14 | Backward paging ends with an empty or non-older answer | documented, hypothesis for long histories | Additional stop when no progress |
| P15 | The channel identifies the plant (serial number in a handshake) | hypothesis | Identity from the peer address; serial only as confirmation |
| P16 | Keepalive, idle timeout and reconnect rhythm of the inverter | hypothesis | TCP keepalive on, generous idle timeout (900 s); measure H6 |
| P17 | Objects `wifi.server_ip`, `wifi.server_port`, `wifi.connect_to_server`, `wifi.service_ip`, `wifi.service_port` and `wifi.sockb_*` exist | documented (object catalogue); which one holds the portal address is a hypothesis | Documented read-only, never written by the project |

## Open firmware questions

1. Does the inverter send frames after connecting at all, and if so which commands and object IDs at
   which rate?
2. Does it expect an answer to `AT+\r` or another greeting before it delivers data?
3. Does the gateway channel accept `READ`, `READ_PERIODICALLY` and logger queries?
4. After how much silence does it disconnect, and how fast does it reconnect?
5. Which grid width, unit and period semantics do the minute, month and year loggers have?
6. Which object holds the portal server address, and can it be set without the vendor app (P17)?

## Session flow

```mermaid
sequenceDiagram
    participant WR as Inverter
    participant L as Inbound listener
    participant R as Session registry
    participant E as Transport endpoint
    WR->>L: TCP connect (port 8899)
    L->>R: accept(peer)
    alt peer not allowed or session limit reached
        R-->>WR: close without a byte
    else peer matches a device host
        R->>E: attach(reader, writer, peer), epoch + 1
        loop while the session lives
            WR->>E: frames (unsolicited values)
            E->>E: parse, CRC check, classify, cache, sinks
        end
    end
    WR-->>E: close, idle timeout or replacement
```

- The device `host` is the **expected source IP** of the inverter (an IP literal); the device port is
  ignored. Two devices must not share a host in inbound mode.
- A connection from an address that is not in **Allowed peers**, or that matches no device, is
  closed without sending anything. The session limit is 4 (fewer if fewer devices exist).
- A second connection from the same peer replaces the first (newest wins). The epoch increases and
  frames of the replaced session are never processed.
- A session without any frame for 900 s is closed (`idle_timeout`).
- Foreign bytes are discarded and counted (`discarded_bytes`); a frame with a bad CRC is dropped.
- Without a session every device read answers `device_unreachable` (`no_inbound_session`). REST reads
  answer from the cache only; a missing or expired value is refused with `inbound_send_refused`.
- Write support, dispatch and the energy manager are forced off in inbound mode; a configured
  `ENABLE_WRITE_SUPPORT=true` is ignored with a warning.

## Send profiles

A frame-class policy sits in front of the send gate and refuses everything the effective profile does
not allow. The profile is derived from the settings and reported by `GET /admin/api/inbound`
(`send_profile`, `allowed_frame_classes`, `sends_to_inverter`).

| Profile | Settings | Sends to the inverter | Allowed frame classes |
| --- | --- | --- | --- |
| `receive_only` | default | **No**, not a single byte | none |
| `registered_push` | **Push mode** `registered_push` | yes | `READ_PERIODICALLY` registration once per session epoch (up to 64 objects), `pas.period` read; `pas.period` write only with **Write PAS period** enabled |
| `history_queries_enabled` | `HISTORY_SYNC_ENABLED=true` | yes | one serial-number `READ` per session and logger queries (`WRITE` of a timestamp on the wire) |
| `diagnostic_probe` | operator-triggered | yes, once per trigger | exactly one serial `READ` or one logger query |

Receiving and history synchronisation exclude each other: with history synchronisation on, the gateway
sends requests, and the GUI, the status and this documentation never call that state passive.

## Live telemetry and event export

With `EVENT_EXPORT_ENABLED=true` every unsolicited value becomes one event (device, metric, value,
measured-at) that goes to the time-series database with its own timestamp.

```mermaid
flowchart LR
    F[Frame] --> C[Cache]
    F --> S[Sample sink]
    S --> Q[Event queue<br/>50 000, drop oldest]
    Q -->|1 s or 500 events| P[(Spool SQLite<br/>optional)]
    Q --> X[Exporter<br/>batch 500 lines or 5 s]
    P --> X
    X --> T[(TSDB live table)]
```

- Receiving never blocks: a full queue drops the oldest event and counts it (`overflow`).
- With the snapshot exporter active, the device value families are left out of the snapshot while event
  export is on, so one series never has two writers. Service and transport metrics stay in the snapshot.
- A rejected batch (4xx other than authentication) is dropped and counted `rejected`; an
  authentication error or a retryable error keeps the batch and backs off.
- The live table is never backfilled. Raw retention and downsampling stay with the database.

### Export guarantees

`EVENT_SPOOL_ENABLED=true` stores events in `data/rct-events.db` (SQLite, synchronous `FULL`) at least
every second or every 500 events, in one committed transaction. A spooled event is deleted only after
the database confirmed the write of its batch. After a restart every unconfirmed spooled event is sent
again. The spool holds at most 2 000 000 events; beyond that the oldest is dropped (`spool_overflow`).
On an orderly shutdown the queue is flushed into the spool within the shutdown grace period.
While a TSDB setting exists (`DB_TYPE` and its connection parameters on the GUI **TSDB** page), the
event export and the durable spool are on in inbound mode (the `EVENT_*` flags apply to outbound mode).
A reachable TSDB is not required: while it is down, events stay in the spool and are sent in order
after recovery. The spool writer starts with the listener. Without a TSDB setting the gateway runs on
the live cache only: sessions are accepted and REST reads are served, but no event is queued, spooled
or exported. Adding or removing the TSDB setting while the gateway runs restarts the service in the
background.
A warning is logged once when the spool is 80 % full and once per overflow episode; the report shows
`spool_limit`, `spool_fill_percent`, `export_failing`, `export_failures` and `spool_failing`.
The live table has no DEDUP keys in QuestDB, so a crash between a confirmed write and the spool
delete can duplicate rows. Metrics outside the exposed selection are not exported.

The at-least-once guarantee applies **only to durably spooled events**. Events that are still in the
in-memory queue can be lost on a crash, and without the spool they are lost on every stop (counted
`shutdown`). A write whose confirmation was lost is repeated, so the QuestDB live table can contain
duplicates of such events. The metrics `rct_event_spool_events{state="spooled"}` and
`{state="pending_in_memory"}` show the two parts separately.

## History synchronisation

`HISTORY_SYNC_ENABLED=true` copies the inverter's native logger series into a separate history dataset
(`<measurement>_history`, bucket `INFLUXDB_HISTORY_BUCKET` for InfluxDB). It needs gate G3 `go` in
inbound mode.

1. **Discovery** pages each logger series backwards from now until it is empty or no older, saves the
   cursor per page and measures the record grid.
2. **Coverage** is kept per series in a local SQLite ledger (`HISTORY_LEDGER_DB_PATH`, default
   `data/rct-history.db`) as intervals: `PRESENT_NATIVE`, `PRESENT_ROLLUP`, `MISSING`, `PENDING`,
   `EXPIRED`, `UNRECOVERABLE` or `UNKNOWN`. The ledger is a working state; the database stays the truth
   about which records exist.
3. **Planning** queries the database for what is present and marks the rest; only `MISSING` is
   fetched. Existing records are not written again.
4. **Writing** is idempotent: a point is identified by timestamp, plant serial number, object ID and an
   occurrence index (for repeated raw timestamps, for example at the end of daylight saving time).
   Records that cannot be told apart go to a conflict table instead of being merged.
5. **Verification** reads the records back; an interval becomes `PRESENT_NATIVE` only after that.
6. **Audit** runs after every sync: a changed target (fingerprint) or a restored one (marker) demotes
   `PRESENT_NATIVE` to `UNKNOWN`; a rotating window finds lost records. The consistency check compares
   day sums against month totals and month sums against year totals, read-only.

Identity is the plant serial number, not the device name. A serial that differs from the stored one
stops synchronisation for that device and shows up in `GET /admin/api/inbound` (`identity_mismatch`).
Per-series state, open `MISSING` ranges, collisions and findings are in the same report and in the
**History** table of the admin dashboard.

### Retention semantics

- `HISTORY_RETENTION_DAYS=0` (default) keeps the history dataset without a TTL.
- The ledger reads the actual retention of the target. A shorter retention turns the affected cells into
  `EXPIRED` and nothing is written into partitions that would be dropped at once.
- A **longer** retention is never applied silently: the ledger keeps it `pending_approval` and shows the
  recoverable scope. `POST /admin/api/history/approve-extension` (session only) releases it; only then do
  `EXPIRED` cells become `MISSING` and are refetched.
- Materialized views are never written, refreshed with `FULL` or dropped by the gateway.
- QuestDB deduplication (`DEDUP UPSERT KEYS`) needs WAL tables and a QuestDB version that supports it.
  The project has not pinned a minimum version; the gateway reports a clear error when the DDL fails
  (the supported target for the push export is QuestDB OSS 10.x). InfluxDB has retention only per
  bucket, so an independent history retention needs its own bucket.

## Settings

The gateway settings live in the **Inbound Push Gateway** card on the GUI **TSDB** page and are not environment variables. **Apply and restart** saves them and restarts the service gracefully; the inverter session reconnects. They are session-only (no API token can read or change them). The event and history rows are environment variables.

| Setting | Default | Meaning |
| --- | --- | --- |
| Enable inbound gateway | off | On makes the gateway listen for the inverter |
| Listen address | `0.0.0.0` | Listener address; bind a LAN address |
| Listen port | `8899` | Listener port |
| Allowed peers | empty | Networks (CIDR) allowed to connect; required in inbound mode, and every device host must be inside it |
| Push mode | `receive_only` | `receive_only` or `registered_push` (needs gate G4 not `no_go`) |
| Write PAS period | `false` | Allow the `pas.period` write in `registered_push` |
| Capture frames | `false` | Bounded in-memory capture and the diagnostic probe |
| `EVENT_EXPORT_ENABLED` | `false` | Event stream into the live table |
| `EVENT_SPOOL_ENABLED` | `false` | Durable spool for events |
| `HISTORY_SYNC_ENABLED` | `false` | Native logger history (inbound: needs gate G3 not `no_go`) |
| `HISTORY_RETENTION_DAYS` | `0` | TTL of the history dataset, `0` = unlimited |
| `INFLUXDB_HISTORY_BUCKET` | unset | History bucket (InfluxDB) |
| `INFLUXDB_HISTORY_SHARED_BUCKET` | `false` | Explicit consent to use the live bucket for history |
| `HISTORY_LEDGER_DB_PATH` | `data/rct-history.db` | Coverage ledger and gate store |

A saved gateway change restarts the service by itself. Startup is refused with a
clear message when a setting combination is invalid or a dependent gate is `no_go`.

## Hardware gates

The admin API stores one report per gate (`open`, `go`, `no_go`, time, firmware, capture reference). The
system never sets a gate to `go` itself; an operator does that with a capture as evidence
(`PUT /admin/api/inbound/gates/{gate}`, session only). A diagnostic probe
(`POST /admin/api/inbound/probe`, needs **Capture frames**, confirmation required) sends exactly
one request in the current session and stores request, answer or timeout and a capture excerpt under G3.

| Gate | Tests | Question | Go criterion | On no-go |
| --- | --- | --- | --- | --- |
| G1 Connectivity | H1, H2 | Does the connection arrive, is the channel RCT-framed? | Session accepted, at least one CRC-valid frame or documented silence, foreign bytes explained | Only connection status is offered |
| G2 Push | H3 | Does the inverter send telemetry unprompted? | Answer frames with known object IDs without a request | `receive_only` yields no values |
| G3 Back channel | H4, H7 | Does the channel answer `READ` and logger queries? | One answer per probe with matching object ID and, for logger queries, matching echo | `HISTORY_SYNC_ENABLED` is refused in inbound mode |
| G4 Registration | H5 | Does `READ_PERIODICALLY` work on the channel? | Immediate answer and periodic follow-up values | `registered_push` is refused in inbound mode |

Features whose gates are not `go` are reported as `unverified`: inbound telemetry (G1, G2),
`registered_push` (G1, G4), history sync and the logger probe (G1, G3).

## Hardware test plan

Record every trace with `tcpdump -i any -s 0 -w inbound.pcap tcp port 8899` and export the capture
(`GET /admin/api/inbound/capture`). H1 to H4 and H7 run first; H5 decides G4 before `registered_push`
is used; H6 and H8 accompany event export and history.

| No. | Gate | Check | Expected trace on a positive result |
| --- | --- | --- | --- |
| H1 | G1 | Set the server address in the inverter to RCT Manager (vendor app, manually); the connection arrives | SYN from the inverter, accept, session in the status |
| H2 | G1 | First bytes after connect, `receive_only` | optional `41 54 2B 0D`, then `2B ...` frames or silence |
| H3 | G2 | Unsolicited telemetry | Answer frames (`0x05`/`0x06`) with known object IDs at a fixed rate |
| H4 | G3 | Back channel: diagnostic probe `READ` of the serial number | `0x01` frame out, `0x05` answer with `0x7924ABD9` back |
| H5 | G4 | `registered_push` without the `pas.period` write, then with it | `0x08` frames out, immediate answers, later periodic values |
| H6 | none | Idle and reconnect behaviour | FIN/RST after n seconds of silence, new SYN after m seconds |
| H7 | G3 | Diagnostic probe: logger query over the session | `0x02`/`0x03` with an INT32 out, long answer with the same echo back |
| H8 | none | Grid, period semantics and time encoding per logger family, behaviour at the end of daylight saving time | Timestamp spacing, day/month/year comparison, duplicate raw timestamps in October |

## Metrics and endpoints

- Inbound (inbound mode only): `rct_inbound_listener_up`, `rct_inbound_sessions`,
  `rct_inbound_sessions_total{result}`, `rct_inbound_last_frame_timestamp_seconds{device}`,
  `rct_inbound_session_epoch{device}`, `rct_inbound_unknown_objects_total{device}`,
  `rct_inbound_send_refused_total{device}`, `rct_inbound_sends_to_inverter`.
- Events (with event export): `rct_event_queue_length`, `rct_event_dropped_total{reason}`,
  `rct_event_export_pushes_total{result}`, `rct_event_exported_total`, `rct_event_spool_events{state}`.
- History (with history sync): `rct_history_series{device,family,state}`,
  `rct_history_missing_records{device,family}`, `rct_history_writes_total{device,result}`,
  `rct_history_consistency_findings{device}`, `rct_history_audit_findings_total{device,reason}`,
  `rct_history_collisions{device}`. Peer addresses and object IDs are never labels.
- Admin API: `GET /admin/api/inbound`, `GET` and `PUT /admin/api/inbound/gates`,
  `POST /admin/api/inbound/probe`, `GET /admin/api/inbound/capture`,
  `POST /admin/api/history/approve-extension`.

The capture is memory only and bounded (4 KiB raw bytes, 64 frames per direction and 256-byte runs per
session, 256 KiB in total); the peer address appears shortened (`a.b.c.x`).

## Known limitations

- The whole mode is unverified on hardware; see the assumptions above.
- One transport mode for all devices; no mixing of outbound and inbound.
- One device per source IP; NAT in front of several inverters is unsupported.
- With `receive_only` and a silent channel the mode delivers connection status only.
- Value kinds of the minute, month and year loggers are unknown (P13); only
  `logger_day_eload_log_ts` is treated as a period energy total, so the consistency check forms no pair
  until hardware evidence extends that table.
- State enum metrics are exported as plain numbers by the event pipeline.
- The capture is lost on restart; the probe stores its own excerpt.
- The server address of the inverter is never written by the project (P17).
