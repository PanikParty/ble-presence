#!/usr/bin/env python3
"""
BLE Presence Sensor — portable BLE scanner that pushes sightings to a collector.

This is the distributed counterpart to the original monolithic daemon. A sensor
scans BLE, buffers sightings, and POSTs them to a central collector. It owns no
database: durable state lives in exactly one place, so adding a node never
requires merging data.

Runs on any Linux host with BlueZ (G9, Orin1, ...). An ESP32 speaks the same
protocol — see docs/INGEST-PROTOCOL.md.

Usage:
  ble-presence-sensor.py start            # run scanner (foreground)
  ble-presence-sensor.py status           # local view: buffer + health
  ble-presence-sensor.py health           # machine-readable health (exit 2 if wedged)
  ble-presence-sensor.py test-ingest      # prove the collector accepts a batch

Config via CLI flags or environment:
  BLE_SENSOR_ID     node identity           (default: hostname)
  BLE_COLLECTOR_URL collector ingest URL
  BLE_STATE_DIR     buffer + health dir     (default: ~/.ble-presence)
"""

import argparse
import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

BLUEZ_SERVICE = "org.bluez"
INTERFACE_ADAPTER = "org.bluez.Adapter1"
INTERFACE_DEVICE = "org.bluez.Device1"
INTERFACE_OBJECT_MGR = "org.freedesktop.DBus.ObjectManager"
INTERFACE_PROPS = "org.freedesktop.DBus.Properties"

DEFAULT_COLLECTOR = "http://192.168.2.144:8093/ingest"

# --- Watchdog ---------------------------------------------------------------
STALE_AFTER = 600          # no sightings this long => re-arm discovery
WATCHDOG_INTERVAL = 60
ALERT_AFTER_FAILURES = 3
WEDGED_AFTER_FAILURES = 5
WEDGED_RETRY_INTERVAL = 3600

# --- Flush behaviour --------------------------------------------------------
FLUSH_INTERVAL = 5.0       # seconds between flush attempts when buffer non-empty
FLUSH_MAX_BATCH = 25       # flush early once this many buffered
BUFFER_MAX = 5000          # drop-oldest ceiling so an outage cannot OOM us
HEARTBEAT_INTERVAL = 60    # empty-batch heartbeat so the collector can see us
HTTP_TIMEOUT = 10
BACKOFF = [2, 4, 8, 30, 60]
# Per-device last-known state, needed because BlueZ PropertiesChanged sends only
# the changed fields (usually RSSI alone). Bounded because randomised MACs churn.
DEVICE_CACHE_MAX = 2000
# Proactively cycle the discovery session after this long even when sightings
# are flowing — guards against a session that degrades without going silent.
# 0 disables.
HEALTHY_CYCLE_AFTER = 1800


def now_iso(t=None):
    return datetime.fromtimestamp(t or time.time()).strftime("%Y-%m-%d %H:%M:%S")


