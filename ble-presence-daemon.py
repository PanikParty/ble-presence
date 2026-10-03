#!/usr/bin/env python3
"""
BLE Presence Daemon — continuous BLE device presence logging.

Stores every sighting in SQLite with RSSI, timestamps, and device info.
Supports live monitoring, historical queries, and presence change detection.

Usage:
  # Daemon mode — scan + log continuously
  ./ble-presence-daemon.py start           # foreground
  ./ble-presence-daemon.py start --daemon  # background (detach)

  # Query modes (against the running DB)
  ./ble-presence-daemon.py status          # currently visible devices
  ./ble-presence-daemon.py list            # all unique devices ever seen
  ./ble-presence-daemon.py history <addr>  # sightings for one device
  ./ble-presence-daemon.py timeline        # who was present at what times
  ./ble-presence-daemon.py stats           # summary statistics

  # Control a running daemon (via PID file)
  ./ble-presence-daemon.py stop
  ./ble-presence-daemon.py restart

Database: ~/.ble-presence/ble.db  (auto-created)
PID file: ~/.ble-presence/daemon.pid
"""

import argparse
import json
import os
import signal
import sqlite3
import sys
import time
import dbus
import dbus.mainloop.glib
from datetime import datetime, timezone
from gi.repository import GLib
from pathlib import Path

# ---------------------------------------------------------------------------
#  Constants
# ---------------------------------------------------------------------------
BLUEZ_SERVICE = "org.bluez"
INTERFACE_ADAPTER = "org.bluez.Adapter1"
INTERFACE_DEVICE = "org.bluez.Device1"
INTERFACE_OBJECT_MGR = "org.freedesktop.DBus.ObjectManager"
INTERFACE_PROPS = "org.freedesktop.DBus.Properties"

APP_NAME = "ble-presence"
DATA_DIR = Path.home() / ".ble-presence"
DB_PATH = DATA_DIR / "ble.db"
PID_PATH = DATA_DIR / "daemon.pid"
LOG_PATH = DATA_DIR / "daemon.log"
HEALTH_PATH = DATA_DIR / "health.json"

# How long without a sighting before we consider a device "gone" (seconds)
LOST_THRESHOLD = 120
# How often to log summary
REPORT_INTERVAL = 3600  # 1 hour

# --- Robustness tuning -------------------------------------------------
# If no sighting has been recorded for this many seconds, assume the BlueZ
# discovery session has gone stale and re-arm it. BLE is bursty, so this is
# deliberately generous: a genuinely quiet 10 minutes is normal here.
STALE_AFTER = 600
# How often the watchdog evaluates staleness.
WATCHDOG_INTERVAL = 60
# Hard ceiling on sightings-per-minute we're willing to write. Protects the DB
# if a scanner ever goes into a tight loop. 0 disables the cap.
DB_RATE_LIMIT_PER_MIN = 600
# Journal/notify only after this many consecutive failed re-arms.
ALERT_AFTER_FAILURES = 3
# After this many consecutive failures, assume the controller is wedged (not
# merely quiet) and back off — the Intel AX201 can enter a stuck scan state
# where LE Set Scan Parameters returns EBUSY forever and no software fix works.
WEDGED_AFTER_FAILURES = 5
# Once wedged, retry only this often instead of every minute.
WEDGED_RETRY_INTERVAL = 3600

# ---------------------------------------------------------------------------
#  Database
# ---------------------------------------------------------------------------

