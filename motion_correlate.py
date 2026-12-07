#!/usr/bin/env python3
"""Correlate UniFi Protect camera detections with one EP1 room's radar.

The shed has two independent witnesses: the G4 Instant looking at it from
outside, and the EP1's 24 GHz radar inside. Neither is ground truth on its own —
the camera sees someone walk past without entering, the radar sees someone inside
the camera's blind spot — so the useful output is the *pairs* plus both kinds of
mismatch, not a single score.

  python3 motion_correlate.py --room laundryroom --camera "Laundry Room" --hours 6
  python3 motion_correlate.py --room shed --camera "Shed View" --start "2026-12-06 02:00" --end "2026-12-06 05:00"

Protect's public integration API has no event stream, so this uses the private
session API (same as /root/unifi-protect-alerts). The console answers at
192.168.2.177; the client's compiled-in 192.168.2.179 is a stale address, hence
--base.

Matching rule: a camera detection and a radar episode correspond when the episode
overlaps [detection - pre, detection + post] (default ±180 s). The lag reported is
episode_start - detection_start, so for an outdoor camera aimed at a door the
expected sign is POSITIVE (you are seen first, then the radar picks you up inside).
"""
import argparse
import datetime
import importlib.util
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# The dashboard's and dashboard-adjacent helpers live in the same repo.
_spec = importlib.util.spec_from_file_location("motion_audit", ROOT / "motion_audit.py")
ma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ma)

DETECTION_TYPES = {"motion", "smartDetectZone", "smartDetectLine", "smartDetectLoiterZone"}
DEFAULT_MAP = {
    "laundryroom": "Laundry Room",
    "garage": "Garage",
    "shed": "Shed View",
    "office": "FrontDo",
}


def protect_client(protect_dir, base):
    sys.path.insert(0, protect_dir)
    import protect_client as pc
    user, password = pc.load_credentials()
    return pc.SessionClient(user, password, base=base)


def camera_id_by_name(client, name, protect_dir):
    cfg = Path(protect_dir) / "config.json"
    if cfg.exists():
        names = json.loads(cfg.read_text()).get("camera_names", {})
        for cid, cname in names.items():
            if cname.lower() == name.lower():
                return cid
    boot = client.bootstrap()
    for c in boot.get("cameras", []):
        if (c.get("name") or "").lower() == name.lower():
            return c["id"]
    raise SystemExit(f"camera {name!r} not found")


def fetch_events(client, camera_id, start, end, chunk_hours=6):
    """Page the private events API in windows; it rejects a bare limit+start."""
    out = []
    step = chunk_hours * 3600 * 1000
    t = int(start * 1000)
    stop = int(end * 1000)
    while t < stop:
        e = min(t + step, stop)
        try:
            batch = client._request(f"/events?start={t}&end={e}") or []
        except Exception as exc:            # one bad window must not lose the rest
            print(f"  ! events {t}..{e} failed: {exc}", file=sys.stderr)
            batch = []
        out += [x for x in batch if x.get("camera") == camera_id]
        t = e
    return out


def dedupe(dets, gap=15.0):
    """motion and smartDetectZone fire for the same walk-past; keep the smartest."""
    dets = sorted(dets, key=lambda d: d["t"])
    out = []
    for d in dets:
        if out and d["t"] - out[-1]["t"] <= gap:
            if len(d["types"]) > len(out[-1]["types"]):
                out[-1] = d
            continue
        out.append(d)
    return out


