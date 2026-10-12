# BLE Presence — Operations Runbook

**Architecture:** distributed. Sensors POST to a collector; the collector owns
the DB; a dashboard reads it. See `docs/ARCHITECTURE.md`.

| Component | Host | Unit | Port |
|-----------|------|------|------|
| Collector (owns `ble.db`) | g9 (.144) | `ble-collector.service` | 8093 |
| Sensor — **primary** | framework (.195) | `ble-sensor.service` | — |
| Sensor — secondary | g9 (.144) | `ble-sensor.service` | — |
| Sensor — tertiary | orin1 (.180) | `ble-sensor.service` | — |
| Dashboard + radar | g9 (.144) | `ble-dash.service` | 8092 |

Data: `/root/.ble-presence/ble.db` (g9) · sensor state on orin1:
`/var/lib/ble-presence/`

---

## The one command that matters

```bash
python3 /root/ble-presence/verify_distributed.py
```

Exits `0` when the whole chain is healthy, non-zero otherwise, and prints which
stage failed. **Always use this instead of `systemctl is-active`.**

The point of the check is that a listening service, a running process, and a
`Discovering=1` flag can all be **true while the scanner captures nothing**.
Only the capture timestamps prove the pipeline works.

For a quick single-host view:

```bash
curl -s localhost:8093/sensors | python3 -m json.tool   # which nodes are alive
curl -s localhost:8092/api/health                       # aggregated verdict
```

---

## Health states

Per-sensor state comes from the collector registry.

| Verdict | Meaning | Action |
|---|---|---|
| `HEALTHY` | Ingested within the stale window | none |
| `QUIET` | Sensor reporting, but no BLE device seen recently | usually normal — check placement |
| `STALLED` | Not discovering; re-arm failing | check that host's sensor journal |
| `WEDGED` | 5+ consecutive re-arms failed; controller unresponsive | **reboot is required** |
| `DEGRADED` | Some sensors stale, others fine | investigate the named sensor only |

The dashboard's aggregated verdict is `HEALTHY` / `DEGRADED` / `STALLED`, and
names the stale sensor(s). With more than one sensor, one dead node no longer
blinds the system — that is the main operational gain of this architecture.

---

## Adding a sensor

1. Copy `sensor/ble-presence-sensor.py` to `/opt/ble-presence/sensor/` on the host.
2. Install `systemd/ble-sensor.service`.
3. **Change `BLE_SENSOR_ID` to something unique.** The unit ships with `g9`.
   Deploying it unchanged misattributes that host's data.
4. `systemctl enable --now ble-sensor.service`
5. Confirm the boot log shows `[<your-id>]`, then check it appears in
   `curl -s 192.168.2.144:8093/sensors`.

No collector or dashboard change is needed — the node registers itself on first
contact.

---

## Known failure modes

### Collector says nothing is registered
The collector is the single point of failure: if `:8093` is down, sensors
buffer locally (bounded, drop-oldest) and flush when it returns. Check
`systemctl status ble-collector` and `journalctl -u ble-collector`.

### Dashboard 500s *periodically* on /api/radar (the WAL trap)
Symptom: intermittent 500s, not constant. `sqlite3.OperationalError: unable to
open database file` from `radar.py`. Other endpoints may work at the same time.

**Mechanism.** `ble.db` is in WAL mode. When the collector checkpoints, SQLite
deletes `-wal` and `-shm`. The next reader must then **create** them — and even
a `mode=ro` connection needs write permission on the *directory* to do that. So
a read-only view of the data dir works while `-wal` exists and fails right after
each checkpoint. Hence "periodic".

**Two settings cause it. Do not use either:**
- `ReadOnlyPaths=/root/.ble-presence`
- `ProtectHome=read-only` (also makes `/root` read-only — this one is easy to
  add for hardening without realising it breaks WAL)

**Fix:** keep `ProtectHome=read-only` for the rest of `/root`, and carve out the
data dir:
```ini
ProtectHome=read-only
ReadWritePaths=/root/.ble-presence
```
Read-only enforcement comes from the app's `mode=ro` URI (SQLite-enforced), not
the mount.

