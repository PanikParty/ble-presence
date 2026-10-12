#!/usr/bin/env python3
"""Compare real capture rate across all deployed sensors.

Uses the collector's actual accumulated data rather than short test windows.
Reports ads/min and device diversity per sensor, plus a head-to-head covering
only the period when all sensors were running.
"""
import sqlite3
import time

DB = "file:/root/.ble-presence/ble.db?mode=ro"
c = sqlite3.connect(DB, uri=True)


def rate(n, span_s):
    return round(n / (span_s / 60.0), 2) if span_s > 0 else None


print("=" * 74)
print(" SENSOR CAPTURE COMPARISON (real accumulated data)")
print("=" * 74)

rows = c.execute("""
    select sensor_id, count(*), count(distinct address),
           min(seen_at), max(seen_at),
           avg(rssi), max(rssi)
    from sightings
    where sensor_id != 'g9-local'
    group by sensor_id
    order by count(*) desc
""").fetchall()

now = time.time()
print(f"\n{'sensor':12s} {'sightings':>10s} {'devices':>8s} {'span(h)':>8s} "
      f"{'ads/min':>8s} {'avgRSSI':>8s} {'bestRSSI':>9s}")
print("-" * 74)
for sid, n, devs, first, last, avg_rssi, best in rows:
    span = last - first
    print(f"{sid:12s} {n:10,d} {devs:8,d} {span/3600:8.1f} "
          f"{rate(n, span):8.2f} {avg_rssi:8.1f} {best:9d}")

# Overlapping window: only count time when every sensor was alive.
sens = [r[0] for r in rows]
if len(sens) > 1:
    starts = {r[0]: r[3] for r in rows}
    overlap_start = max(starts.values())
    print(f"\n{'=' * 74}")
    print(" HEAD-TO-HEAD — common window only (all sensors running)")
    print("=" * 74)
    print(f" window starts {time.strftime('%Y-%m-%d %H:%M', time.localtime(overlap_start))}"
          f"  ({round((now - overlap_start)/3600, 2)}h ago)")
    print(f"\n{'sensor':12s} {'sightings':>10s} {'devices':>8s} {'ads/min':>9s} {'share':>7s}")
    print("-" * 74)
    tot = 0
    ov = []
    for sid, *_ in rows:
        n, devs, last = c.execute(
            "select count(*), count(distinct address), max(seen_at) from sightings "
            "where sensor_id=? and seen_at>=?", (sid, overlap_start)).fetchone()
        ov.append((sid, n or 0, devs or 0, last))
        tot += n or 0
    # Only report sensors that actually have data in the common window.
    # A sensor deployed seconds ago has none, and dividing by a near-zero
    # span produced absurd rates (90 ads/min from 25 samples).
    live = [o for o in ov if o[3] is not None and o[1] > 0]
    if not live:
        print("  (no sensor has data in the common window yet — deploy")
        print("   order determines the window; re-run once all have reported.)")
        print("\n  Falling back to each sensor's own full span (see table above).")
    for sid, n, devs, last in sorted(live, key=lambda x: -x[1]):
        span = last - overlap_start
        if span < 120:
            print(f"{sid:12s} {n:10,d} {devs:8,d} {'too new':>9s} "
                  f"{(100.0*n/tot if tot else 0):6.1f}%")
            continue
        print(f"{sid:12s} {n:10,d} {devs:8,d} {rate(n, span):9.2f} "
              f"{(100.0*n/tot if tot else 0):6.1f}%")

print("\n" + "=" * 74)
print(" INTERPRETATION")
print("=" * 74)
print(" ads/min is the headline metric: it measures how much of the")
print(" advertising traffic in range each node actually hears.")
print(" 'share' shows who is contributing most in the common window.")
print(" A node with high ads/min but low device count is hearing the same")
print(" devices repeatedly; high device count means broader reach.")