def main():
    ap = argparse.ArgumentParser(description="Camera detections vs EP1 radar for one room")
    ap.add_argument("--room", required=True, help="room name, e.g. shed / laundryroom / garage")
    ap.add_argument("--camera", help="UniFi camera name (default: mapped from the room)")
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--hours", type=float, default=6.0)
    ap.add_argument("--pre", type=float, default=180.0, help="seconds before a detection an episode may start")
    ap.add_argument("--post", type=float, default=180.0, help="seconds after a detection an episode may start")
    ap.add_argument("--protect-dir", default="/root/unifi-protect-alerts")
    ap.add_argument("--base", default="https://192.168.2.177")
    ap.add_argument("--db", default="/root/.ble-presence/ble.db")
    args = ap.parse_args()

    room = args.room.lower()
    camera = args.camera or DEFAULT_MAP.get(room)
    if not camera:
        raise SystemExit(f"no default camera for room {room!r}; pass --camera")

    if args.start and args.end:
        start = ma.parse_when(args.start)
        end = ma.parse_when(args.end)
    else:
        end = time.time()
        start = end - args.hours * 3600

    client = protect_client(args.protect_dir, args.base)
    cam_id = camera_id_by_name(client, camera, args.protect_dir)
    raw = fetch_events(client, cam_id, start, end)
    dets = dedupe([
        {"t": e["start"] / 1000.0, "type": e.get("type"), "types": e.get("smartDetectTypes") or [],
         "score": e.get("score")}
        for e in raw if e.get("type") in DETECTION_TYPES and e.get("start")
    ])

    # Same read-only view the dashboard uses.
    import sqlite3
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    sensor_id = f"ep1-{room}" if not room.startswith("ep1-") else room
    hits = ma.intervals(cur, sensor_id, start, end)
    eps = ma.merge_episodes(hits, 120)
    have_motion = cur.execute(
        "select min(observed_at) from motion_events where sensor_id=?", (sensor_id,)
    ).fetchone()[0]
    ble = cur.execute(
        "select count(*) from sightings where sensor_id=? and seen_at between ? and ?",
        (sensor_id, start - 900, end + 900),
    ).fetchone()[0]
    conn.close()

    print("=" * 96)
    print(f" {room} ↔ {camera}")
    print(f" window {datetime.datetime.fromtimestamp(start):%Y-%m-%d %H:%M} → "
          f"{datetime.datetime.fromtimestamp(end):%H:%M}   radar episodes={len(eps)}   "
          f"camera detections={len(dets)}")
    print("=" * 96)
    if not ble:
        print(" RADAR: no BLE sightings in this window — the EP1 was not delivering. Nothing to correlate.")
        return 2
    if have_motion is None or end < have_motion:
        print(" RADAR: motion capture did not exist for this window (started "
              f"{datetime.datetime.fromtimestamp(have_motion):%Y-%m-%d %H:%M})." if have_motion
              else " RADAR: no motion history at all.")
        return 2

    pairs, cam_only = [], []
    used = set()
    for d in dets:
        lo, hi = d["t"] - args.pre, d["t"] + args.post
        match = None
        for i, (a, b) in enumerate(eps):
            if b >= lo and a <= hi:
                match = (i, a, b)
                break
        if match:
            used.add(match[0])
            pairs.append((d, match))
        else:
            cam_only.append(d)

    print(f"\n {'camera':>8}  {'detection':8}  {'radar episode':28}  {'lag':>7}  score")
    for d, (i, a, b) in pairs:
        lag = a - d["t"]
        print(f" {datetime.datetime.fromtimestamp(d['t']):%H:%M:%S}  "
              f"{(','.join(d['types']) or d['type'])[:8]:8}  "
              f"{ma.hms(a)}→{ma.hms(b)} ({ma.dur(b - a):>6})  {lag:>+6.0f}s  {d['score']}")

    if cam_only:
        print(f"\n camera-only (no radar within {args.pre:.0f}s/{args.post:.0f}s) — "
              f"walked past, outside the radar's view, or radar missed it:")
        for d in cam_only:
            print(f"   {datetime.datetime.fromtimestamp(d['t']):%H:%M:%S} "
                  f"{','.join(d['types']) or d['type']} score={d['score']}")
    lonely = [(a, b) for i, (a, b) in enumerate(eps) if i not in used]
    if lonely:
        print(f"\n radar-only (no camera detection) — inside while unseen, or camera blind spot:")
        for a, b in lonely:
            print(f"   {ma.hms(a)}→{ma.hms(b)} ({ma.dur(b - a)})")

    print()
    if dets:
        print(f"camera detections matched to radar: {len(pairs)}/{len(dets)} "
              f"({100.0 * len(pairs) / len(dets):.0f}%)")
    if eps:
        print(f"radar episodes with a camera detection: {len(used)}/{len(eps)} "
              f"({100.0 * len(used) / len(eps):.0f}%)")
    if pairs:
        lags = sorted(a - d["t"] for d, (_i, a, _b) in pairs)
        print(f"lag (radar start − camera detection): median {lags[len(lags)//2]:+.0f}s, "
              f"range {lags[0]:+.0f}…{lags[-1]:+.0f}s")
        if lags[len(lags) // 2] < -args.pre / 2:
            print("  note: radar leads the camera by a wide margin — the radar may be")
            print("  reacting to something the camera does not classify as a detection")
            print("  (heat, fans, a pet, or a person the model scores as neither).")
    elif not dets:
        print("no camera detections in this window: correlation cannot be tested from "
              "this side. Check the camera's lastMotion and its view before concluding "
              "the radar is wrong.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
