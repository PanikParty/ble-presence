# BLE Presence — Distributed Architecture

## Why this is distributed

The original design ran one monolithic daemon on G9 that both scanned and
stored. That works until you want a *second* vantage point — and it made the
health question unanswerable, because there was no way to tell "nothing is
nearby" from "the scanner is dead."

### Measured capture, all sensors running (authoritative)

| Host | ads/min | share | avg RSSI | Adapter |
|------|---------|-------|----------|---------|
| **framework** | **9.32** | **66.1%** | −80 | MediaTek Wireless_Device |
| g9 | 7.96 | 31.2% | −77.5 | Intel AX201 |
| orin1 | 0.38 | 2.7% | −99.3 | IMC/Realtek USB |
| proxmox1 | not deployed | — | — | Intel AX211 |

Measured over a common window with every sensor live. **framework is the
strongest node and should be primary.**

### ⚠ Earlier short-window measurements were misleading

A 300-second test initially ranked orin1 first:

| Host | Ads/min (300s test) | Devices | Median gap |
|------|--------------------|---------|-----------|
| G9 | 5.8 | 20 | 7.04 s |
| Framework | 11.0 | 31 | 3.68 s |
| Orin1 | 10.2 | 39 | 2.47 s |

That ranking did not survive longer observation. Over days of continuous data
orin1 collapsed to **0.38 ads/min (2.7%)** while framework held at 9.32
(66%). Two lessons:

1. **Short BLE windows are not reliable for ranking nodes.** Advertising is
   bursty; a 5-minute sample can easily invert the true ordering. Rank on hours
   or days of accumulated data, not minutes.
2. **A node can look healthy while contributing almost nothing.** `Discovering:
   True` and a green health state say nothing about capture volume. Only the
   per-sensor sighting counts in the common window do.

### The capture bug that made this hard to see

Every sensor stalled after an initial burst. Cause: BlueZ's `PropertiesChanged`
carries only the **changed** properties — typically RSSI alone — and never
includes `Address`. The capture path began with a guard that returned early
when Address was missing, so every RSSI update was silently dropped. A device
was recorded **once** on first sight and never again.

Verified by logging raw signal payloads: 13 `InterfacesAdded` signals all
carried Address; 13 `PropertiesChanged` signals carried none (keys were
`['RSSI']` / `['RSSI','TxPower']`).

The fix recovers the address from the BlueZ object path
(`/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF`) and merges partial updates onto a
bounded per-device cache, so an RSSI-only update cannot blank out the name and
a non-RSSI update cannot store a bogus −127.

**Decision:** framework primary, g9 secondary, orin1 tertiary (keep it — it
costs nothing and occasionally sees a device the others miss). The collector
stays on g9, because g9's radio is adequate and the collector does no scanning;
its disk and network are the best available.

> **Retired 2026-10-18 — orin1 sensor disabled.** orin1 sat on top of the
> Framework Desktop (same room, ~40 cm apart), which made it directly comparable
> to a known-good receiver. Measured over a common 15-minute window it heard 4
> devices against framework's 39 (10%), shared a level deficit of ~9.5 dB, and
> contributed **zero** devices framework could not hear. It also missed 9 devices
> framework heard at −62…−75 dBm, which rules out antenna offset and points at
> the IMC/Realtek USB radio dropping whole advertisement classes. `ble-sensor`
> on orin1 is now `disabled`/`inactive`; 47,917 historical observations remain
> attributed to `orin1`. Its registry row was deleted so the dashboard does not
> report a retired node as stalled. Re-enable with
> `systemctl enable --now ble-sensor.service` if a replacement adapter is fitted.

## Topology

```
  ESP32 nodes (planned)   framework (PRIMARY)    g9 (SECONDARY)   orin1
        │                       │                     │              │
        │  POST /ingest         │  POST /ingest       │  POST /ingest│
        └───────────┬───────────┴──────────┬──────────┴──────────────┘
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

**The collector writes presence events.** `events` holds `appeared` /
`disappeared` rows, and `presence_state` is the per-device state machine that
makes them possible:

- an **arrival** is observable at ingest: a batch that carries a device whose
  previous `last_seen` is older than `BLE_AWAY_SECONDS` (default 300) — or that
  was never seen before — is an arrival;
- a **departure** is not observable at ingest (absence sends nothing), so a
  sweeper thread (`BLE_SWEEP_SECONDS`, default 30) flips `presence_state.present`
  to 0 and writes one `disappeared` row per absence;
- only devices with `sighting_count >= BLE_EVENT_MIN_SIGHTINGS` (default 20) are
  tracked. BLE rotates random MACs and unnamed one-off addresses arrive at ~12/min,
  which would bury the panel in anonymous churn. The threshold is what makes
  "Recent events" mean "a device with a history came or went". The state table is
  seeded at startup for devices visible right now, and **not** for devices already
  silent — nobody watched those leave, and seeding them would emit a flood.

`GET /stats` exposes `events_total`, `newest_event_iso` and `devices_present_now`,
so a collector that has stopped writing events is visible rather than silently
growing a stale "Recent events" panel. Tune with `BLE_AWAY_SECONDS`,
`BLE_SWEEP_SECONDS`, `BLE_EVENT_MIN_SIGHTINGS` in the collector's environment.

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