class Sensor:
    def __init__(self, sensor_id, ingest_url, state_dir, verbose=False):
        self.sensor_id = sensor_id
        self.ingest_url = ingest_url
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.buffer_path = self.state_dir / "buffer.jsonl"
        self.health_path = self.state_dir / "sensor-health.json"
        self.verbose = verbose

        self.buffer = deque(maxlen=BUFFER_MAX)
        self.lock = threading.Lock()
        self.start_time = time.time()
        # Last-known field values per device. BlueZ PropertiesChanged carries
        # only what changed, so partial updates are merged against this.
        self.device_cache: dict[str, dict] = {}

        # Counters surfaced in health + heartbeat
        self.last_sighting_at = 0.0
        self.rearm_attempts = 0
        self.rearm_count = 0
        self.last_rearm_at = 0.0
        self.loop_restarts = 0
        self.dropped_by_buffer = 0
        self.sent_ok = 0
        self.sent_fail = 0
        self.batches_ok = 0
        self.wedged_logged = False
        self.consecutive_send_failures = 0
        self.backoff_idx = 0
        self.next_flush_at = 0.0

        self._restore_buffer()
        self._init_dbus()

    # -- persistence ------------------------------------------------------
    def _restore_buffer(self):
        """Reload anything a previous run could not deliver."""
        if not self.buffer_path.exists():
            return
        kept, bad = [], 0
        for line in self.buffer_path.read_text().splitlines():
            if not line.strip():
                continue
            try:
                kept.append(json.loads(line))
            except json.JSONDecodeError:
                bad += 1
        for item in kept[-BUFFER_MAX:]:
            self.buffer.append(item)
        self.buffer_path.unlink(missing_ok=True)
        if kept:
            print(f"restored {len(kept)} buffered sightings from previous run", flush=True)
        if bad:
            print(f"discarded {bad} malformed buffered lines", flush=True)

    def _persist_buffer(self):
        """Write undelivered sightings so a restart or reboot loses nothing."""
        try:
            with self.lock:
                items = list(self.buffer)
            tmp = self.buffer_path.with_suffix(".tmp")
            with tmp.open("w") as fh:
                for item in items:
                    fh.write(json.dumps(item) + "\n")
            tmp.replace(self.buffer_path)
        except Exception as exc:
            self._log(f"WARN could not persist buffer: {exc}")

    # -- dbus / discovery -------------------------------------------------
    def _init_dbus(self):
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SystemBus()
        self._adapter_path, self.adapter = self._find_adapter()
        self.mainloop = GLib.MainLoop()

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

        GLib.timeout_add_seconds(WATCHDOG_INTERVAL, self._watchdog)
        GLib.timeout_add_seconds(int(FLUSH_INTERVAL), self._flush_tick)
        GLib.timeout_add_seconds(HEARTBEAT_INTERVAL, self._heartbeat_tick)

        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGTERM, self._on_signal)

    def _find_adapter(self):
        obj_mgr = dbus.Interface(self.bus.get_object(BLUEZ_SERVICE, "/"), INTERFACE_OBJECT_MGR)
        objects = obj_mgr.GetManagedObjects()
        for path, ifaces in objects.items():
            if INTERFACE_ADAPTER in ifaces:
                props = ifaces[INTERFACE_ADAPTER]
                self._log(f"adapter {path.split('/')[-1]} ({props.get('Name', '?')}) "
                          f"{str(props.get('Address', '?')).upper()}")
                return path, dbus.Interface(
                    self.bus.get_object(BLUEZ_SERVICE, path), INTERFACE_ADAPTER)
        raise RuntimeError("no BLE adapter found")

    def _log(self, msg):
        print(f"[{now_iso()}] [{self.sensor_id}] {msg}", flush=True)

    def _discovering(self):
        try:
            props = dbus.Interface(
                self.bus.get_object(BLUEZ_SERVICE, self._adapter_path), INTERFACE_PROPS)
            return bool(props.Get(INTERFACE_ADAPTER, "Discovering"))
        except Exception:
            return False

    def _rearm_discovery(self, reason):
        if self._discovering():
            try:
                self.adapter.StopDiscovery()
                for _ in range(20):
                    if not self._discovering():
                        break
                    time.sleep(0.25)
            except Exception as exc:
                self._log(f"WARN StopDiscovery: {str(exc)[:100]}")
                time.sleep(0.5)
        else:
            time.sleep(0.2)

        last_exc = None
        for _ in range(8):
            try:
                self.adapter.StartDiscovery()
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if "InProgress" in str(exc) or "already in progress" in str(exc):
                    time.sleep(0.75)
                    continue
                break

        if last_exc is not None:
            self.rearm_attempts += 1
            self._log(f"ERROR re-arm failed ({self.rearm_attempts}x): {str(last_exc)[:120]}")
            return False

        for _ in range(10):
            if self._discovering():
                break
            time.sleep(0.25)

        if not self._discovering():
            self.rearm_attempts += 1
            self._log(f"ERROR re-arm OK but Discovering=false ({self.rearm_attempts}x)")
            return False

        self.rearm_attempts = 0
        self.rearm_count += 1
        self.last_rearm_at = time.time()
        self.wedged_logged = False
        # Deliberately NOT resetting last_sighting_at: a clean session start is
        # not evidence that captures are flowing. Only a real sighting counts.
        self._log(f"RECOVERED discovery re-armed [{reason}] (lifetime {self.rearm_count})")
        return True

    # -- capture ----------------------------------------------------------
    def _on_interfaces_added(self, path, interfaces):
        if INTERFACE_DEVICE in interfaces:
            self._capture(interfaces[INTERFACE_DEVICE], path)

    def _on_props_changed(self, interface, changed, invalidated, path):
        if interface == INTERFACE_DEVICE:
            self._capture(changed, path)

    @staticmethod
    def _addr_from_path(path):
        """Recover a MAC address from a BlueZ object path.

        BlueZ names device objects /org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF.
        This matters because PropertiesChanged does NOT include the Address
        property — only what changed (typically just RSSI). Without this the
        sensor records a device once on first sight and silently ignores every
        later update: an initial burst, then permanent silence. Verified against
        real BlueZ payloads on g9, orin1 and framework.
        """
        if not path:
            return ""
        leaf = str(path).rsplit("/", 1)[-1]
        if not leaf.startswith("dev_"):
            return ""
        return leaf[4:].replace("_", ":").upper()

    def _capture(self, props, path=None):
        # Prefer the explicit property; fall back to the object path, which is
        # the only source available on RSSI-only updates.
        addr = str(props.get("Address", "")).strip().upper() or self._addr_from_path(path)
        if not addr:
            return

        # PropertiesChanged delivers only CHANGED fields. Merge onto the last
        # known state so a partial update cannot erase fields it did not carry,
        # and so an update with no RSSI does not record a bogus -127.
        with self.lock:
            known = self.device_cache.get(addr, {})

        rssi = props.get("RSSI", known.get("rssi"))
        if rssi is None:
            return
        try:
            rssi = int(rssi)
        except (TypeError, ValueError):
            return
        if rssi < -127 or rssi > 20:
            return  # implausible; skip rather than poison the data

        tx_power = props.get("TxPower", known.get("tx_power"))
        try:
            tx_power = int(tx_power) if tx_power is not None else None
        except (TypeError, ValueError):
            tx_power = None

        name = str(props.get("Name", props.get("Alias", known.get("name", ""))))[:128]

        uuids = props.get("UUIDs")
        if uuids is None:
            service_uuids = known.get("service_uuids", "")
        else:
            service_uuids = ",".join(str(u) for u in uuids)[:256]

        # ManufacturerData is a dict {company_id: byte-array}. BlueZ may send
        # several; take the lowest company id for a stable, deterministic result.
        md = props.get("ManufacturerData")
        if md:
            try:
                cid = min(int(k) for k in md.keys())
                mfg = bytes(md[cid]).hex()[:128]
            except Exception:
                mfg = known.get("manufacturer_data", "")
        else:
            mfg = known.get("manufacturer_data", "")

        item = {
            "address": addr,
            "name": name,
            "rssi": rssi,
            "seen_at": time.time(),
            "tx_power": tx_power,
            "manufacturer_data": mfg,
            "service_uuids": service_uuids,
        }

        with self.lock:
            self.device_cache[addr] = item
            # Bound the cache: randomised MACs churn, and an unbounded dict
            # would grow without limit on a busy site.
            if len(self.device_cache) > DEVICE_CACHE_MAX:
                for stale in list(self.device_cache)[: DEVICE_CACHE_MAX // 4]:
                    if stale != addr:
                        self.device_cache.pop(stale, None)
            if len(self.buffer) == self.buffer.maxlen:
                self.dropped_by_buffer += 1
            self.buffer.append(item)
            should_flush = len(self.buffer) >= FLUSH_MAX_BATCH
        self.last_sighting_at = time.time()

        if self.verbose:
            self._log(f"seen {addr} rssi={rssi} name={item['name'][:24]}")

        if should_flush:
            self._flush()

    # -- transport --------------------------------------------------------
    def _post(self, payload):
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            self.ingest_url, data=data,
            headers={"Content-Type": "application/json", "User-Agent": f"ble-sensor/{self.sensor_id}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")

    def _flush(self):
        """Send buffered sightings. Retains the buffer on any failure."""
        with self.lock:
            if not self.buffer:
                return True
            batch = [self.buffer.popleft() for _ in range(min(len(self.buffer), 100))]

        payload = {
            "sensor_id": self.sensor_id,
            "sensor_kind": "linux-bluez",
            "batch": batch,
            "health": self._health_dict(),
        }
        try:
            status, body = self._post(payload)
            if status != 200 or not body.get("ok"):
                raise RuntimeError(f"HTTP {status} {body}")
            with self.lock:
                self.sent_ok += len(batch)
            self.batches_ok += 1
            self.consecutive_send_failures = 0
            self.backoff_idx = 0
            return True
        except Exception as exc:
            # Put them back at the FRONT so ordering is preserved.
            with self.lock:
                self.buffer.extendleft(reversed(batch))
            self.sent_fail += len(batch)
            self.consecutive_send_failures += 1
            delay = BACKOFF[min(self.backoff_idx, len(BACKOFF) - 1)]
            self.backoff_idx += 1
            self.next_flush_at = time.time() + delay
            if self.consecutive_send_failures <= 3 or self.consecutive_send_failures % 10 == 0:
                self._log(f"WARN ingest failed ({self.consecutive_send_failures}x, "
                          f"{len(batch)} held): {str(exc)[:140]}")
            self._persist_buffer()
            return False

    def _flush_tick(self):
        """GLib timer: drain the buffer unless we're in backoff."""
        now = time.time()
        if now >= self.next_flush_at:
            while True:
                with self.lock:
                    remaining = len(self.buffer)
                if remaining == 0:
                    break
                if not self._flush():
                    break
        return True

    def _heartbeat_tick(self):
        """Empty-batch heartbeat — proves the sensor is alive with nothing nearby."""
        with self.lock:
            has_data = len(self.buffer) > 0
        if has_data:
            return True  # the data flush already carries health
        try:
            self._post({
                "sensor_id": self.sensor_id,
                "sensor_kind": "linux-bluez",
                "batch": [],
                "health": self._health_dict(),
            })
        except Exception as exc:
            self._log(f"WARN heartbeat failed: {str(exc)[:120]}")
        return True

    # -- health -----------------------------------------------------------
    def _health_dict(self):
        now = time.time()
        silent = now - self.last_sighting_at if self.last_sighting_at else None
        return {
            "sensor_id": self.sensor_id,
            "discovering": self._discovering(),
            "last_sighting_at": self.last_sighting_at or None,
            "seconds_since_last_sighting": round(silent, 1) if silent is not None else None,
            "stale": (silent is None or silent > STALE_AFTER),
            "stale_after_seconds": STALE_AFTER,
            "rearm_count": self.rearm_count,
            "consecutive_rearm_failures": self.rearm_attempts,
            "wedged": self.rearm_attempts >= WEDGED_AFTER_FAILURES,
            "loop_restarts": self.loop_restarts,
            "buffered": len(self.buffer),
            "dropped_by_buffer": self.dropped_by_buffer,
            "sent_ok": self.sent_ok,
            "sent_fail": self.sent_fail,
            "batches_ok": self.batches_ok,
            "uptime_seconds": round(now - self.start_time, 1),
            "collector_url": self.ingest_url,
            "adapter": self._adapter_path,
        }

    def _write_health(self):
        payload = self._health_dict()
        payload["updated_at"] = time.time()
        payload["updated_at_iso"] = now_iso()
        try:
            tmp = self.health_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2))
            tmp.replace(self.health_path)
        except Exception as exc:
            self._log(f"WARN health write failed: {exc}")
        self._sd_notify("WATCHDOG=1")

    def _sd_notify(self, state):
        sock_path = os.environ.get("NOTIFY_SOCKET")
        if not sock_path:
            return
        try:
            addr = sock_path
            if addr.startswith("@"):
                addr = "\0" + addr[1:]
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                s.connect(addr)
                s.sendall(state.encode())
        except Exception:
            pass

    def _watchdog(self):
        """Detect a scan that has stopped delivering and bring it back.

        Two distinct failures look identical from the outside:

        1. The adapter is wedged (re-arms fail outright).
        2. The discovery session is "up" — Discovering reads True — but the
           kernel has stopped delivering results. Seen on g9's Intel AX201 with
           `Bluetooth: hci0: Received unexpected HCI Event 0x00` in dmesg. The
           radio itself was fine; the session was dead.

        `Discovering` cannot distinguish these, so this uses the only signal
        that cannot lie: whether sightings are actually arriving. A session is
        treated as suspect on silence alone, regardless of what BlueZ claims.
        Re-arming on a dead-but-reported-live session is what recovers case 2.

        A periodic healthy-session cycle also guards against slow degradation
        that never quite trips the silence threshold.
        """
        now = time.time()
        silent = now - self.last_sighting_at if self.last_sighting_at else STALE_AFTER + 1
        rearmed = False

        if silent > STALE_AFTER:
            if self.rearm_attempts >= WEDGED_AFTER_FAILURES:
                if not self.wedged_logged:
                    self.wedged_logged = True
                    self._log(f"WEDGED — {self.rearm_attempts} failed re-arms; "
                              f"retrying every {WEDGED_RETRY_INTERVAL/3600:.1f}h")
                if now - self.last_rearm_at < WEDGED_RETRY_INTERVAL:
                    self._write_health()
                    return True
            if now - self.last_rearm_at >= WATCHDOG_INTERVAL:
                self._rearm_discovery(f"no sightings for {silent/60:.1f} min")
                rearmed = True
        elif (HEALTHY_CYCLE_AFTER
              and now - max(self.last_rearm_at, self.start_time) > HEALTHY_CYCLE_AFTER):
            # Proactive cycle while things look healthy. Cheap insurance against
            # a session that degrades without ever going fully silent.
            self._log("proactive discovery cycle (session age limit)")
            self._rearm_discovery("scheduled cycle")
            rearmed = True

        if rearmed:
            self._log("discovery session refreshed; health rewritten")
        # Always refresh the health file: a stale file makes the service look
        # dead to external monitors even while it is working.
        self._write_health()
        return True

    def _on_signal(self, signum, frame):
        self._log(f"signal {signum} — flushing and stopping")
        try:
            self._flush()
        except Exception:
            pass
        self._persist_buffer()
        self._sd_notify("STOPPING=1")
        try:
            self.adapter.StopDiscovery()
        except Exception:
            pass
        self._write_health()
        raise SystemExit(0)

    # -- run --------------------------------------------------------------
    def run(self):
        # Seed the staleness clock from the persisted buffer rather than now():
        # a fresh start is not evidence the scan works.
        self.last_sighting_at = 0.0
        self._rearm_discovery("startup")
        self._write_health()
        self._log(f"scanning -> {self.ingest_url}")
        self._sd_notify("READY=1")
        self._sd_notify(f"STATUS=scanning as {self.sensor_id}")
        while True:
            try:
                self.mainloop.run()
                self._log("WARN main loop returned — re-entering")
            except SystemExit:
                raise
            except Exception as exc:
                self._log(f"ERROR main loop raised: {type(exc).__name__}: {exc}")
            self.loop_restarts += 1
            time.sleep(2)
            self._rearm_discovery(f"loop restart #{self.loop_restarts}")
            self._write_health()