def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sightings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL,
            name TEXT DEFAULT '',
            rssi INTEGER NOT NULL,
            seen_at REAL NOT NULL,       -- unix epoch
            manufacturer_data TEXT DEFAULT '',
            service_uuids TEXT DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_sightings_addr_time
        ON sightings(address, seen_at)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS presence_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL,
            device_name TEXT DEFAULT '',
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            max_rssi INTEGER DEFAULT -127,
            sighting_count INTEGER DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_presence_addr
        ON presence_log(address)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL,
            event_type TEXT NOT NULL,    -- 'appeared', 'disappeared', 'rssi_change'
            details TEXT DEFAULT '',
            occurred_at REAL NOT NULL
        )
    """)
    conn.commit()
    return conn


def fmt_ts(t=None):
    if t is None:
        t = time.time()
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def fmt_local_ts(t=None):
    if t is None:
        t = time.time()
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
#  Scanner + Logger
# ---------------------------------------------------------------------------

class PresenceLogger:
    def __init__(self, verbose=False):
        self.verbose = verbose
        self.db = init_db()
        self.start_time = time.time()

        self.current_devices: dict[str, dict] = {}  # addr -> info
        self.last_report_time = self.start_time
        self.hourly_counts: dict[str, int] = {}     # addr -> count in current hour

        # --- Watchdog / health state ---
        # Seed the staleness clock from the DATABASE, not from now(). If the
        # scanner is dead, seeding with now() makes the daemon report HEALTHY
        # for the first STALE_AFTER seconds of every restart — claiming it is
        # fine when it has never captured anything.
        self.last_sighting_at = self._db_last_sighting() or (time.time() - STALE_AFTER)
        self.rearm_attempts = 0               # consecutive failed re-arms
        self.rearm_count = 0                  # lifetime successful re-arms
        self.last_rearm_at = 0.0
        self.rate_window_start = time.time()
        self.rate_window_count = 0
        self.dropped_by_rate_limit = 0
        self.loop_restarts = 0
        self.wedged_logged = False

        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SystemBus()
        self._adapter_path, self.adapter = self._find_adapter()
        self.mainloop = GLib.MainLoop()

        # Signal handlers
        self.bus.add_signal_receiver(
            self._on_interfaces_added,
            signal_name="InterfacesAdded",
            dbus_interface=INTERFACE_OBJECT_MGR,
        )
        self.bus.add_signal_receiver(
            self._on_props_changed,
            signal_name="PropertiesChanged",
            dbus_interface=INTERFACE_PROPS,
            arg0=INTERFACE_DEVICE,
            path_keyword="path",
        )

        # Periodic checks
        GLib.timeout_add_seconds(30, self._check_lost_devices)
        GLib.timeout_add_seconds(REPORT_INTERVAL, self._log_summary_report)
        GLib.timeout_add_seconds(WATCHDOG_INTERVAL, self._watchdog)

        signal.signal(signal.SIGINT, self._on_sigint)
        signal.signal(signal.SIGTERM, self._on_sigterm)

    def _db_last_sighting(self):
        """Timestamp of the most recent sighting already in the DB, or None."""
        try:
            row = self.db.execute("SELECT MAX(seen_at) FROM sightings").fetchone()
            return row[0] if row and row[0] else None
        except Exception:
            return None

    def _find_adapter(self):
        obj_mgr = dbus.Interface(
            self.bus.get_object(BLUEZ_SERVICE, "/"), INTERFACE_OBJECT_MGR
        )
        objects = obj_mgr.GetManagedObjects()
        for path, ifaces in objects.items():
            if INTERFACE_ADAPTER in ifaces:
                props = ifaces[INTERFACE_ADAPTER]
                self._log(f"Adapter: {path.split('/')[-1]} ({props.get('Name', '?')})")
                self._log(f"Address: {props.get('Address', '?').upper()}")
                return path, dbus.Interface(
                    self.bus.get_object(BLUEZ_SERVICE, path), INTERFACE_ADAPTER
                )
        raise RuntimeError("No BLE adapter found")

    def _log(self, msg):
        """Log to stdout only.

        systemd captures stdout into LOG_PATH via StandardOutput=append:, so
        this MUST NOT also write the file directly — doing so duplicated every
        line in the log.
        """
        print(f"[{fmt_local_ts()}] {msg}", flush=True)

    # ------------------------------------------------------------------
    #  Discovery management
    # ------------------------------------------------------------------

    def _discovering(self):
        """Ask BlueZ whether a discovery session is actually live."""
        try:
            props = dbus.Interface(
                self.bus.get_object(BLUEZ_SERVICE, self._adapter_path),
                INTERFACE_PROPS,
            )
            return bool(props.Get(INTERFACE_ADAPTER, "Discovering"))
        except Exception as exc:
            self._log(f"WARN could not read Discovering: {exc}")
            return False

    def _rearm_discovery(self, reason):
        """Stop and re-start the discovery session. Returns True on success.

        A BlueZ discovery session can die while the adapter still reports
        Discovering=1 (the kernel scan fails separately — e.g. LE Set Scan
        Parameters returning EBUSY). Cycling the session is the only reliable
        way to clear that. StopDiscovery raises 'No discovery started' when the
        session is already gone, which is expected and not an error.
        """
        # Only stop if something is actually running. Calling StopDiscovery
        # unconditionally leaves BlueZ mid-teardown, so the immediately
        # following StartDiscovery fails with InProgress.
        if self._discovering():
            try:
                self.adapter.StopDiscovery()
                # Wait for BlueZ to actually finish tearing the session down
                # rather than assuming a fixed delay is enough.
                for _ in range(20):
                    if not self._discovering():
                        break
                    time.sleep(0.25)
            except Exception as exc:
                self._log(f"WARN StopDiscovery: {str(exc)[:120]}")
                time.sleep(0.5)
        else:
            time.sleep(0.2)

        # StartDiscovery can still race with BlueZ's internal state machine.
        # Retry through InProgress instead of treating it as a hard failure.
        last_exc = None
        for attempt in range(8):
            try:
                self.adapter.StartDiscovery()
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                text = str(exc)
                if "InProgress" in text or "already in progress" in text:
                    time.sleep(0.75)   # transient — wait it out
                    continue
                break                  # real error, stop retrying

        if last_exc is not None:
            self.rearm_attempts += 1
            self._log(
                f"ERROR re-arm failed ({self.rearm_attempts} consecutive): "
                f"{str(last_exc)[:140]} [reason={reason}]"
            )
            if self.rearm_attempts >= ALERT_AFTER_FAILURES:
                self._notify(f"BLE discovery re-arm failing: {str(last_exc)[:120]}")
            return False

        # Confirm BlueZ agrees, allowing a moment for the property to settle.
        for _ in range(10):
            if self._discovering():
                break
            time.sleep(0.25)

        if not self._discovering():
            self.rearm_attempts += 1
            self._log(
                f"ERROR re-arm reported OK but Discovering is false "
                f"({self.rearm_attempts} consecutive) [reason={reason}]"
            )
            if self.rearm_attempts >= ALERT_AFTER_FAILURES:
                self._notify("BLE re-arm reports OK but Discovering=false")
            return False

        self.rearm_attempts = 0
        self.rearm_count += 1
        self.last_rearm_at = time.time()
        self.wedged_logged = False
        # NOTE: deliberately does NOT reset last_sighting_at. A session that
        # starts cleanly is not proof that captures are flowing — only a real
        # sighting updates that clock. Resetting it here would hide a controller
        # that accepts StartDiscovery but never delivers data.
        self._log(f"RECOVERED discovery session re-armed [{reason}] "
                  f"(lifetime re-arms: {self.rearm_count})")
        return True

    def _notify(self, message):
        """Best-effort desktop/journal notification so a human can see it."""
        try:
            import subprocess
            subprocess.run(
                ["/usr/bin/systemd-cat", "-t", "ble-presence", "-p", "err"],
                input=message.encode(), timeout=5, check=False,
            )
        except Exception:
            pass

    def _watchdog(self):
        """Detect a silently-dead scan and bring it back."""
        now = time.time()
        silent_for = now - self.last_sighting_at

        if silent_for > STALE_AFTER:
            # Back off hard once the controller looks wedged. Repeatedly
            # re-arming a dead Intel controller just spams the kernel with
            # 'Opcode 0x0402 failed: -16' and can never succeed.
            if self.rearm_attempts >= WEDGED_AFTER_FAILURES:
                interval = WEDGED_RETRY_INTERVAL
                if not self.wedged_logged:
                    self.wedged_logged = True
                    self._log(
                        f"WEDGED — controller is unresponsive after "
                        f"{self.rearm_attempts} failed re-arms. Backing off to "
                        f"retry every {WEDGED_RETRY_INTERVAL/3600:.1f}h. "
                        f"A reboot is likely required (Intel AX201 stuck scan "
                        f"state)."
                    )
                    self._notify(
                        "BLE controller wedged (Intel AX201 stuck scan state). "
                        "A reboot is required to recover BLE scanning."
                    )
                if now - self.last_rearm_at < interval:
                    self._write_health()
                    return True
            else:
                interval = WATCHDOG_INTERVAL

            if now - self.last_rearm_at >= interval:
                self._rearm_discovery(f"no sightings for {silent_for/60:.1f} min")

        self._write_health()
        return True  # keep the timer

    def _write_health(self):
        """Emit a machine-readable health file for external monitors.

        Deliberately includes the raw capture timestamp so a monitor can tell
        'nothing is nearby' apart from 'the scan is dead' — the exact
        distinction the old hourly report could not make.
        """
        now = time.time()
        payload = {
            "updated_at": now,
            "updated_at_iso": fmt_local_ts(now),
            "started_at": self.start_time,
            "uptime_seconds": round(now - self.start_time, 1),
            "adapter": self._adapter_path,
            "discovering": self._discovering(),
            "last_sighting_at": self.last_sighting_at,
            "seconds_since_last_sighting": round(now - self.last_sighting_at, 1),
            "stale": (now - self.last_sighting_at) > STALE_AFTER,
            "stale_after_seconds": STALE_AFTER,
            "currently_visible": len(self.current_devices),
            "rearm_count": self.rearm_count,
            "consecutive_rearm_failures": self.rearm_attempts,
            "wedged": self.rearm_attempts >= WEDGED_AFTER_FAILURES,
            "loop_restarts": self.loop_restarts,
            "dropped_by_rate_limit": self.dropped_by_rate_limit,
        }
        try:
            tmp = HEALTH_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2))
            tmp.replace(HEALTH_PATH)  # atomic
        except Exception as exc:
            self._log(f"WARN could not write health file: {exc}")

        # Tell systemd we're alive. Without this, WatchdogSec kills the unit
        # every interval. It doubles as proof the GLib loop is still spinning:
        # if the loop dies, this stops being called and systemd restarts us.
        self._sd_notify("WATCHDOG=1")

    def _sd_notify(self, state):
        """Send an sd_notify message, or no-op if not running under systemd."""
        sock_path = os.environ.get("NOTIFY_SOCKET")
        if not sock_path:
            return
        try:
            import socket as _socket
            addr = sock_path
            if addr.startswith("@"):
                addr = "\0" + addr[1:]
            with _socket.socket(_socket.AF_UNIX, _socket.SOCK_DGRAM) as s:
                s.connect(addr)
                s.sendall(state.encode())
        except Exception:
            pass  # notifications are best-effort, never fatal

    def start(self):
        self._rearm_discovery("startup")
        self._write_health()
        self._log("Scanning started — logging BLE presence to " + str(DB_PATH))
        # Type=notify units must announce readiness or systemd times out and
        # SIGABRTs the process.
        self._sd_notify("READY=1")
        self._sd_notify(f"STATUS=scanning, {self.rearm_count} re-arm(s)")
        # Re-enter the loop if it ever returns. An unhandled exception in a
        # D-Bus callback unwinds run(); without this the process stays alive,
        # systemd still reports active, and the hourly timer keeps ticking
        # while no signal is ever delivered again.
        while True:
            try:
                self.mainloop.run()
                self._log("WARN main loop returned — re-entering")
            except Exception as exc:
                self._log(f"ERROR main loop raised: {type(exc).__name__}: {exc}")
            self.loop_restarts += 1
            self._sd_notify(f"STATUS=loop restarted {self.loop_restarts}x")
            if self.loop_restarts > 1:
                self._notify(f"BLE main loop restarted {self.loop_restarts}x")
            time.sleep(2)
            # Re-arm too: if the loop died the discovery session is suspect.
            self._rearm_discovery(f"loop restart #{self.loop_restarts}")
            self._write_health()

    def stop(self):
        self._sd_notify("STOPPING=1")
        try:
            self.adapter.StopDiscovery()
        except Exception:
            pass
        self._log("Scanning stopped")
        self._write_health()

    def _on_interfaces_added(self, path, interfaces):
        if INTERFACE_DEVICE in interfaces:
            self._process_device(path, interfaces[INTERFACE_DEVICE], is_new=True)

    def _on_props_changed(self, interface, changed, invalidated, path):
        if interface == INTERFACE_DEVICE:
            self._process_device(path, changed, is_new=False)

    def _process_device(self, path, props, is_new=False):
        addr = str(props.get("Address", ""))
        if not addr:
            return

        name = str(props.get("Name", props.get("Alias", "")))
        rssi = int(props.get("RSSI", -127))
        now = time.time()

        # Rate limit — guards against a runaway scan loop filling the disk.
        if DB_RATE_LIMIT_PER_MIN:
            if now - self.rate_window_start >= 60:
                self.rate_window_start = now
                self.rate_window_count = 0
            self.rate_window_count += 1
            if self.rate_window_count > DB_RATE_LIMIT_PER_MIN:
                self.dropped_by_rate_limit += 1
                if self.dropped_by_rate_limit % 1000 == 1:
                    self._log(
                        f"WARN rate limit hit — dropped {self.dropped_by_rate_limit} "
                        f"sightings so far (cap {DB_RATE_LIMIT_PER_MIN}/min)"
                    )
                return

        # A real sighting arrived — this is what proves the scan is alive.
        self.last_sighting_at = now

        mfg = str(props.get("ManufacturerData", {})) if "ManufacturerData" in props else ""
        uuids = ",".join(str(u) for u in props.get("ServiceUUIDs", [])) if "ServiceUUIDs" in props else ""

        # Write sighting to DB
        self.db.execute(
            "INSERT INTO sightings (address, name, rssi, seen_at, manufacturer_data, service_uuids) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (addr, name[:64], rssi, now, mfg[:256], uuids[:256]),
        )
        self.db.commit()

        # Update presence_log
        cur = self.db.execute(
            "SELECT id, first_seen, last_seen, max_rssi, sighting_count FROM presence_log WHERE address = ?",
            (addr,),
        )
        row = cur.fetchone()
        if row:
            new_count = row[4] + 1
            new_max = max(row[3], rssi)
            self.db.execute(
                "UPDATE presence_log SET last_seen=?, max_rssi=?, sighting_count=?, device_name=? WHERE address=?",
                (now, new_max, new_count, name[:64], addr),
            )
        else:
            self.db.execute(
                "INSERT INTO presence_log (address, device_name, first_seen, last_seen, max_rssi, sighting_count) "
                "VALUES (?, ?, ?, ?, ?, 1)",
                (addr, name[:64], now, now, rssi),
            )
            self.db.execute(
                "INSERT INTO events (address, event_type, details, occurred_at) VALUES (?, 'appeared', ?, ?)",
                (addr, name[:64], now),
            )
        self.db.commit()

        # Track in-memory
        prev = self.current_devices.get(addr)
        was_new = prev is None
        rssi_changed = prev and abs(prev["rssi"] - rssi) >= 10

        self.current_devices[addr] = {
            "addr": addr,
            "name": name,
            "rssi": rssi,
            "last_seen": now,
            "first_seen": now if was_new else (prev["first_seen"] if prev else now),
        }

        # Hourly count
        self.hourly_counts[addr] = self.hourly_counts.get(addr, 0) + 1

        if self.verbose:
            event = "NEW" if was_new else ("RSSI" if rssi_changed else "updt")
            display_name = name or "(no name)"
            print(f"  [{fmt_local_ts(now)}] {event:4s} {addr:18s} {rssi:4d} dBm  {display_name[:24]}")

        # Log RSSI change events
        if rssi_changed:
            self.db.execute(
                "INSERT INTO events (address, event_type, details, occurred_at) VALUES (?, 'rssi_change', ?, ?)",
                (addr, f"{prev['rssi']} -> {rssi}", now),
            )
            self.db.commit()

    def _check_lost_devices(self):
        """Detect devices that haven't been seen in LOST_THRESHOLD seconds."""
        now = time.time()
        gone_addrs = [
            addr for addr, info in self.current_devices.items()
            if now - info["last_seen"] > LOST_THRESHOLD
        ]
        for addr in gone_addrs:
            info = self.current_devices.pop(addr, None)
            if info:
                self.db.execute(
                    "INSERT INTO events (address, event_type, details, occurred_at) "
                    "VALUES (?, 'disappeared', ?, ?)",
                    (addr, info.get("name", ""), now),
                )
                self.db.commit()
                if self.verbose:
                    name = info.get("name", "(no name)")
                    self._log(f"LOST {addr} ({name[:24]}) — not seen for {LOST_THRESHOLD}s")
        return True  # keep the timer

    def _log_summary_report(self):
        """Periodic summary of what's been seen."""
        now = time.time()
        elapsed = now - self.start_time
        unique_devices = len(self.current_devices)
        total_logged = self.db.execute("SELECT COUNT(*) FROM sightings").fetchone()[0]
        total_events = self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]

        # Top devices this hour
        top = sorted(self.hourly_counts.items(), key=lambda x: -x[1])[:5]
        top_str = ", ".join(f"{addr[:17]} ({c}x)" for addr, c in top) if top else "none"

        # The old report printed "0 currently visible" forever and looked
        # healthy. Say plainly how long since the last capture, and flag a
        # stalled scan rather than reporting a cheerful zero.
        silent_for = now - self.last_sighting_at
        if silent_for > STALE_AFTER:
            health = f"STALLED — no capture for {silent_for/60:.0f}m (scanner suspect)"
        elif silent_for > LOST_THRESHOLD:
            health = f"quiet — last capture {silent_for/60:.0f}m ago"
        else:
            health = f"healthy — last capture {silent_for:.0f}s ago"

        self._log(
            f"REPORT — {elapsed / 3600:.1f}h uptime | "
            f"{unique_devices} currently visible | "
            f"{total_logged} total sightings | "
            f"{total_events} events | "
            f"{health} | "
            f"re-arms: {self.rearm_count} | "
            f"top this hour: {top_str}"
        )
        self.hourly_counts.clear()
        self._write_health()
        return True  # keep the timer

    def _on_sigint(self, sig, frame):
        self._log_summary_report()
        self.stop()
        self.mainloop.quit()

    def _on_sigterm(self, sig, frame):
        self.stop()
        self.mainloop.quit()


