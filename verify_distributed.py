#!/usr/bin/env python3
"""End-to-end verification of the distributed BLE presence pipeline.

Checks the full chain: sensor -> collector -> central DB -> dashboard.
Run on g9. Exit code 0 = all checks passed.
"""
import json
import sqlite3
import subprocess
import time
import urllib.request

COLLECTOR = "http://192.168.2.144:8093"
DASH = "http://192.168.2.144:8092"
DB = "file:/root/.ble-presence/ble.db?mode=ro"
EXPECTED_SENSORS = {"g9", "orin1"}
ok = True


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "verify"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode())


print("=" * 64)
print(" DISTRIBUTED BLE PIPELINE — VERIFICATION")
print("=" * 64)

# 1 — collector liveness
try:
    h = get(f"{COLLECTOR}/health")
    print(f"\n[1] collector /health      200  ok={h['ok']}")
except Exception as e:
    print(f"\n[1] collector /health      FAIL {e}")
    ok = False

# 2 — sensors registered and fresh
try:
    reg = get(f"{COLLECTOR}/sensors")["sensors"]
    print(f"\n[2] sensor registry        {len(reg)} sensor(s)")
    for s in reg:
        age = s["seconds_since_ingest"]
        data_age = s.get("seconds_since_data")
        # Contact alone proves nothing: an ESPHome bridge keeps POSTing empty
        # heartbeat batches while its own device is offline, so ingest age stays
        # near zero for a node delivering no observations at all. Freshness must
        # therefore be judged on the DATA clock.
        contact_ok = age is not None and age < 120 and not s["stale"]
        if data_age is None:
            data_ok = False
            data_note = " (collector reports no data clock — upgrade the collector)"
        else:
            data_ok = not s.get("data_stale", True)
            data_note = ""
        fresh = contact_ok and data_ok
        print(f"      {'OK  ' if fresh else 'BAD '} {s['sensor_id']:8s} "
              f"kind={s['sensor_kind']:12s} seen={s['total_sightings']:6d} "
              f"ingest={age}s ago data={data_age}s ago{data_note}")
        if not fresh:
            ok = False
    if not EXPECTED_SENSORS <= {s["sensor_id"] for s in reg}:
        print(f"      MISSING — expected {EXPECTED_SENSORS}")
        ok = False
except Exception as e:
    print(f"\n[2] sensor registry        FAIL {e}")
    ok = False

# 3 — per-sensor attribution in the DB
try:
    c = sqlite3.connect(DB, uri=True)
    rows = c.execute(
        """select sensor_id, count(*), count(distinct address), max(seen_at)
           from sightings group by sensor_id order by 2 desc"""
    ).fetchall()
    now = time.time()
    print("\n[3] sightings by sensor")
    for sid, n, devs, last in rows:
        print(f"      {sid:10s} {n:6d} sightings  {devs:5d} devices  "
              f"newest {now - last:7.1f}s ago")
    ids = {r[0] for r in rows}
    if not EXPECTED_SENSORS <= ids:
        print(f"      MISSING attribution for {EXPECTED_SENSORS - ids}")
        ok = False
    if "g9-local" in ids:
        print("      (g9-local = preserved pre-distribution history)")

    # 4 — presence_log is the radar's data source
    total, newest = c.execute(
        "select count(*), max(last_seen) from presence_log"
    ).fetchone()
    age = now - newest
    good = age < 300
    print(f"\n[4] presence_log (radar)   {total} devices, newest {age:.1f}s ago "
          f"{'OK' if good else 'STALE'}")
    if not good:
        ok = False
except Exception as e:
    print(f"\n[3/4] database checks      FAIL {e}")
    ok = False

# 5 — every dashboard endpoint
print("\n[5] dashboard endpoints")
for path in ["/", "/radar", "/api/health", "/api/sensors", "/api/summary",
             "/api/devices", "/api/events", "/api/timeline",
             "/api/radar?window=900"]:
    r = subprocess.run(
        ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-m", "10",
         f"{DASH}{path}"],
        capture_output=True, text=True,
    )
    code = r.stdout.strip()
    good = code == "200"
    print(f"      {'OK  ' if good else 'BAD '} {path:28s} {code}")
    if not good:
        ok = False

# 6 — multi-sensor aggregation on the dashboard
try:
    hh = get(f"{DASH}/api/health")
    print(f"\n[6] aggregated verdict     {hh.get('verdict')} — {hh.get('verdict_note')}")
    print(f"      mode={hh.get('mode')} sensors={hh.get('sensor_count')}")
    if hh.get("mode") != "distributed" or (hh.get("sensor_count") or 0) < 2:
        print("      NOT in multi-sensor distributed mode")
        ok = False
except Exception as e:
    print(f"\n[6] aggregated verdict     FAIL {e}")
    ok = False

print("\n" + "=" * 64)
print(" RESULT:", "ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED")
print("=" * 64)
raise SystemExit(0 if ok else 1)