def cmd_status(args):
    hp = Path(args.state_dir) / "sensor-health.json"
    if not hp.exists():
        print("no health file — sensor has never run here")
        return 1
    h = json.loads(hp.read_text())
    age = time.time() - h.get("updated_at", 0)
    print(f"Sensor:       {h.get('sensor_id')}")
    print(f"Adapter:      {h.get('adapter')}")
    print(f"Collector:    {h.get('collector_url')}")
    print(f"Discovering:  {h.get('discovering')}")
    print(f"Uptime:       {h.get('uptime_seconds', 0)/3600:.1f}h")
    print(f"Buffered:     {h.get('buffered')}")
    print(f"Sent OK:      {h.get('sent_ok')}   failed: {h.get('sent_fail')}")
    print(f"Re-arms:      {h.get('rearm_count')} (failures: {h.get('consecutive_rearm_failures')})")
    print(f"Health age:   {age:.0f}s ago")
    stale = h.get("stale")
    print(f"Capture:      {'STALLED' if stale else 'flowing'} "
          f"(last sighting {h.get('seconds_since_last_sighting')}s ago)")
    if h.get("wedged"):
        print("State:        WEDGED — reboot likely required")
    return 0


def cmd_health(args):
    hp = Path(args.state_dir) / "sensor-health.json"
    if not hp.exists():
        print(json.dumps({"state": "NO_HEALTH_FILE"}))
        return 2
    h = json.loads(hp.read_text())
    age = time.time() - h.get("updated_at", 0)
    if age > WATCHDOG_INTERVAL * 3:
        h["state"] = "DEAD"
    elif h.get("wedged"):
        h["state"] = "WEDGED"
    elif h.get("stale"):
        h["state"] = "STALLED"
    else:
        h["state"] = "HEALTHY"
    h["health_age_seconds"] = round(age, 1)
    print(json.dumps(h, indent=2))
    return 2 if h["state"] in ("DEAD", "WEDGED") else 0