# ---------------------------------------------------------------------------
#  Query Commands
# ---------------------------------------------------------------------------

def cmd_status():
    """Show currently visible devices (last 120s)."""
    db = init_db()
    cutoff = time.time() - LOST_THRESHOLD
    rows = db.execute("""
        SELECT address, device_name, max_rssi, first_seen, last_seen, sighting_count
        FROM presence_log
        WHERE last_seen > ?
        ORDER BY max_rssi DESC
    """, (cutoff,)).fetchall()

    if not rows:
        print("  No devices currently visible.")
        return

    print(f"  Currently visible devices (seen in last {LOST_THRESHOLD}s):")
    print()
    print(f"  {'Address':18s}  {'Name':20s}  {'Best RSSI':9s}  {'Sightings':9s}  {'Last Seen'}")
    print(f"  {'──────────────':18s}  {'────────────────────':20s}  {'─────────':9s}  {'─────────':9s}  {'─────────────────────'}")
    for addr, name, max_rssi, first_seen, last_seen, count in rows:
        name_d = (name or "(no name)")[:20]
        print(f"  {addr:18s}  {name_d:20s}  {max_rssi:4d} dBm    {count:5d}      {fmt_local_ts(last_seen)}")
    print()


def cmd_list():
    """List all unique device addresses ever seen."""
    db = init_db()
    rows = db.execute("""
        SELECT address, device_name, first_seen, last_seen, sighting_count, max_rssi
        FROM presence_log
        ORDER BY last_seen DESC
    """).fetchall()

    if not rows:
        print("  No devices recorded yet.")
        return

    total = len(rows)
    total_sightings = db.execute("SELECT COUNT(*) FROM sightings").fetchone()[0]

    print(f"  {total} unique device(s) — {total_sightings} total sighting(s)")
    print()
    print(f"  {'Address':18s}  {'Name':20s}  {'Best RSSI':9s}  {'Sightings':9s}  {'Last Seen'}")
    print(f"  {'──────────────':18s}  {'────────────────────':20s}  {'─────────':9s}  {'─────────':9s}  {'─────────────────────'}")
    for addr, name, first_seen, last_seen, count, max_rssi in rows:
        name_d = (name or "(no name)")[:20]
        print(f"  {addr:18s}  {name_d:20s}  {max_rssi:4d} dBm    {count:5d}      {fmt_local_ts(last_seen)}")
    print()