**Diagnose** with `docs/diagnose-wal-permissions.py` — run it normally, then
inside the service sandbox:
```bash
PID=$(systemctl show -p MainPID --value ble-dash.service)
nsenter -t $PID -m -p -- /usr/bin/python3 docs/diagnose-wal-permissions.py
```
Compare `dir writable=` and `wal exists=` between the two. `writable=False`
inside the sandbox is the smoking gun.

**Test the fix properly** by *deleting* the WAL files first — otherwise they
exist and hide the bug:
```bash
systemctl stop ble-dash
rm -f /root/.ble-presence/ble.db-wal /root/.ble-presence/ble.db-shm
systemctl start ble-dash
curl -s -o /dev/null -w '%{http_code}\n' 'localhost:8092/api/radar?window=120'
```

### A sensor wedges (Intel AX201 stuck scan state)
**Symptom.** No sightings for hours, while `Discovering` is `1` and every
`StartDiscovery()` returns `org.bluez.Error.InProgress`, `Powered=False`
returns `Busy`, and `dmesg` shows `Opcode 0x0402 failed: -16`.

This is a kernel-level adapter wedge; no software fix works. **Reboot the host.**
The collector and other sensors keep running — only that node drops out, and
the dashboard reports `DEGRADED` rather than failing entirely.

### A sensor stops capturing after an initial burst
**Symptom.** A node records a handful of devices right after start, then its
sighting count freezes while `Discovering` stays `True` and the health file says
`HEALTHY`. Counts in `/stats` stop rising.

**Cause (fixed).** BlueZ's `PropertiesChanged` signal carries only the *changed*
properties — usually just `RSSI` — and **never** includes `Address`. A capture
path that requires `Address` drops every update, so each device is logged once
on `InterfacesAdded` and never again.

**If you see this again**, log the raw signal contents to confirm what BlueZ is
actually sending (`docs/diagnose-props.py`). Expect `InterfacesAdded` to carry
Address and `PropertiesChanged` not to. The sensor recovers the address from
the BlueZ object path (`dev_AA_BB_CC_DD_EE_FF`).

**Watch for it with:**
```bash
python3 /root/ble-presence/verify_continuous.py
```
That samples repeatedly and fails if any sensor's counts stop rising — a single
snapshot cannot detect this class of bug.

### A sensor looks healthy but contributes almost nothing
`Discovering: True` and a green health state say nothing about capture *volume*.
Rank nodes on accumulated data, never on a short window:
```bash
python3 /root/ble-presence/compare_sensors.py
```
Short BLE windows are bursty and will happily invert the true ordering.

### Radar shows no devices
The radar reads `presence_log`, which the **collector** maintains on ingest.
If `sightings` is filling but `presence_log` is stale, the collector is running
an older build. Verify with:

```bash
sqlite3 'file:/root/.ble-presence/ble.db?mode=ro' \
  'select count(*), max(last_seen) from presence_log;'
```

---

## Appendix: Intel AX201 stuck scan state — full details

**Symptom.** No sightings recorded for hours or days, while:
- `Discovering` → `1` (or flipping)
- Every `StartDiscovery()` → `org.bluez.Error.InProgress: Operation already in progress`
- `Powered=False` → `org.bluez.Error.Failed: Busy`
- kernel log: `Bluetooth: hci0: Opcode 0x0402 failed: -16`

`0x0402` is **LE Set Scan Parameters**; `-16` is **EBUSY**. The controller has a
latched scan state it will not release.

**What does NOT fix it** (all verified on this host):

| Attempt | Result |
|---|---|
| `systemctl restart bluetooth` | no effect |
| `StopDiscovery()` then `StartDiscovery()` | InProgress |
| `btmgmt power off` / `power on` | `status 0x0a (Busy)` |
| USB unbind/rebind (`btusb`, device `3-10`) | `No such device` |
| Power-cycling via D-Bus `Powered` property | `Failed: Busy` |

**The only fix is a reboot.** The daemon cannot recover this itself and is
designed not to hammer the controller trying.

**Detect it early:** `Opcode 0x0402 failed: -16` in `dmesg` is the leading
indicator — it appears before capture stops entirely.

### Using this host as a QA target

This bug is *useful*. Because the controller is genuinely wedged, g9 is a
ready-made test bench for the watchdog: start the service and confirm that
within ~10 minutes it reports `STALLED`, then after 5 failed re-arms escalates
to `WEDGED` and backs off to hourly retries. That is exactly the case the old
daemon silently swallowed for six days.

