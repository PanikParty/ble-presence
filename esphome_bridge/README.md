# ESPHome BLE Bridge — Reusable Packaging

Reusable per-unit wrapper around `bridge.py` for an EP1 running compatible BLE-enabled ESPHome firmware.

> **Branch note:** This code lives on `feat/ep1-ble-bridge`.
> Clone with:
> ```
> git clone --branch feat/ep1-ble-bridge https://github.com/PanikParty/ble-presence.git
> cd ble-presence
> ```
> The repository is **private** — you must have been granted access before cloning.

---

## Prerequisites

| Item | Detail |
|------|--------|
| Python | 3.14 (tested; other versions not verified) |
| OS | Linux with systemd |
| Hardware guide | See [EP1 hardware and firmware notes](../docs/EP1-BLE.md) before touching any device. Do not assume the tested flash layout applies to another unit. |
| ESPHome Native API | Plaintext / no API password only. The bridge does not support Noise key authentication. Do not disable existing auth on a running unit just to use this bridge. |
| Network | HTTP collector must be LAN-only. |
| BLE consumers | **Exactly one BLE consumer per physical EP1 device**, including dry-run mode. A dry-run still opens a native BLE subscription even though it posts no HTTP. Avoid routine dry-runs against a device that is already being consumed by another process. |

---

## ⚠ Critical warnings

- The **existing** `ble-esphome-ep1.service` must **not** be restarted or replaced by these instructions.
- **DO NOT** run the new template instance alongside the existing unit for the same physical EP1 device. There must be exactly one process subscribed to each device at any time.
- No vendor binaries, NVS backups, raw captures, or credentials are bundled here.

---

## Installation (from repo root)

### 1 — Create the virtualenv with system Python 3.14

These installation commands are for a **new bridge host** or additional configuration using the same deployed bridge code. On G9 the runtime already exists: skip reinstalling/replacing it when adding another unit. The running EP1 is not migrated to the new template by this guide.

```bash
sudo mkdir -p /opt/ble-presence/esphome_bridge
sudo python3.14 -m venv /opt/ble-presence/esphome_bridge/.venv
sudo /opt/ble-presence/esphome_bridge/.venv/bin/pip install \
    -r esphome_bridge/requirements.lock
```

### 2 — Copy bridge files

```bash
sudo install -m 644 esphome_bridge/bridge.py \
    /opt/ble-presence/esphome_bridge/bridge.py
sudo install -m 644 esphome_bridge/requirements.txt \
    /opt/ble-presence/esphome_bridge/requirements.txt
sudo install -m 644 esphome_bridge/requirements.lock \
    /opt/ble-presence/esphome_bridge/requirements.lock
```

### 3 — Create the per-unit environment file

Replace `kitchen-abcdef` with the unique ID for this unit.

```bash
sudo mkdir -p /etc/ble-presence
sudo install -m 600 systemd/ble-esphome.env.example \
    /etc/ble-presence/kitchen-abcdef.env
```

**Edit `/etc/ble-presence/kitchen-abcdef.env`** and set the correct
`ESPHOME_HOST` and `BLE_SENSOR_ID` for this unit before enabling the service.

### 4 — Install and enable the template unit

```bash
sudo cp systemd/ble-esphome@.service \
    /etc/systemd/system/ble-esphome@.service
sudo systemd-analyze verify /etc/systemd/system/ble-esphome@.service
sudo systemctl daemon-reload
sudo systemctl enable --now ble-esphome@kitchen-abcdef.service
```

---

## Per-unit examples

### Kitchen EP1 (`kitchen-abcdef`)

```bash
# Status
sudo systemctl status ble-esphome@kitchen-abcdef.service

# Live logs
sudo journalctl -fu ble-esphome@kitchen-abcdef.service

# Stop this instance only
sudo systemctl stop ble-esphome@kitchen-abcdef.service

# Disable this instance only
sudo systemctl disable ble-esphome@kitchen-abcdef.service
```

### Adding a second unit (`lounge-123abc`)

```bash
sudo install -m 600 systemd/ble-esphome.env.example \
    /etc/ble-presence/lounge-123abc.env
# Edit /etc/ble-presence/lounge-123abc.env
sudo systemctl enable --now ble-esphome@lounge-123abc.service
```

---

## CLI reference

The bridge is invoked directly by the unit. For a bounded hardware dry-run, **only when no other BLE consumer is using that physical EP1**:

```
/opt/ble-presence/esphome_bridge/.venv/bin/python \
    /opt/ble-presence/esphome_bridge/bridge.py \
    --host everything-presence-one-abcdef.local \
    --sensor-id ep1-kitchen-abcdef \
    --collector http://127.0.0.1:8093/ingest \
    --min-interval 10 --duration 20
    # omit --live to stay in dry-run (still opens BLE subscription)
```

| Flag | Default | Notes |
|------|---------|-------|
| `--host` | `192.168.2.121` | mDNS name or IP |
| `--sensor-id` | `ep1-20f218` | Must be unique per device |
| `--collector` | `http://127.0.0.1:8093/ingest` | LAN only |
| `--min-interval` | `10` | Seconds between same-MAC emissions |
| `--duration` | `0` (unlimited) | Seconds, 0 = run forever |
| `--live` | off | Omit to dry-run (no HTTP POST, but BLE IS subscribed) |

---

## Running the test suite (offline-safe)

From the **repo root**:

```bash
/opt/ble-presence/esphome_bridge/.venv/bin/python -m unittest discover -s esphome_bridge -p 'test_*.py'
```

No network, hardware, or systemd access is required. Bridge tests use local fixtures/mocks; packaging tests read local repository files. No live BLE subscriptions or collector writes are made.

---

## Teardown (this template instance only)

```bash
# Stop and disable ONE instance
sudo systemctl stop    ble-esphome@kitchen-abcdef.service
sudo systemctl disable ble-esphome@kitchen-abcdef.service

# Remove env file for that instance
sudo rm /etc/ble-presence/kitchen-abcdef.env

# Remove template unit only when ALL instances are gone
sudo rm /etc/systemd/system/ble-esphome@.service
sudo systemctl daemon-reload
```

The existing `ble-esphome-ep1.service` is **not** touched by any of the above.