def cmd_test_ingest(args):
    """Send one synthetic sighting — proves the collector path end to end."""
    payload = {
        "sensor_id": args.sensor_id,
        "sensor_kind": "linux-bluez",
        "batch": [{
            "address": "00:11:22:33:44:55",
            "name": "INGEST-TEST",
            "rssi": -60,
            "seen_at": time.time(),
        }],
        "health": {"test": True},
    }
    req = urllib.request.Request(
        args.ingest_url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "ble-sensor-test"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            print(f"HTTP {resp.status}: {resp.read().decode()}")
        return 0
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code}: {exc.read().decode()[:300]}")
        return 1
    except Exception as exc:
        print(f"FAILED: {type(exc).__name__}: {exc}")
        return 1


def main():
    host = socket.gethostname()
    ap = argparse.ArgumentParser(description="BLE Presence Sensor (distributed)")
    ap.add_argument("command", nargs="?", default="start",
                    choices=["start", "status", "health", "test-ingest"])
    ap.add_argument("--sensor-id", default=os.environ.get("BLE_SENSOR_ID", host))
    ap.add_argument("--ingest-url", default=os.environ.get("BLE_COLLECTOR_URL", DEFAULT_COLLECTOR))
    ap.add_argument("--state-dir", default=os.environ.get("BLE_STATE_DIR", str(Path.home() / ".ble-presence")))
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    if args.command == "status":
        return cmd_status(args)
    if args.command == "health":
        return cmd_health(args)
    if args.command == "test-ingest":
        return cmd_test_ingest(args)

    sensor = Sensor(args.sensor_id, args.ingest_url, args.state_dir, args.verbose)
    sensor.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
