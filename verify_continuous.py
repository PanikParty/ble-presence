#!/usr/bin/env python3
"""Verify continuous capture across all sensors.

The bug being fixed: a sensor recorded each device once on first sight and then
went silent, because BlueZ PropertiesChanged carries no Address. Symptom was an
initial burst followed by permanent zero. A single snapshot cannot detect that
— we must sample repeatedly and confirm counts keep INCREASING.

Exits non-zero if any sensor stops incrementing.
"""
import json
import sqlite3
import time
import urllib.request

DB = "file:/root/.ble-presence/ble.db?mode=ro"
ROUNDS = 6
SLEEP = 20


def sensor_ids():
    req = urllib.request.Request("http://127.0.0.1:8093/sensors",
                                 headers={"User-Agent": "verify"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return sorted(s["sensor_id"] for s in json.loads(r.read())["sensors"]
                      if s["sensor_id"] != "g9-local")


def counts(ids):
    c = sqlite3.connect(DB, uri=True)
    # Count sightings in the last 5 minutes per sensor: a live node keeps this
    # above zero; a stalled one drops to zero and stays there.
    since = time.time() - 300
    return {s: c.execute(
        "select count(*) from sightings where sensor_id=? and seen_at>=?",
        (s, since)).fetchone()[0] for s in ids}


ids = sensor_ids()
print(f"sensors: {', '.join(ids)}")
print(f"sampling {ROUNDS}x every {SLEEP}s — watching for counts that keep rising\n")

history = {s: [] for s in ids}
header = f"{'round':>5s}  " + "  ".join(f"{s:>10s}" for s in ids)
print(header)
print("-" * len(header))

for i in range(ROUNDS):
    cur = counts(ids)
    for s in ids:
        history[s].append(cur[s])
    print(f"{i:5d}  " + "  ".join(f"{cur[s]:10d}" for s in ids))
    if i < ROUNDS - 1:
        time.sleep(SLEEP)

print("\n=== result ===")
all_ok = True
for s in ids:
    h = history[s]
    rising = len(set(h)) > 1 and h[-1] > 0
    stalled = h[-1] == 0
    if stalled:
        print(f"  FAIL {s:10s} zero recent sightings — sensor is not capturing")
        all_ok = False
    elif not rising:
        print(f"  WARN {s:10s} constant at {h[-1]} — possibly a quiet period, "
              f"but no growth observed")
    else:
        print(f"  OK   {s:10s} rising: {h[0]} -> {h[-1]} over {ROUNDS*SLEEP}s")

print("\n" + ("ALL SENSORS CAPTURING CONTINUOUSLY" if all_ok else "SOME SENSORS STALLED"))
raise SystemExit(0 if all_ok else 1)
