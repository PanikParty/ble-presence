# BLE Presence — Distributed Architecture

## Why this is distributed

The original design ran one monolithic daemon on G9 that both scanned and
stored. That works until you want a *second* vantage point — and it made the
health question unanswerable, because there was no way to tell "nothing is
nearby" from "the scanner is dead."

The measurement that forced the change:

| Host | Ads/min | Unique devices | Median gap | Median RSSI | Adapter |
|------|---------|---------------|------------|-------------|---------|
| **G9** (.144) | **5.8** | 20 | 7.04 s | −85 (best) | Intel AX201 |
| **Framework** (.195) | **11.0** | 31 | 3.68 s | −96 | Intel AX211 |
| **Orin1** (.180) | **10.2** | 39 | 2.47 s | −101 | Realtek USB |

Identical 300-second LE scans, run from the same location.

Two things stood out:

1. **G9 captures roughly half as much as its neighbours.** Same room, same
   time window. The difference survived a longer 300 s run, so it is not
   sampling noise.
2. **G9 had the *best* median RSSI but the *fewest* devices.** That inverts the
   obvious "weak signal" explanation. G9 hears nearby devices well but fails to
   detect devices further out — a sensitivity / scan-duty-cycle limit, not
   interference. An earlier hypothesis that G9 suffered from a weak RF
   environment was **wrong** and was refuted by the observation that the
   Framework sits centimetres away (thanks, Alex).

**Decision:** Orin1 is the primary sensor; G9 is secondary. The collector stays
on G9, because G9's *radio* is weak but its *disk and network* are the best of
the three — and the collector does no scanning.

## Topology

```
  ESP32 nodes (planned)        orin1 (PRIMARY)          g9 (SECONDARY)
        │                            │                        │
        │  POST /ingest              │  POST /ingest          │  POST /ingest
        └──────────────┬─────────────┴───────────┬────────────┘
                       ▼                         ▼
              ┌───────────────────────────────────────────┐
              │  ble-collector      g9:8093               │
              │  • stateless ingest API                   │
              │  • owns ble.db (single source of truth)   │
              │  • maintains presence_log for the radar   │
              │  • sensor registry + liveness             │
              └───────────────────────────────────────────┘
                       ▲
                       │ read-only (mode=ro)
              ┌───────────────────────────────────────────┐
              │  ble-dash           g9:8092               │
              │  • dashboard (sensors panel + history)    │
              │  • /radar                                 │
              └───────────────────────────────────────────┘
```

## Components

| Component | Location | Unit | Port |
|-----------|----------|------|------|
| Collector | `g9:/opt/ble-presence/collector/collector.py` | `ble-collector.service` | 8093 |
| Sensor | `g9:/opt/ble-presence/sensor/ble-presence-sensor.py` | `ble-sensor.service` | — |
| Sensor | `orin1:/opt/ble-presence/sensor/ble-presence-sensor.py` | `ble-sensor.service` | — |
| Dashboard | `g9:/opt/ble-dash/app.py` | `ble-dash.service` | 8092 |

## Design decisions

**Sensors own no database.** Durable state lives in exactly one place. Adding a
node never requires merging data, and a node can be replaced without
migration. Sensors buffer locally (bounded, drop-oldest) and flush.

**The collector maintains `presence_log`.** The radar reads this table. In a
distributed deployment no single sensor can maintain it correctly — they see
the same device independently, with different clocks. The collector upserts on
every batch: `first_seen` retained, `last_seen`/`max_rssi` advanced,
`sighting_count` accumulated across all sensors.

**Heartbeats distinguish "quiet" from "dead".** A sensor with nothing to report
still POSTs every 60 s. Without this the two states are indistinguishable —
which is precisely the bug that let the old daemon report healthy while
capturing nothing for days.

**Ingest is unauthenticated on the LAN.** Consistent with the other dashboards
on this network. It must never be exposed to the internet.

**Clock skew is tolerated, not trusted.** Sensors send `seen_at`; the collector
records both that and its own `received_at`, so skew stays measurable. Absurd
timestamps (>1 year off) are clamped rather than stored.

## Migration notes (from the monolithic daemon)

- The legacy `ble.db` was migrated **in place** — 10,015 historical sightings
  preserved and attributed to `sensor_id='g9-local'`. Nothing was dropped.
- A backup was taken first: `ble.db.pre-distributed.<timestamp>`.
- The old `ble-presence.service` is stopped and disabled.
- **Schema ordering matters:** `CREATE TABLE` → `ALTER TABLE` (add missing
  columns) → `CREATE INDEX`. Creating an index on `sensor_id` before the
  `ALTER TABLE` adds it fails with `no such column`.

## Known pitfalls

**`ReadOnlyPaths` breaks SQLite WAL.** `ble.db` runs in WAL mode, and SQLite
needs to create and lock the sibling `-wal` / `-shm` files *even for a
`mode=ro` connection*. A systemd `ReadOnlyPaths=` bind mount on the data
directory makes those fail with `sqlite3.OperationalError: unable to open
database file` — an error that looks like a missing file but is a permissions
problem. The dashboard therefore does **not** use `ReadOnlyPaths`; it relies on
SQLite's own `mode=ro` URI (enforced by SQLite, not the mount) plus
`ProtectSystem` / `ProtectHome`.

**Data-dir permissions after a re-`mkdir`.** If the data directory is
recreated with restrictive permissions, read-only readers cannot create the WAL
siblings and *every* query 500s. Ensure `/root/.ble-presence` is `775`.

**A sensor unit's `BLE_SENSOR_ID` is per-host.** The unit file ships with
`g9`; deploying it unchanged to another host misattributes that host's data.
Verify the log line shows the right id — it prints `[<sensor_id>]` on boot.

## Growth path

Adding a node requires only that it can POST the documented JSON:

1. Flash the ESP32 (see `ESP32-SENSOR.md`) or copy the sensor script.
2. Set a unique `SENSOR_ID`.
3. Point it at `http://192.168.2.144:8093/ingest`.

No collector change, no dashboard change, no schema change. The node appears in
the registry on first contact and in the dashboard's Sensors panel.
