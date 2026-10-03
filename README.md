# ble-presence

Bluetooth Low Energy presence logger for **G9** (`192.168.2.144`).

A D-Bus daemon that continuously scans for BLE advertisements, records sightings
and arrival/departure events into SQLite, and exposes an honest health signal so
a dead scanner can never masquerade as a quiet room.

```
ble-presence-daemon.py     the logger (D-Bus / BlueZ, Type=notify)
systemd/ble-presence.service   unit for the logger
dashboard/app.py           read-only FastAPI web UI over ble.db
systemd/ble-dash.service   unit for the dashboard
RUNBOOK.md                 operations runbook — read this first
```

## Quick start

```bash
# The one command that matters:
/usr/bin/python3 /root/ble-presence-daemon.py health
```

Exit codes: `0` healthy · `2` stalled or wedged · `1` no health file.

Do **not** rely on `systemctl is-active`. A listening service, a running process,
and a `Discovering=1` flag can all be true while the scanner captures nothing.

## Dashboard

Read-only web UI at **http://192.168.2.144:8092/**

- Live scanner health banner (HEALTHY / STALLED / WEDGED) from `health.json`
- Sightings timeline (6h / 24h / 7d / 30d / all)
- Per-device rollup: signal strength, best/avg RSSI, sighting counts
- Arrival / departure event log

Opens `ble.db` with `?mode=ro` — it can never write to or lock the live database.

## Why this exists

The original daemon could **die silently**. When any unhandled D-Bus exception
unwound the GLib main loop, the process stayed alive, systemd reported `active`,
and the hourly log cheerfully printed `0 currently visible`. A wedged scanner and
an empty house looked identical — for six days.

Three bugs were fixed:

1. **The main loop was called once and never re-entered.** One exception killed
   capture permanently while the process lived on. Now re-entrant, with a
   watchdog and discovery re-arm.
2. **`Restart=on-failure` never fired**, because the process never exited. The
   daemon now speaks `Type=notify` with `WatchdogSec=300` — a dead loop now
   *forces* a restart.
3. **The hourly report couldn't distinguish quiet from dead.** It now reports
   `STALLED` (no capture past threshold) vs `WEDGED` (adapter unresponsive)
   vs genuinely quiet.

## Data

Lives on G9 at `/root/.ble-presence/` and is **not** in this repo:

| File | Contents |
|---|---|
| `ble.db` | SQLite: `sightings`, `presence_log`, `events` |
| `health.json` | live daemon health, rewritten continuously |

**`ble.db` contains BLE MAC addresses** — persistent hardware identifiers that
can be correlated with physical presence. It is deliberately excluded here.

### A note on historical coverage

Coverage is **sparse**. The logger was broken for most of its existence: roughly
13 of 118 days recorded anything, and ~89% of all data came from two days in July
2026. Treat history before the fix as anecdote, not a census. The dashboard
renders empty buckets as blank rather than interpolating — a smooth line over
missing data would be a lie.

## Known issues

- **`events.arrived` is largely unpopulated.** Departures are recorded
  (~1,180/day) but matching arrivals usually are not, so arrival counts read as
  0. This is a daemon-side recording bug worth fixing.
- **`manufacturer_data` is stored as a raw Python `dbus.Dictionary` repr**, not
  JSON, so the dashboard omits it rather than rendering garbage. Fixing it
  requires a daemon change.

## Hardware note

The Intel AX201 (`hci0`) on this host can **wedge at the kernel level**:

```
Bluetooth: hci0: Opcode 0x0402 failed: -16    # LE Set Scan Parameters EBUSY
```

When wedged, `StartDiscovery()` fails permanently with `InProgress` and
`power off` returns `Busy`. Nothing in userspace recovers it — **a reboot is
required**. The daemon detects and reports this state rather than hiding it.
See `RUNBOOK.md`.