def cmd_history(addr):
    """Show timelime of sightings for a specific device."""
    db = init_db()
    rows = db.execute("""
        SELECT seen_at, rssi, name
        FROM sightings
        WHERE address = ?
        ORDER BY seen_at
    """, (addr,)).fetchall()

    if not rows:
        print(f"  No sightings for {addr}")
        return

    # Also get events
    events = db.execute("""
        SELECT occurred_at, event_type, details
        FROM events
        WHERE address = ?
        ORDER BY occurred_at
    """, (addr,)).fetchall()

    # Device summary
    info = db.execute("""
        SELECT device_name, first_seen, last_seen, sighting_count, max_rssi
        FROM presence_log WHERE address = ?
    """, (addr,)).fetchone()

    if info:
        name, first_seen, last_seen, count, max_rssi = info
        print(f"  Device: {addr}")
        print(f"  Name:   {name or '(no name)'}")
        print(f"  First:  {fmt_local_ts(first_seen)}")
        print(f"  Last:   {fmt_local_ts(last_seen)}")
        print(f"  Total:  {count} sightings")
        print(f"  Best:   {max_rssi} dBm")
        print(f"  Duration: {(last_seen - first_seen) / 3600:.1f}h")
        print()

    print(f"  Signal history ({len(rows)} sightings):")
    print(f"  {'Time':24s}  {'RSSI':6s}  {'Name'}")
    print(f"  {'────────────────────────':24s}  {'──────':6s}  {'───────'}")
    for seen_at, rssi, name in rows[-100:]:  # last 100
        print(f"  {fmt_local_ts(seen_at):24s}  {rssi:4d} dBm  {name[:24] or '(no name)'}")

    if events:
        print(f"\n  Events ({len(events)}):")
        print(f"  {'Time':24s}  {'Type':15s}  {'Details'}")
        print(f"  {'────────────────────────':24s}  {'───────────────':15s}  {'───────'}")
        for occurred_at, etype, details in events[-20:]:
            print(f"  {fmt_local_ts(occurred_at):24s}  {etype:15s}  {details[:40]}")