---

## Why the old daemon failed silently

Three independent defects, all now fixed:

1. **`mainloop.run()` was called once and never re-entered.** When an unhandled
   D-Bus exception unwound the GLib loop, the process stayed alive and systemd
   reported `active`, but **no signal was ever delivered again**. Measured
   restart counts of 3+ within a minute of startup confirm the loop returns
   routinely.

2. **`Restart=on-failure` never fired.** The process never exited, so systemd
   had no failure to react to. Now `Restart=always` plus `WatchdogSec=300` with
   `sd_notify(WATCHDOG=1)` — if the GLib loop dies, notifications stop and
   systemd restarts the unit.

3. **The hourly report could not distinguish quiet from dead.** It printed
   `0 currently visible` whether nothing was nearby or the scanner had been dead
   for six days. The report now prints `STALLED — no capture for Nm` and the
   health file carries `seconds_since_last_sighting` plus a `stale` boolean.

### Data note: historical coverage was always sparse

The DB looks like a six-month record. It is not. Only **13 of 118 days** have
any capture, and 3,509 of 3,960 sightings (89%) are from Jul 27–28 alone. Treat
device-level history as *anecdote*, not a census. The `presence_log` table has a
`UNIQUE` constraint on `address` with no time-bucketing, so it is a
"first/last seen ever" table, not a per-visit history.

---

## Fixes applied (2026-09-28)

| Fix | Detail |
|---|---|
| Re-entrant main loop | `while True: mainloop.run()` with exception logging and re-arm on restart |
| Watchdog | Every 60s; re-arms after 10 min with no capture |
| Wedge back-off | After 5 failed re-arms: log `WEDGED`, notify, retry hourly only |
| Health file | `~/.ble-presence/health.json`, atomic write, refreshed every 60s |
| `health` subcommand | Exit-code-able status for external monitors |
| Honest report | Prints time-since-last-capture and health verdict |
| Staleness seeded from DB | Restart no longer reports HEALTHY for its first 10 min |
| No reset on re-arm | A clean `StartDiscovery` is not treated as proof of capture |
| InProgress handling | Waits for teardown; retries through transient InProgress |
| Rate limit | 600 sightings/min cap guards the disk |
| Log dedup | Removed the daemon's direct file write; systemd owns stdout |
| `Type=notify` | Sends `READY=1`, `STOPPING=1`, `WATCHDOG=1` |
| `PartOf=bluetooth.service` | Restarts when BlueZ restarts |
| SELinux exec fix | `ExecStart=/usr/bin/python3 /root/...py` — see below |

### SELinux gotcha (important)

The unit originally used `ExecStart=/root/ble-presence-daemon.py start`, which
works only because that inode predates a relabel. **Any edit to the script
rewrites it and it stops being executable by systemd:**

```
avc: denied { execute } ... scontext=init_t tcontext=admin_home_t
systemd: Failed at step EXEC spawning /root/ble-presence-daemon.py: Permission denied
```

Files under `/root` carry `admin_home_t`, which `init_t` cannot execute. The fix
is to invoke through the interpreter (`/usr/bin/python3`, which is `bin_t`) so
only *read* access to the script is needed. **Do not revert this.** It also
means future edits to the script are safe.

---

## Manual re-arm

The daemon does this itself, but to force it:

```bash
sudo systemctl restart ble-presence     # clean re-arm; safe
/usr/bin/python3 /root/ble-presence-daemon.py health
```

Do not run multiple instances — `StartDiscovery` conflicts and yields
`InProgress` for everyone.

## Query commands

```bash
/usr/bin/python3 /root/ble-presence-daemon.py status        # visible now
/usr/bin/python3 /root/ble-presence-daemon.py list          # all devices ever
/usr/bin/python3 /root/ble-presence-daemon.py stats         # summary
/usr/bin/python3 /root/ble-presence-daemon.py timeline      # recent events
/usr/bin/python3 /root/ble-presence-daemon.py history <MAC> # one device
```

## Logs

Journal only (the old `daemon.log` was archived as `daemon.log.old-corrupt` —
it contained NUL bytes from a double-write bug that broke `grep`):

```bash
sudo journalctl -u ble-presence -f
```
