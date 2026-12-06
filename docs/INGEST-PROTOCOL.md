# BLE Presence — Ingest Protocol v1

Wire protocol between **sensors** (nodes that scan BLE) and the **collector**
(the single host that owns the database).

Design goal: simple enough for an ESP32 to speak, exact enough that Python
sensors lose nothing.

## Roles

| Role | Scans | Stores | Owns DB |
|------|-------|--------|---------|
| Sensor | yes | buffers in memory/disk only | no |
| Collector | optionally | yes | yes |

Sensors are **stateless with respect to the database**. They detect, then push.
If the collector is unreachable they buffer locally and flush later.

## Endpoint

```
POST http://<collector>:8093/ingest
Content-Type: application/json
```

No authentication on the LAN (consistent with the other dashboards on this
network). Do not expose this port to the internet.

## Request body

```json
{
  "sensor_id": "orin1",
  "sensor_kind": "linux-bluez",
  "batch": [
    {
      "address": "AA:BB:CC:DD:EE:FF",
      "name": "iPhone",
      "rssi": -72,
      "seen_at": 1759601234.512,
      "tx_power": -59,
      "manufacturer_data": "4c0010050a18...",
      "service_uuids": "180f,180a"
    }
  ]
}
```

### Field reference

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `sensor_id` | string | **yes** | Stable node identity: `orin1`, `g9`, `esp32-kitchen`. Lowercase, no spaces. |
| `sensor_kind` | string | no | `linux-bluez` \| `esp32` \| `android`. Defaults to `unknown`. |
| `batch` | array | **yes** | One or more sighting objects. May be empty (heartbeat). |
| `address` | string | **yes** | Colon-separated uppercase MAC. |
| `name` | string | no | Advertised local name, `""` if absent. |
| `rssi` | int | **yes** | dBm, typically `-30`..`-100`. |
| `seen_at` | float | no | Unix epoch seconds. Collector stamps receive-time if omitted. |
| `tx_power` | int | no | Advertised TX power, enables distance estimation. |
| `manufacturer_data` | string | no | Hex string, truncated to 128 chars. |
| `service_uuids` | string | no | Comma-separated, truncated to 256 chars. |

### Batching rules

- Send at most **100 sightings** per request.
- Flush immediately when reaching 25 buffered **or** every **5 seconds**,
  whichever comes first. Sub-frame latency is not needed — BLE is bursty and
  the downstream analysis is on minute timescales.
- On failure, keep the buffer and retry with backoff: `2s, 4s, 8s, 30s, 60s`,
  then cap at 60s. Cap the buffer at **5000** entries (drop oldest) so a long
  outage cannot exhaust a sensor's memory — an ESP32 has ~300 KB of usable RAM.

## Response

```json
{ "ok": true, "accepted": 25, "sensor_id": "orin1", "server_time": 1759601240.11 }
```

`accepted` counts rows written. A `200` with `ok:true` means the collector has
committed the batch — the sensor may clear its buffer. Any other outcome means
the sensor must retain the batch.

## Heartbeat

A sensor with nothing to report still POSTs every 60s with an empty batch:

```json
{ "sensor_id": "orin1", "sensor_kind": "linux-bluez", "batch": [],
  "health": { "discovering": true, "rearm_count": 0, "uptime_seconds": 4210 } }
```

This is what lets the collector distinguish **"sensor is fine, nothing is
nearby"** from **"sensor is dead."** Without the heartbeat the two are
indistinguishable — which is exactly the bug that made G9 report healthy while
capturing nothing.

## Motion / presence edges (EP1 mmWave + PIR)

The same bridges also carry the EP1's motion sensors. This is a **second
endpoint** with a different shape, because a motion edge is a transition, not a
sighting:

```
POST http://<collector>:8093/motion
Content-Type: application/json

{ "sensor_id": "ep1-office", "sensor_kind": "esphome-motion",
  "batch": [ { "entity": "mmwave", "state": 1, "observed_at": 1796574321.55 } ] }
```

- `entity` ∈ `mmwave` | `pir` | `occupancy` (anything else is a 400 — a typo must
  not create a silent new series).
- `state` is 0/1; `true`/`false` is accepted and normalised.
- `observed_at` is the bridge's clock. Same clamp as sightings: absurd values are
  replaced with the collector's clock rather than stored.
- Response: `{ "ok": true, "accepted": N, "sensor_id": … }`. The bridge compares
  `accepted` to what it sent and re-queues the batch otherwise.

Storage: `motion_events` (append-only transitions, indexed on
`(sensor_id, observed_at)` and `observed_at`) plus `motion_state` (current value
per `(sensor_id, entity)` with `since` = the last real transition). A repeated
unchanged value — what a bridge re-reports after a restart — updates
`motion_state.updated_at` but **does not** move `since`, so "how long has this
room been occupied" survives a restart.

Volume: a busy room produces one edge per few seconds of activity, far below the
sighting rate; there is no pruning. Queries that need durations must walk
transitions (see `/api/motion` on the dashboard), because the store holds
transitions, not per-second samples.

## Clock handling

- Sensors POST their own `seen_at`. Clock skew between nodes is tolerated:
  the collector stores `seen_at` (sensor clock) **and** `received_at` (its own
  clock), so skew is always measurable after the fact.
- If `|seen_at - received_at| > 300s`, the collector logs a skew warning for
  that sensor. NTP is assumed across the LAN but not trusted blindly.

## Idempotency

Not yet enforced. Sightings are append-only observations; a duplicate costs one
row of storage and does not corrupt analysis. If replay ever becomes a problem,
the fix is a per-sensor monotonic sequence number, not request de-duplication.