def cmd_timeline():
    """Show timeline of device appearances/disappearances."""
    db = init_db()
    events = db.execute("""
        SELECT e.occurred_at, e.event_type, e.address, COALESCE(p.device_name, '')
        FROM events e
        LEFT JOIN presence_log p ON e.address = p.address
        ORDER BY e.occurred_at DESC
        LIMIT 50
    """).fetchall()

    if not events:
        print("  No events recorded yet.")
        return

    print(f"  Recent events (last 50):")
    print(f"  {'Time':24s}  {'Event':15s}  {'Device':18s}  {'Name'}")
    print(f"  {'────────────────────────':24s}  {'───────────────':15s}  {'──────────────':18s}  {'───────'}")
    for ts, etype, addr, name in events:
        print(f"  {fmt_local_ts(ts):24s}  {etype:15s}  {addr:18s}  {name[:24] or '(no name)'}")


def cmd_stats():
    """Show summary statistics."""
    db = init_db()
    total_sightings = db.execute("SELECT COUNT(*) FROM sightings").fetchone()[0]
    total_events = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    unique_devices = db.execute("SELECT COUNT(*) FROM presence_log").fetchone()[0]

    # Hourly breakdown (last 24h)
    cutoff_24h = time.time() - 86400
    hourly = db.execute("""
        SELECT CAST(strftime('%H', seen_at, 'unixepoch') AS INTEGER) as hour,
               COUNT(*) as cnt
        FROM sightings
        WHERE seen_at > ?
        GROUP BY hour
        ORDER BY hour
    """, (cutoff_24h,)).fetchall()

    # Top seen devices
    top = db.execute("""
        SELECT address, device_name, sighting_count, max_rssi
        FROM presence_log
        ORDER BY sighting_count DESC
        LIMIT 10
    """).fetchall()

    # Currently visible
    now = time.time()
    current = db.execute("""
        SELECT COUNT(*) FROM presence_log WHERE last_seen > ?
    """, (now - LOST_THRESHOLD,)).fetchone()[0]

    # First recorded
    first = db.execute("SELECT MIN(seen_at) FROM sightings").fetchone()[0]

    print(f"  BLE Presence Statistics")
    print(f"  ───────────────────────")
    print(f"  Database:     {DB_PATH}")
    print(f"  Total sightings: {total_sightings}")
    print(f"  Total events:    {total_events}")
    print(f"  Unique devices:  {unique_devices}")
    print(f"  Currently visible: {current}")
    print(f"  Recording since:   {fmt_local_ts(first) if first else 'N/A'}")
    print()

    if hourly:
        print(f"  Activity by hour (last 24h):")
        print(f"  {'Hour':6s}  {'Sightings':10s}")
        print(f"  {'──────':6s}  {'──────────':10s}")
        for hour, cnt in hourly:
            bar = "█" * max(1, cnt // 5)
            print(f"  {hour:02d}:00  {cnt:6d}  {bar}")

    if top:
        print(f"\n  Top 10 most-seen devices:")
        print(f"  {'Address':18s}  {'Name':20s}  {'Sightings':9s}  {'Best RSSI'}")
        print(f"  {'──────────────':18s}  {'────────────────────':20s}  {'─────────':9s}  {'─────────'}")
        for addr, name, count, max_rssi in top:
            name_d = (name or "(no name)")[:20]
            print(f"  {addr:18s}  {name_d:20s}  {count:5d}      {max_rssi:4d} dBm")


def cmd_health():
    """Report whether the scan is actually alive.

    This is the check the old hourly report could not do. 'No devices
    currently visible' and 'the scanner has been dead for six days' looked
    identical from the outside.
    """
    if not HEALTH_PATH.exists():
        print("  No health file yet — daemon has not written one.")
        print(f"  Expected at: {HEALTH_PATH}")
        return 1

    try:
        h = json.loads(HEALTH_PATH.read_text())
    except Exception as exc:
        print(f"  Could not parse health file: {exc}")
        return 1

    age = time.time() - h.get("updated_at", 0)
    stale = h.get("stale", False)
    silent = h.get("seconds_since_last_sighting", 0)

    if age > 180:
        verdict = "DEAD"
        detail = f"health file is {age/60:.1f} min old — daemon is not running"
    elif h.get("wedged"):
        verdict = "WEDGED"
        detail = ("controller unresponsive after repeated re-arms — "
                  "a reboot is required to recover BLE scanning")
    elif stale:
        verdict = "STALLED"
        detail = f"no capture for {silent/60:.1f} min — scanner suspect"
    else:
        verdict = "HEALTHY"
        detail = f"last capture {silent:.0f}s ago"

    print(f"  BLE Presence — {verdict}")
    print(f"  {'─' * 46}")
    print(f"  {detail}")
    print()
    print(f"  Adapter:            {h.get('adapter', '?')}")
    print(f"  Discovering:        {h.get('discovering')}")
    print(f"  Last sighting:      {fmt_local_ts(h.get('last_sighting_at')) if h.get('last_sighting_at') else 'never'}")
    print(f"  Silent for:         {silent:.0f}s (stale threshold {h.get('stale_after_seconds')}s)")
    print(f"  Currently visible:  {h.get('currently_visible')}")
    print(f"  Uptime:             {h.get('uptime_seconds', 0)/3600:.1f}h")
    print(f"  Discovery re-arms:  {h.get('rearm_count')} (lifetime)")
    print(f"  Failed re-arms:     {h.get('consecutive_rearm_failures')} (consecutive)")
    print(f"  Loop restarts:      {h.get('loop_restarts')}")
    print(f"  Dropped (rate cap): {h.get('dropped_by_rate_limit')}")
    print(f"  Health file age:    {age:.0f}s")
    return 0 if verdict == "HEALTHY" else 2


# ---------------------------------------------------------------------------
#  Daemon lifecycle (simple background with PID file)
# ---------------------------------------------------------------------------

def daemonize():
    """Double-fork daemonization."""
    pid = os.fork()
    if pid > 0:
        # Parent exits
        with open(PID_PATH, "w") as f:
            f.write(str(pid))
        sys.exit(0)

    # Child (first fork)
    os.setsid()
    os.umask(0)

    pid2 = os.fork()
    if pid2 > 0:
        sys.exit(0)

    # Grandchild — the daemon
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))

    # Close std fds
    sys.stdin.close()
    sys.stdout = open(LOG_PATH, "a")
    sys.stderr = open(LOG_PATH, "a")

    # Run
    logger = PresenceLogger(verbose=False)
    logger.start()


