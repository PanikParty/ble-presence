#!/usr/bin/env python3
"""Audit one room's motion history over a time window — the overnight null test.

The useful question after a night is not "was the sensor up" but "did any room
report presence while nobody was there". This walks the mmWave transition log for
a window and prints, per room, the occupied share and every interval it saw, so a
single false trigger is visible instead of averaged away.

  python3 motion_audit.py                              # last 60 min, all rooms
  python3 motion_audit.py --at 03:00 --minutes 60       # today 03:00-04:00
  python3 motion_audit.py --start "2026-12-07 03:00" --end "2026-12-07 04:00"
  python3 motion_audit.py --at 03:00 --expect-quiet office,shed

Exit code is 1 when a room listed in --expect-quiet reported presence, so the run
can be cron'd or chained without reading the output.

A transition already open at the window start counts from the window start: the
store holds transitions, not per-second samples, so the state in effect when the
window opened is fetched separately. Without that, a room occupied before the
window would read as empty.
"""
import argparse
import sqlite3
import sys
import time
from datetime import datetime, timedelta

DB = "file:/root/.ble-presence/ble.db?mode=ro"
ENTITIES = ("mmwave", "pir", "occupancy")


def parse_when(text):
    for fmt in ("%Y-%m-%d %H:%M", "%H:%M", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(text, fmt)
            if fmt == "%H:%M":
                today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                dt = today + timedelta(hours=dt.hour, minutes=dt.minute)
            return dt.timestamp()
        except ValueError:
            continue
    raise SystemExit(f"cannot parse time {text!r} (try '03:00' or '2026-12-07 03:00')")


def window(args):
    if args.start or args.end:
        if not (args.start and args.end):
            raise SystemExit("--start and --end must be given together")
        start, end = parse_when(args.start), parse_when(args.end)
    elif args.at:
        start = parse_when(args.at)
        end = start + args.minutes * 60
    else:
        end = time.time()
        start = end - args.minutes * 60
    if end <= start:
        raise SystemExit("window end must be after start")
    return start, end


def room_label(sensor_id):
    return sensor_id[4:] if sensor_id.startswith("ep1-") else sensor_id


def intervals(cur, sensor_id, start, end):
    """Presence intervals from the mmWave transition log, clipped to the window."""
    row = cur.execute(
        """select state from motion_events
           where sensor_id=? and entity='mmwave' and observed_at < ?
           order by observed_at desc limit 1""",
        (sensor_id, start),
    ).fetchone()
    state = int(row[0]) if row else 0
    cursor = start
    out = []
    for tr in cur.execute(
        """select state, observed_at from motion_events
           where sensor_id=? and entity='mmwave' and observed_at >= ? and observed_at <= ?
           order by observed_at""",
        (sensor_id, start, end),
    ):
        t = float(tr["observed_at"])
        if state == 1 and t > cursor:
            out.append((cursor, t))
        cursor = t
        state = int(tr["state"])
    if state == 1 and end > cursor:
        out.append((cursor, end))
    return out


def merge_episodes(ivs, gap):
    """Join intervals separated by less than `gap` seconds.

    A person walking around a room drops in and out of radar detection tens of
    times an hour (234 intervals in one busy hour is normal), which is unreadable
    and says nothing about whether the room was used. Episodes are for reading;
    occupied seconds stay raw so no time is invented.
    """
    out = []
    for a, b in ivs:
        if out and a - out[-1][1] <= gap:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def hms(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def dur(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def main():
    ap = argparse.ArgumentParser(description="Per-room motion audit over a window")
    ap.add_argument("--start", help="window start, local time")
    ap.add_argument("--end", help="window end, local time")
    ap.add_argument("--at", help="start of the window, e.g. 03:00 (today)")
    ap.add_argument("--minutes", type=float, default=60.0, help="window length (default 60)")
    ap.add_argument("--rooms", help="comma-separated room names to include")
    ap.add_argument("--expect-quiet", help="comma-separated rooms that must show NO presence")
    ap.add_argument("--max-interval", type=float, default=0.0,
                    help="fail if any single presence interval exceeds this many seconds")
    ap.add_argument("--merge", type=float, default=120.0,
                    help="join presence intervals closer than this many seconds when "
                         "reporting episodes (does not change occupied time); 0 disables")
    args = ap.parse_args()

    start, end = window(args)
    want = {r.strip().lower() for r in args.rooms.split(",")} if args.rooms else None
    quiet = {r.strip().lower() for r in args.expect_quiet.split(",")} if args.expect_quiet else set()

    conn = sqlite3.connect(DB, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    rooms = [r[0] for r in cur.execute(
        "select distinct sensor_id from motion_events order by sensor_id")]
    rooms += [r[0] for r in cur.execute(
        "select sensor_id from sensors where sensor_id like 'ep1-%' order by 1")
        if r[0] not in rooms]
    if want:
        rooms = [s for s in rooms if room_label(s).lower() in want]

    span = end - start
    # A quiet room sends NO events at all — that is the design. So "no motion"
    # only means something if the bridge was demonstrably alive ACROSS the window:
    # BLE sightings keep flowing over the same connection even when the radar and
    # PIR see nothing. last_data_at alone is not enough — it is a single latest
    # stamp, so an old window passes any "is it fresh now" test. Count sightings
    # inside the window instead; without this a dead bridge reports a perfect night.
    LIVE_SLACK = 900.0
    live_counts = {
        sid: cur.execute(
            """select count(*) from sightings
               where sensor_id=? and seen_at >= ? and seen_at <= ?""",
            (sid, start - LIVE_SLACK, end + LIVE_SLACK),
        ).fetchone()[0]
        for sid in rooms
    }
    # Motion capture is newer than BLE capture. An audit of a window that predates
    # the first motion event for that room proves nothing either — the sensor was
    # alive but nobody was writing down what it saw.
    motion_since = {
        sid: cur.execute(
            "select min(observed_at) from motion_events where sensor_id=?", (sid,)
        ).fetchone()[0]
        for sid in rooms
    }

    print("=" * 100)
    print(f" MOTION AUDIT  {datetime.fromtimestamp(start):%Y-%m-%d %H:%M} → "
          f"{datetime.fromtimestamp(end):%H:%M}  ({dur(span)})")
    print("=" * 100)
    print(f" {'room':<13}{'occ%':>6} {'occupied':>10} {'longest':>9} {'eps':>5} "
          f"{'ble':>7}  {'mmWave':>7}{'PIR':>5}{'occ':>5}  episodes")

    failures = []
    for sid in rooms:
        label = room_label(sid)
        ivs = intervals(cur, sid, start, end)
        occupied = sum(b - a for a, b in ivs)
        eps = merge_episodes(ivs, args.merge) if args.merge > 0 else ivs
        longest = max((b - a for a, b in eps), default=0)
        live = live_counts.get(sid, 0) > 0
        instrumented = motion_since.get(sid) is not None and end >= motion_since[sid]
        if not live:
            ble_cell = "NO DATA"
        elif not instrumented:
            ble_cell = "NOT YET"
        else:
            ble_cell = "ok"
        counts = {}
        for ent in ENTITIES:
            counts[ent] = cur.execute(
                """select count(*) from motion_events
                   where sensor_id=? and entity=? and observed_at >= ? and observed_at <= ?""",
                (sid, ent, start, end),
            ).fetchone()[0]
        pct = 100.0 * occupied / span if span else 0.0
        if eps:
            shown = ", ".join(f"{hms(a)}→{hms(b)} ({dur(b - a)})" for a, b in eps[:4])
            if len(eps) > 4:
                shown += f", +{len(eps) - 4} more"
        else:
            shown = "none"
        print(f" {label:<13}{pct:>6.1f} {dur(occupied):>10} {dur(longest):>9} {len(eps):>5} "
              f"{ble_cell:>7}  {counts['mmwave']:>7}{counts['pir']:>5}{counts['occupancy']:>5}  {shown}")
        if not live:
            failures.append(("NO DATA", label, occupied, eps, longest))
            continue
        if not instrumented:
            failures.append(("NOT YET", label, occupied, eps, longest))
            continue
        if label.lower() in quiet and ivs:
            failures.append(("MOTION", label, occupied, eps, longest))
        if args.max_interval and any(b - a > args.max_interval for a, b in eps):
            failures.append(("LONG", label, occupied, eps, longest))

    conn.close()

    print()
    if quiet:
        noise = [f for f in failures if f[0] == "MOTION"]
        dead = [f for f in failures if f[0] in ("NO DATA", "NOT YET")]
        long = [f for f in failures if f[0] == "LONG"]
        if failures:
            print("RESULT: FAIL")
            for kind, label, occupied, eps, longest in dead:
                msg = ("no observations for the window — no motion proves nothing, "
                       "the bridge was not delivering" if kind == "NO DATA"
                       else "motion capture did not exist yet when this window ran")
                print(f"  {kind:<8} {label}: {msg}")
            for kind, label, occupied, eps, longest in noise:
                print(f"  MOTION   {label}: {dur(occupied)} occupied, longest episode "
                      f"{dur(longest)}, {len(eps)} episode(s), "
                      f"first at {hms(eps[0][0]) if eps else '—'}")
            for kind, label, occupied, eps, longest in long:
                print(f"  TOO LONG {label}: episode of {dur(longest)} exceeds the limit")
            print()
            print("Before calling it a false trigger, check the room: 24 GHz radar")
            print("answers to fans, curtains, HVAC and pets, and a persistently")
            print("occupied room may just be the firmware latch (occupancy off")
            print("latency) re-arming rather than a real visit. A single blip of a")
            print("few seconds is a different finding from a 40-minute episode.")
        else:
            print(f"RESULT: PASS — {', '.join(sorted(quiet))} showed no presence in this window")
        return 1 if failures else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
