#!/usr/bin/env python3
"""Calibrate an EP1's mmWave against a quiet house, and record what it was.

The rule this tool enforces came out of getting it wrong by hand: sensitivity can
be tuned down to silence a phantom, but a distance sweep must never be applied
automatically, because lower distance is the *restrictive* direction — "pick the
highest passing step" silently sets 50 cm and blinds the sensor.

Run it while nobody is home. "Occupied 85 %" at 14:00 means nothing; the same
number at 04:30 is either a phantom or a burglar.

  # what is set right now, saved as the comparison baseline
  ep1_calibrate.py --dump

  # ladder a room, applying the highest value that keeps it quiet
  ep1_calibrate.py --room office --steps 9,7,5,4 --dwell 60

  # localise a trigger; READ ONLY - restores max distance whatever happens
  ep1_calibrate.py --room garage --field distance --steps 315,200,100,50

  # how each room looks now, against the recorded baseline
  ep1_calibrate.py --compare

Needs the bridge's venv (aioesphomeapi):
  /opt/ble-presence/esphome_bridge/.venv/bin/python ep1_calibrate.py ...
"""
import argparse
import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path

from aioesphomeapi import APIClient

ROOMS = {
    "office": "everything-presence-one-20f218.local",
    "livingroom": "everything-presence-one-2076e0.local",
    "shed": "everything-presence-one-d72734.local",
    "laundryroom": "everything-presence-one-d7231c.local",
    "garage": "everything-presence-one-d72434.local",
}
BASELINE = Path("/root/.ble-presence/ep1_baseline.json")
DB = "/root/.ble-presence/ble.db"
MAX_DISTANCE = 315.0          # EP1 default; a sweep always returns here


async def connect(room):
    cli = APIClient(ROOMS[room], 6053, "")
    await cli.connect(login=True)
    ents, _ = await cli.list_entities_services()
    keys = {getattr(e, "object_id", ""): e.key for e in ents}
    state = {}
    cli.subscribe_states(lambda s: state.__setitem__(s.key, getattr(s, "state", None)))
    await asyncio.sleep(2.0)
    return cli, keys, state


async def duty(cli, mm_key, seconds):
    """Time-weighted fraction of the window mmWave spent on."""
    trace, t0 = [], time.time()
    cli.subscribe_states(
        lambda s: trace.append((time.time() - t0, getattr(s, "state", None)))
        if s.key == mm_key else None
    )
    await asyncio.sleep(seconds)
    if not trace:
        return None
    spans, prev, prev_t = 0.0, trace[0][1], trace[0][0]
    for t in trace[1:]:
        if prev:
            spans += t[0] - prev_t
        prev, prev_t = t[1], t[0]
    if prev:
        spans += seconds - prev_t
    return 100.0 * spans / seconds


async def dump():
    out = {}
    for room in ROOMS:
        cli, keys, st = await connect(room)
        out[room] = {
            "sensitivity": st.get(keys.get("mmwave_sensitivity")),
            "max_distance": st.get(keys.get("mmwave_distance")),
            "mmwave_off_latency": st.get(keys.get("mmwave_off_latency")),
            "occupancy_off_latency": st.get(keys.get("occupancy_off_latency")),
        }
        print(f"  {room:12s} " + "  ".join(f"{k}={v}" for k, v in out[room].items()))
        cli.disconnect()
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    BASELINE.write_text(json.dumps(
        {"captured_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "rooms": out}, indent=2))
    print(f"\n  baseline written to {BASELINE}")


async def ladder(room, field, steps, dwell, target, apply_value):
    cli, keys, st = await connect(room)
    ent, mm = keys["mmwave_distance" if field == "distance" else "mmwave_sensitivity"], keys["mmwave"]
    original = st.get(ent)
    print(f"--- {room}: {field} currently {original}")

    results = []
    try:
        for s in steps:
            cli.number_command(ent, float(s))
            await asyncio.sleep(1.5)
            d = await duty(cli, mm, dwell)
            results.append((s, d))
            print(f"    {field}={s:>6.0f}  duty={('%.0f%%' % d) if d is not None else '—':>5}")
    finally:
        if field == "distance":
            # Never leave a restrictive distance behind, whatever happened above.
            cli.number_command(ent, MAX_DISTANCE)
            print(f"  distance restored to {MAX_DISTANCE:.0f} cm (sweeps are read-only)")
        else:
            good = [s for s, d in results if d is not None and d <= target]
            chosen = max(good) if good else None
            if chosen is None:
                worst = min((r for r in results if r[1] is not None), key=lambda r: r[1], default=None)
                print("  no step met the target — the trigger is too strong to tune away.")
                print("  That is a physical fix: find what is within a metre of the unit,")
                print("  and check whether it shares a mount with something that vibrates.")
                cli.number_command(ent, original if original is not None else 7.0)
                print(f"  restored original sensitivity={original}")
            else:
                cli.number_command(ent, float(chosen))
                await asyncio.sleep(1.5)
                print(f"  -> applied sensitivity={chosen:.0f} (highest value that stayed quiet)")
        await asyncio.sleep(1.0)
        print(f"  verified: {field}={st.get(ent)}")
        cli.disconnect()


def compare(hours):
    base = json.loads(BASELINE.read_text()) if BASELINE.exists() else {"rooms": {}}
    print(f"  baseline captured {base.get('captured_at', 'never')}")
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
    cur = conn.cursor()
    end = time.time()
    start = end - hours * 3600
    print(f"\n  {'room':<13}{'occ%':>7}  {'sens at capture':>16}  occupied")
    for room in ROOMS:
        sid = f"ep1-{room}"
        rows = cur.execute(
            "select state, observed_at from motion_events where sensor_id=? and entity='mmwave'"
            " and observed_at <= ? order by observed_at", (sid, end)).fetchall()
        on_at, occupied = None, 0.0
        for state, ts in rows:
            if ts < start:
                on_at = ts if state else None
                continue
            if state and on_at is None:
                on_at = ts
            elif not state and on_at is not None:
                occupied += ts - on_at
                on_at = None
        if on_at is not None:
            occupied += end - on_at
        pct = 100.0 * occupied / (end - start) if end > start else 0
        sens = (base.get("rooms", {}).get(room) or {}).get("sensitivity", "—")
        print(f"  {room:<13}{pct:>7.1f}  {str(sens):>16}  {int(occupied // 60)}m{int(occupied % 60):02d}s")
    conn.close()


def main():
    ap = argparse.ArgumentParser(description="EP1 mmWave calibration and baseline")
    ap.add_argument("--dump", action="store_true", help="record current settings as the baseline")
    ap.add_argument("--compare", action="store_true", help="audit all rooms against the baseline")
    ap.add_argument("--hours", type=float, default=3.0, help="window for --compare")
    ap.add_argument("--room", choices=sorted(ROOMS))
    ap.add_argument("--field", choices=("sensitivity", "distance"), default="sensitivity")
    ap.add_argument("--steps", help="comma-separated values, high to low")
    ap.add_argument("--dwell", type=float, default=60.0, help="seconds per step")
    ap.add_argument("--target", type=float, default=5.0, help="%% duty accepted as quiet")
    args = ap.parse_args()

    if args.dump:
        asyncio.run(dump())
    elif args.compare:
        compare(args.hours)
    elif args.room and args.steps:
        steps = [float(x) for x in args.steps.split(",")]
        asyncio.run(ladder(args.room, args.field, steps, args.dwell, args.target, True))
    else:
        ap.print_help()
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
