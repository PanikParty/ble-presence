# BLE Presence — Distributed Sensor Network

Continuous BLE presence logging across multiple hosts, with a single central
collector and a live dashboard. Built to grow to cheap ESP32 nodes.

## Status

| Node | Host | Role | Adapter | Measured capture |
|------|------|------|---------|------------------|
| framework | 192.168.2.195 | **primary** | MediaTek | 9.32 ads/min (66%) |
| g9 | 192.168.2.144 | secondary | Intel AX201 | 7.96 ads/min (31%) |
| orin1 | 192.168.2.180 | tertiary | IMC/Realtek USB | 0.38 ads/min (2.7%) |
| proxmox1 | 192.168.2.207 | not deployed | Intel AX211 | — |
| ep1-20f218 | everything-presence-one-20f218.local | dedicated BLE node | ESP32 / ESPHome | raw feed, sampled reports — see EP1 guide |

Capture figures are measured with all sensors live in a common window. Note
that short test windows rank these nodes differently and **wrongly** — see
`docs/ARCHITECTURE.md`.

Collector and dashboard both run on **g9** (`:8093` ingest, `:8092` UI).

An Everything Presence One is now integrated through a G9 ESPHome bridge.
See [the tested EP1 firmware, deployment and recovery guide](docs/EP1-BLE.md).
For reusable installation and one service instance per sensor, start with the
[ESPHome bridge setup guide](esphome_bridge/README.md). It includes a generic
systemd template, per-device configuration example, pinned dependencies and
offline tests. The existing G9 integration is not replaced by the template.
Raw ESPHome packet counts are not directly comparable to BlueZ update counts.

## Architecture in one paragraph

Sensors scan BLE and POST sightings to a collector. The collector owns the
database — the single source of truth — and maintains the per-device rollup the
radar reads. Sensors hold no durable state beyond a bounded local buffer, so
adding a node requires no migration and no change to the collector. See
`docs/ARCHITECTURE.md` for why g9 is secondary despite hosting the collector.

## Layout

```
collector/collector.py          central ingest + storage (owns ble.db)
sensor/ble-presence-sensor.py   portable scanner (Linux/BlueZ)
esphome_bridge/bridge.py        ESPHome raw BLE feed -> collector
dashboard/app.py, radar.py      read-only web UI (:8092)
systemd/                        unit files for collector, sensor, dashboard
docs/INGEST-PROTOCOL.md         wire format (ESP32-compatible)
docs/ARCHITECTURE.md            design decisions + measured comparison
docs/ESP32-SENSOR.md            ESP32 implementation guide (untested sketch)
docs/EP1-BLE.md                 verified Everything Presence One path
verify_distributed.py           end-to-end pipeline verification
legacy/ble-presence-daemon.py   original monolithic daemon (superseded)
```

## Quick start

**Collector** (on the host that owns the DB):
```bash
sudo install -m 644 systemd/ble-collector.service /etc/systemd/system/
sudo systemctl enable --now ble-collector.service
curl -s localhost:8093/health
```

**Sensor** (on each scanning host) — set a unique id per host:
```bash
sudo install -m 755 sensor/ble-presence-sensor.py /opt/ble-presence/sensor/
sudo install -m 644 systemd/ble-sensor.service /etc/systemd/system/
sudo sed -i "s/^Environment=BLE_SENSOR_ID=.*/Environment=BLE_SENSOR_ID=$(hostname)/" \
    /etc/systemd/system/ble-sensor.service
sudo systemctl enable --now ble-sensor.service
```
The unit ships with `BLE_SENSOR_ID=g9`; **you must change it per host** or data
is misattributed.

**Dashboard** (on the collector host):
```bash
sudo install -m 644 systemd/ble-dash.service /etc/systemd/system/
sudo systemctl enable --now ble-dash.service
```

## Verify

```bash
python3 verify_distributed.py    # exits 0 when the whole chain is healthy
curl -s localhost:8093/sensors   # registry: which nodes are alive
curl -s localhost:8092/api/health
```

## API

**Collector** — `POST /ingest`, `GET /health`, `GET /sensors`, `GET /stats`.
Wire format: `docs/INGEST-PROTOCOL.md`.

**Dashboard** — `GET /` (UI), `/radar`, `/api/health`, `/api/sensors`,
`/api/summary`, `/api/devices`, `/api/events`, `/api/timeline`,
`/api/radar?window=N`.

## Adding a sensor

Any device that can POST the documented JSON is a valid sensor. See
`docs/ESP32-SENSOR.md` for the ESP32 path. Steps:

1. Give it a unique `sensor_id`.
2. Point it at `http://192.168.2.144:8093/ingest`.
3. It appears in `/sensors` and the dashboard's Sensors panel on first contact.

## Operational notes

- `presence_log` is maintained by the **collector**, not sensors — it is what
  the radar reads.
- Heartbeats every 60 s let the system tell "nothing nearby" apart from
  "sensor dead."
- The dashboard must **not** use systemd `ReadOnlyPaths` on the data dir:
  SQLite WAL needs to create `-wal`/`-shm` siblings even for `mode=ro`
  connections. See `docs/ARCHITECTURE.md`.
- Ingest is unauthenticated across the LAN by convention. Never expose :8093
  to the internet.