def cmd_start(args):
    # Under systemd the unit is Type=simple and owns the process — forking
    # would detach from systemd's supervision and break Restart= and the PID
    # tracking. Only honour --daemon when we are NOT running under systemd.
    under_systemd = os.environ.get("INVOCATION_ID") is not None

    if under_systemd and args.daemon:
        print("  Running under systemd — ignoring --daemon (systemd supervises us)")
        args.daemon = False

    if not under_systemd and PID_PATH.exists():
        pid = PID_PATH.read_text().strip()
        if os.path.exists(f"/proc/{pid}"):
            print(f"  Daemon already running (PID {pid})")
            print(f"  Use 'stop' then 'start' to restart")
            return 1
        else:
            PID_PATH.unlink()

    if args.daemon:
        print(f"  Starting BLE presence daemon in background...")
        print(f"  Log:  {LOG_PATH}")
        print(f"  DB:   {DB_PATH}")
        daemonize()
    else:
        print(f"  Starting BLE presence daemon (foreground)...")
        print(f"  DB:   {DB_PATH}")
        print(f"  Ctrl+C to stop")
        print()
        if not under_systemd:
            PID_PATH.write_text(str(os.getpid()))
        logger = PresenceLogger(verbose=not under_systemd)
        try:
            logger.start()
        finally:
            if not under_systemd:
                PID_PATH.unlink(missing_ok=True)


