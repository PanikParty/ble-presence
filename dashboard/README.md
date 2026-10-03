# BLE Presence Dashboard

Read-only web UI over the Bluetooth presence log collected by `ble-presence-daemon.py`.

- **URL:** http://192.168.2.144:8092/
- **Unit:** `ble-dash.service` (enabled, `Restart=on-failure`)
- **Code:** `/opt/ble-dash/app.py`
- **Data:** `/root/.ble-presence/ble.db` + `health.json` (both owned by the daemon)

## Why it exists

The BLE logger had no UI at all — the only way to see its data was to query SQLite
by hand. Worse, the original daemon could *die silently* while systemd still
reported `active` and the hourly log printed "0 currently visible", so a dead
scanner looked identical to a quiet room for six days.

This dashboard makes both problems visible:

1. It **renders the log data** — timeline, devices, arrivals/departures.
2. It **surfaces scanner health** at the top of the page, reading `health.json`
   directly, so the page tells you when the logger is `STALLED` or `WEDGED`
   instead of quietly showing stale numbers.

## Design decisions

**Opened read-only.** The SQLite connection uses `?mode=ro` in the URI. This UI
can never write to, lock, or corrupt the live daemon's database. If the DB is
missing it fails loudly rather than degrading silently.

**Health is authoritative, not inferred.** The verdict banner is derived from
`health.json` written by the daemon, not from "did the query return rows."
A quiet house and a dead scanner both return zero rows — only the daemon can
tell you which one you're looking at.

**Gaps are honest.** Sparse history is expected: the logger was broken for most
of its life (roughly 13 of 118 days had coverage, and ~89% of all data was two
days in July 2026). Zero-count buckets are left **blank**, never interpolated,
and the footer states the real coverage window. A pretty continuous line would
be a lie.

**No `Requires=ble-presence`.** The dashboard deliberately still serves
historical data when the daemon is stopped or wedged — that is exactly when you
most want to look at it.

## API

| Endpoint | Purpose |
|---|---|
| `GET /` | the dashboard |
| `GET /api/health` | live daemon state + derived verdict |
| `GET /api/summary?hours=24` | headline counts |
| `GET /api/devices?hours=24` | per-device rollup (sightings, RSSI, last seen) |
| `GET /api/events?hours=24` | arrival/disappearance events |
| `GET /api/timeline?hours=24&buckets=48` | sightings per bucket |

`hours` accepts 1..2160 (90d). `hours=0` is not valid on the API — the "All"
button sends no param and the API default of 24h applies to the summary cards,
while the coverage line always reports the true all-time span.

## Operational notes

- **Restart:** `systemctl restart ble-dash.service`
- **Logs:** `journalctl -u ble-dash.service -n 50`
- **No restart needed after editing `sites.json`** in the homelab index —
  `/api/sites` reads the file per request. Only the probe cache has a 20s TTL.

### Data sensitivity

The DB contains **BLE MAC addresses**, which are persistent hardware identifiers
and can be correlated with physical presence. It is not public data. The service
runs with `ProtectSystem=strict`, `ProtectHome=read-only`, and
`ReadOnlyPaths=/root/.ble-presence`.

The HTTP endpoint is **unauthenticated**, matching the LAN convention for other
services on this host. It is bound to `0.0.0.0:8092`, so anything on the LAN can
read it. If that ever needs tightening, front it with the existing nginx TLS
proxy and add auth there rather than complicating this app.

## Known limitations

- **`manufacturer_data` is not surfaced.** The daemon stores it as a raw Python
  `dbus.Dictionary` repr string, not JSON. Parsing it reliably would require
  changing the daemon. It is intentionally omitted rather than rendered as noise.
- **Unnamed devices are most of the list.** Only a handful of devices broadcast
  a name (`MacBook Air`, `sps`, ...). Everything else is a bare MAC address,
  shown as *unnamed* rather than pretending the address is a label.
- **`arrivals` is 0 at time of writing** while departures are 1,180. This is a
  daemon-side event-recording artifact, not a dashboard bug — the `events` table
  records `disappeared` but not a matching `arrived` for most devices. Worth
  fixing in the daemon if arrival counts matter.
