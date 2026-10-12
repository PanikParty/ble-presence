#!/usr/bin/env python3
"""Do the sensors hear the same devices, or different ones?

Raw ads/min answers "how much traffic does this node hear". For a presence
network the more important question is "does adding a node tell me anything
new" — i.e. device-level overlap between nodes.

If overlap is high, more nodes add redundancy. If low, each node genuinely
extends coverage.
"""
import sqlite3
import time

c = sqlite3.connect("file:/root/.ble-presence/ble.db?mode=ro", uri=True)
now = time.time()
WINDOW_H = 48
since = now - WINDOW_H * 3600

sensors = [r[0] for r in c.execute(
    "select distinct sensor_id from sightings where sensor_id != 'g9-local' "
    "order by sensor_id")]

if len(sensors) < 2:
    print("need at least 2 sensors with data"); raise SystemExit(0)

# Devices seen by each sensor in the window
seen = {}
for s in sensors:
    rows = c.execute(
        "select distinct address from sightings where sensor_id=? and seen_at>=?",
        (s, since)).fetchall()
    seen[s] = {r[0] for r in rows}

print("=" * 72)
print(f" NODE OVERLAP — devices seen in the last {WINDOW_H}h")
print("=" * 72)
for s in sensors:
    print(f"  {s:12s} {len(seen[s]):6,d} devices")

print("\n--- pairwise overlap ---")
print(f"{'pair':26s} {'shared':>8s} {'only A':>8s} {'only B':>8s} {'Jaccard':>9s}")
print("-" * 72)
import itertools
for a, b in itertools.combinations(sensors, 2):
    A, B = seen[a], seen[b]
    shared = len(A & B)
    union = len(A | B)
    jac = shared / union if union else 0
    print(f"{a+' vs '+b:26s} {shared:8,d} {len(A-B):8,d} {len(B-A):8,d} {jac:9.3f}")

# Union vs best single node: what does the network gain over one sensor?
best = max(seen.values(), key=len)
union_all = set().union(*seen.values())
best_name = max(seen, key=lambda k: len(seen[k]))
print(f"\n--- coverage gain ---")
print(f"  best single node ({best_name}): {len(best):,d} devices")
print(f"  union of all nodes:            {len(union_all):,d} devices")
if len(best):
    print(f"  gain from the network:         "
          f"{len(union_all) - len(best):,d} devices "
          f"({100.0*(len(union_all)-len(best))/len(best):.1f}% more)")

print("\n" + "=" * 72)
print(" READING THIS")
print("=" * 72)
print("  high Jaccard  -> nodes are redundant, more nodes add little")
print("  low Jaccard   -> nodes see different devices, network adds coverage")
print("  'only A/B'    -> devices only that node can hear. If large on both")
print("                   sides, keep both nodes; each is doing real work.")