def cmd_stop():
    if not PID_PATH.exists():
        print("  No PID file found. Is the daemon running?")
        return 1
    pid = int(PID_PATH.read_text().strip())
    try:
        os.kill(pid, signal.SIGTERM)
        # Wait for it to die
        for _ in range(10):
            try:
                os.kill(pid, 0)
                time.sleep(0.5)
            except OSError:
                break
        PID_PATH.unlink(missing_ok=True)
        print(f"  Daemon (PID {pid}) stopped.")
    except ProcessLookupError:
        PID_PATH.unlink(missing_ok=True)
        print(f"  PID {pid} not running. Cleaned up PID file.")


def cmd_restart():
    cmd_stop()
    time.sleep(1)
    # Need args... just call start with default
    class FakeArgs:
        daemon = True
    cmd_start(FakeArgs())


# ---------------------------------------------------------------------------
#  Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="BLE Presence Daemon — continuous device logging",
    )
    sub = ap.add_subparsers(dest="command")

    # start
    p_start = sub.add_parser("start", help="Start the daemon")
    p_start.add_argument("--daemon", action="store_true", help="Run in background")

    sub.add_parser("stop", help="Stop the daemon")
    sub.add_parser("restart", help="Restart the daemon")
    sub.add_parser("status", help="Show currently visible devices")
    sub.add_parser("list", help="List all devices ever seen")
    sub.add_parser("stats", help="Show statistics")
    sub.add_parser("timeline", help="Show event timeline")
    sub.add_parser("health", help="Show scanner health (is the scan actually alive?)")

    p_hist = sub.add_parser("history", help="Show sighting history for a device")
    p_hist.add_argument("address", help="Device MAC address")

    args = ap.parse_args()

    if args.command == "start":
        return cmd_start(args)
    elif args.command == "stop":
        return cmd_stop()
    elif args.command == "restart":
        return cmd_restart()
    elif args.command == "status":
        return cmd_status()
    elif args.command == "list":
        return cmd_list()
    elif args.command == "stats":
        return cmd_stats()
    elif args.command == "timeline":
        return cmd_timeline()
    elif args.command == "health":
        return cmd_health()
    elif args.command == "history":
        return cmd_history(args.address)
    else:
        ap.print_help()


if __name__ == "__main__":
    sys.exit(main() or 0)
