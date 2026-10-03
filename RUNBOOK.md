# BLE Presence Logger — Operations Runbook

**Service:** `ble-presence.service` · **Host:** g9 (192.168.2.144)
**Script:** `/root/ble-presence-daemon.py` · **Data:** `/root/.ble-presence/ble.db`

---

## The one command that matters

```bash
/usr/bin/python3 /root/ble-presence-daemon.py health
```

**Always use this instead of `systemctl is-active`.** Exit codes: `0` healthy, `2`
stalled or wedged, `1` no health file.

The whole point of this command is that a listening service, a running process,
and a `Discovering=1` flag can all be **true while the scanner captures nothing**.
Only the health file reports the last time a sighting actually landed.

---

## Health states

| Verdict | Meaning | Action |
|---|---|---|
| `HEALTHY` | Sighting captured recently | none |
| `STALLED` | No capture for >10 min; daemon is trying to re-arm | wait one watchdog cycle, re-check |
| `WEDGED` | 5+ consecutive re-arms failed; controller unresponsive | **reboot is required** |
| `DEAD` | Health file not updated for >3 min; daemon is down | `systemctl restart ble-presence` |

---

## Known failure mode: Intel AX201 stuck scan state

**Symptom.** No sightings recorded for hours or days, while:
- `systemctl is-active ble-presence` → `active`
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
