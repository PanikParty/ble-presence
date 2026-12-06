#!/usr/bin/env python3
"""
BLE Presence Dashboard — read-only web UI over /root/.ble-presence/ble.db

Design notes:
  * The SQLite DB is opened READ-ONLY (mode=ro) so this UI can never corrupt
    or lock the live daemon's database.
  * Health comes straight from health.json, so the page itself reports when the
    logger is STALLED or WEDGED rather than silently showing stale data.
  * Sparse history is rendered honestly (real gaps, no interpolation).

Served on 0.0.0.0:8092.
"""
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse

import radar

DB_PATH = Path(os.environ.get("BLE_DB", "/root/.ble-presence/ble.db"))
HEALTH_PATH = Path(os.environ.get("BLE_HEALTH", "/root/.ble-presence/health.json"))
PORT = int(os.environ.get("BLE_DASH_PORT", "8092"))
# The collector owns the sensor registry. Talking to it (rather than reading a
# local file) is what makes the dashboard multi-node without the dashboard
# itself having to reach every host.
COLLECTOR_SENSORS = os.environ.get(
    "BLE_COLLECTOR_SENSORS", "http://127.0.0.1:8093/sensors"
)

app = FastAPI(title="BLE Presence Dashboard")


def db():
    """Read-only connection. Fails loudly rather than silently degrading."""
    uri = f"file:{DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


_DEVICES_HINT = None


def devices_index_hint():
    """`INDEXED BY` the covering index for the /api/devices window scan.

    The planner prefers idx_sightings_addr_time for `GROUP BY address` because
    it avoids a sort — but that index does not cover `rssi`, so every row needs
    a table lookup. Forcing the covering (seen_at, address, rssi) index makes
    the window scan index-only. Measured on a 29M-row copy: 23s cached-layout
    plans vs 0.7-1.4s for the forced covering scan, which is also far less
    sensitive to cache state and page layout.

    Resolved once and cached, but resolved from sqlite_master rather than
    assumed: if the index is absent the hint degrades to "" instead of raising
    "no query solution" and 500-ing the endpoint. The collector's
    ensure_schema() creates it at startup.
    """
    global _DEVICES_HINT
    if _DEVICES_HINT is None:
        try:
            c = db()
            try:
                found = c.execute(
                    "select 1 from sqlite_master where type='index' "
                    "and name='idx_sightings_seen_addr_rssi'"
                ).fetchone()
            finally:
                c.close()
            _DEVICES_HINT = (
                "indexed by idx_sightings_seen_addr_rssi" if found else ""
            )
        except Exception:
            _DEVICES_HINT = ""
    return _DEVICES_HINT


def iso(ts):
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except Exception:
        return None


def since_for(hours: int) -> float:
    """Start timestamp for a window; ``hours=0`` means "all time".

    The All button used to send no hours at all, so every endpoint fell back to
    its 24h default and the button silently showed a day. A window of 0 must mean
    0 — the oldest epoch — not "use the default".
    """
    return 0.0 if hours == 0 else time.time() - hours * 3600


def clean_name(addr, name):
    """Daemon stores unnamed devices as the address with dashes; treat as unnamed."""
    if not name:
        return None
    if name.replace("-", ":").upper() == (addr or "").upper():
        return None
    return name


radar.register(app, lambda: db(), lambda a, n: clean_name(a, n))


def sensor_verdict(s: dict, data_silence_seconds: int = 180, delivering_seconds: int = 60):
    """Derive (verdict, reason) for one registry row.

    Never trust a single field. The bridge's own ``connected`` flag lags a
    vanished device by minutes (a power-cut device sends no FIN, so the socket
    looks alive until a write fails), and if the bridge PROCESS dies its last
    health payload survives forever — claiming connected:true. So the row is
    judged on four independent facts: the adapter's health, the contact clock
    (has the process phoned home at all?), discovery state, and the data clock
    (has anything actually been observed?).

    The data clock wins ties: a node that delivered observations in the last
    ``delivering_seconds`` cannot be STALLED just because one batch happened to
    report ``discovering: false`` mid-reconnect. Without that guard a healthy
    bridge flaps to STALLED for a few seconds every time it reconnects.
    """
    h = s.get("last_health") or {}
    data_age = s.get("seconds_since_data")
    delivering = data_age is not None and data_age < delivering_seconds
    if h.get("wedged"):
        return "WEDGED", "Bluetooth adapter unresponsive; it needs a host-level reset."
    if h.get("connected") is False:
        return "OFFLINE", (
            "Device unreachable. The bridge process is up and still checking in, "
            "but it has no observations to send."
        )
    if s.get("stale"):
        return "STALLED", (
            "No check-in from this sensor's process for over 3 minutes — the bridge "
            "itself may be down. Last health payload is not evidence of current state."
        )
    if h.get("discovering") is False and not delivering:
        return "STALLED", "Discovery is not running on the adapter."
    if h.get("stale") and not delivering:
        return "QUIET", (
            "Connected, but no advertisements within the sensor's own stale threshold."
        )
    if h.get("connected") is True and data_age is not None and data_age > data_silence_seconds:
        return "STALLED", (
            f"Bridge still reports a live link, but nothing has been observed for "
            f"{int(data_age)}s — the device probably dropped without closing the connection."
        )
    if data_age is not None and data_age > 600:
        # Applies to BlueZ sensors too, which report no "connected" field: a long
        # silence is worth flagging, but it is not proof of a fault (g9 is a weak
        # radio that idles for minutes at a time).
        return "QUIET", f"No observations for {int(data_age)}s."
    return "HEALTHY", ""


@app.get("/api/sensors")
def api_sensors():
    """Live multi-sensor registry, aggregated from the collector's /sensors.

    The dashboard is the place a human looks, so it must answer "which nodes are
    alive and how productive is each one?" in one call. Falls back to the local
    health file when the collector is unreachable, so the page still renders
    something truthful rather than erroring.
    """
    try:
        import urllib.request

        req = urllib.request.Request(
            COLLECTOR_SENSORS, headers={"User-Agent": "ble-dash"}, method="GET"
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode() or "{}")
        sensors = data.get("sensors") or []
        for s in sensors:
            verdict, reason = sensor_verdict(s)
            s["verdict"] = verdict
            s["verdict_reason"] = reason
            # Capture rate is the metric that actually separates the nodes —
            # it is what drove the decision to make orin1 primary.
            rate = None
            try:
                total = float(s.get("total_sightings") or 0)
                first = float(s.get("first_seen_at") or 0)
                last = float(s.get("last_seen_at") or 0)
                span = last - first
                if span > 60 and total > 0:
                    rate = round(total / (span / 60.0), 2)
            except Exception:
                pass
            s["sightings_per_min"] = rate
        return JSONResponse({"available": True, "sensors": sensors})
    except Exception as e:
        out = {"available": False, "error": f"collector unreachable: {e}", "sensors": []}
        try:
            h = json.loads(HEALTH_PATH.read_text())
            out["fallback_local"] = {
                "sensor_id": h.get("sensor_id"),
                "discovering": h.get("discovering"),
                "stale": h.get("stale"),
            }
        except Exception:
            pass
        return JSONResponse(out)


@app.get("/api/health")
def api_health():
    """Live daemon state, plus a derived verdict.

    With a distributed deployment there is no single daemon. Prefer the
    collector registry (which knows every sensor) and fall back to the local
    health file only if the collector cannot be reached.
    """
    out: dict = {"available": False}
    try:
        import urllib.request

        req = urllib.request.Request(
            COLLECTOR_SENSORS, headers={"User-Agent": "ble-dash"}, method="GET"
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            reg = json.loads(resp.read().decode() or "{}")
        sensors = reg.get("sensors") or []
        if sensors:
            # "Newest" must mean newest DATA, not newest phone-home. Every live
            # sensor posts frequently, so ranking by ingest time is stable — but a
            # dead EP1 whose bridge still heartbeats would win that race and make
            # the whole panel report "last sighting just now" from a node that is
            # hearing nothing at all.
            newest = max(
                sensors,
                key=lambda s: s.get("last_data_at") or s.get("last_ingest_at") or 0,
            )
            last_data = newest.get("last_data_at") or newest.get("last_seen_at")
            data_age = newest.get("seconds_since_data")
            if data_age is None:
                data_age = newest.get("seconds_since_ingest")
            out.update({
                "available": True,
                "mode": "distributed",
                "updated_at": newest.get("last_ingest_at"),
                "updated_at_iso_local": iso(newest.get("last_ingest_at")),
                "last_sighting_at": last_data,
                "last_sighting_iso": iso(last_data),
                "seconds_since_last_sighting": data_age,
                "stale_after_seconds": newest.get("stale_after_seconds"),
                "adapter": f"{len(sensors)} sensors",
                "sensor_count": len(sensors),
                "sensors": [
                    {
                        "sensor_id": s.get("sensor_id"),
                        "stale": s.get("stale"),
                        "total_sightings": s.get("total_sightings"),
                    }
                    for s in sensors
                ],
            })
            # A disconnected ESPHome bridge is a fault even when its last batch
            # is recent, so the panel verdict must consider liveness, not only
            # data age. "stale" here means the contact clock.
            offline = [
                s["sensor_id"]
                for s in sensors
                if (s.get("last_health") or {}).get("connected") is False
            ]
            not_delivering = [
                s["sensor_id"]
                for s in sensors
                if s.get("stale") or s.get("data_stale")
            ]
            problems = list(dict.fromkeys(offline + not_delivering))
            if not problems:
                out["verdict"] = "HEALTHY"
                out["verdict_note"] = (
                    f"All {len(sensors)} sensors reporting; quiet periods are normal."
                )
            elif len(problems) == len(sensors):
                out["verdict"] = "STALLED"
                out["verdict_note"] = "No sensor is delivering data."
            else:
                out["verdict"] = "DEGRADED"
                out["verdict_note"] = (
                    f"Offline or not delivering data: {', '.join(problems)}. "
                    f"Others are reporting."
                )
            return JSONResponse(out)
    except Exception as e:
        out["collector_error"] = f"{type(e).__name__}: {e}"

    # Fallback: single-host health file (pre-distributed behaviour).
    try:
        h = json.loads(HEALTH_PATH.read_text())
    except Exception as e:
        out["error"] = f"health.json unreadable: {e}"
        return JSONResponse(out)

    out.update(h)
    out["available"] = True
    out["mode"] = "single-host"
    out["last_sighting_iso"] = iso(h.get("last_sighting_at"))
    out["updated_at_iso_local"] = iso(h.get("updated_at"))

    # Derived verdict — the whole point of the health file.
    if h.get("wedged"):
        out["verdict"] = "WEDGED"
        out["verdict_note"] = "Bluetooth adapter unresponsive. Needs host reboot."
    elif not h.get("discovering"):
        out["verdict"] = "STALLED"
        out["verdict_note"] = "Not discovering — discovery re-arm failing."
    elif h.get("stale"):
        out["verdict"] = "STALLED"
        out["verdict_note"] = "No capture within stale threshold — scanner suspect."
    elif (h.get("seconds_since_last_sighting") or 0) < (h.get("stale_after_seconds") or 600):
        out["verdict"] = "HEALTHY"
        out["verdict_note"] = "Scanning; quiet periods are normal."
    else:
        out["verdict"] = "UNKNOWN"
        out["verdict_note"] = ""
    return JSONResponse(out)


@app.get("/api/summary")
def api_summary(hours: int = Query(24, ge=0, le=24 * 90)):
    """Headline counts for the selected window."""
    since = since_for(hours)
    c = db()
    try:
        q = lambda s, *a: c.execute(s, a).fetchone()[0]
        return JSONResponse(
            {
                "window_hours": hours,
                "since_iso": iso(since),
                "sightings": q("select count(*) from sightings where seen_at >= ?", since),
                "events": q("select count(*) from events where occurred_at >= ?", since),
                # Forcing the covering index here is both faster warm (0.37s ->
                # 0.26s) and, more importantly, SEQUENTIAL: the auto plan's
                # ANY(address) skip-scan is random I/O and measured 24.7s on a
                # cold cache, which is what a post-reboot first poll would hit.
                "devices_seen": q(
                    f"select count(distinct address) from sightings "
                    f"{devices_index_hint()} where seen_at >= ?",
                    since,
                ),
                "arrivals": q(
                    # The writer stores 'appeared' (see the last distributed events
                    # on 2026-10-03); 'arrived' never existed, so this read 0 forever.
                    "select count(*) from events where occurred_at >= ? and event_type IN ('appeared','arrived')",
                    since,
                ),
                "departures": q(
                    "select count(*) from events where occurred_at >= ? and event_type='disappeared'",
                    since,
                ),
                # presence_log is the collector's one-row-per-address rollup, so it
                # answers this without scanning sightings. On 29M rows the
                # distinct-over-sightings form costs 0.25s warm / 19s cold for a
                # 5-row difference (295,177 vs 295,182). Keep this the cheap one.
                "devices_total": q("select count(*) from presence_log"),
                "events_total": q("select count(*) from events"),
                "first_sighting_iso": iso(q("select min(seen_at) from sightings")),
                "last_sighting_iso": iso(q("select max(seen_at) from sightings")),
            }
        )
    finally:
        c.close()


@app.get("/api/devices")
def api_devices(hours: int = Query(24, ge=0, le=24 * 90), limit: int = Query(200, ge=1, le=2000)):
    """Per-device rollup in the window. Latest sighting gives rssi + name."""
    since = since_for(hours)
    c = db()
    try:
        rows = c.execute(
            f"""
            select s.address,
                   count(*)              as sightings,
                   min(s.seen_at)        as first_seen,
                   max(s.seen_at)        as last_seen,
                   max(s.rssi)           as best_rssi,
                   avg(s.rssi)           as avg_rssi
            from sightings s {devices_index_hint()}
            where s.seen_at >= ?
            group by s.address
            order by last_seen desc, s.address asc
            limit ?
            """,
            (since, limit),
        ).fetchall()

        # Names in ONE query, not one per row. The previous N+1 issued up to 200
        # separate `order by seen_at desc limit 1` lookups; that measured 0.49s
        # warm but 3.3-16s once the page cache was cold or the file fragmented,
        # because each lookup is a backward index walk. presence_log already
        # holds the collector's per-device name, is address-keyed, and agreed on
        # 200/200 of the rendered names. (Batching the same thing over
        # `sightings` via IN(...) GROUP BY is far worse: 101s.)
        names = {}
        if rows:
            addrs = [r["address"] for r in rows]
            marks = ",".join("?" * len(addrs))
            names = {
                r["address"]: r["device_name"]
                for r in c.execute(
                    f"select address, device_name from presence_log "
                    f"where address in ({marks})",
                    addrs,
                )
            }

        out = []
        for r in rows:
            out.append(
                {
                    "address": r["address"],
                    "name": clean_name(r["address"], names.get(r["address"])),
                    "sightings": r["sightings"],
                    "first_seen_iso": iso(r["first_seen"]),
                    "last_seen_iso": iso(r["last_seen"]),
                    "last_seen_ts": r["last_seen"],
                    "best_rssi": r["best_rssi"],
                    "avg_rssi": round(r["avg_rssi"], 1) if r["avg_rssi"] is not None else None,
                    "minutes_since": round((time.time() - r["last_seen"]) / 60, 1),
                }
            )
        return JSONResponse(out)
    finally:
        c.close()


@app.get("/api/device")
def api_device(
    address: str = Query(..., min_length=1, max_length=64),
    hours: int = Query(24, ge=0, le=24 * 90),
    limit: int = Query(25, ge=1, le=200),
):
    """Drill-in for one device: what EACH receiver recorded, plus the raw rows.

    Readings are deliberately kept per sensor. RSSI is only meaningful inside a
    single receiver — two nodes at different distances report different numbers
    for the same stationary tag — so a blended figure would be an artefact of
    geometry dressed up as signal strength. Counts, first/last, best/avg and the
    latest raw values are therefore reported per sensor, never merged.
    """
    addr = address.strip().upper()
    since = since_for(hours)
    c = db()
    try:
        per = c.execute(
            """select sensor_id,
                      count(*)     as sightings,
                      min(seen_at) as first_seen,
                      max(seen_at) as last_seen,
                      max(rssi)    as best_rssi,
                      min(rssi)    as worst_rssi,
                      avg(rssi)    as avg_rssi
               from sightings
               where address = ? and seen_at >= ?
               group by sensor_id
               order by sightings desc""",
            (addr, since),
        ).fetchall()

        sensors = []
        for r in per:
            last = c.execute(
                """select rssi, seen_at, tx_power, manufacturer_data, service_uuids
                   from sightings
                   where address = ? and sensor_id = ?
                   order by seen_at desc limit 1""",
                (addr, r["sensor_id"]),
            ).fetchone()
            nm = c.execute(
                """select name from sightings
                   where address = ? and sensor_id = ?
                     and name is not null and name != ''
                   order by seen_at desc limit 1""",
                (addr, r["sensor_id"]),
            ).fetchone()
            sensors.append(
                {
                    "sensor_id": r["sensor_id"],
                    "sightings": r["sightings"],
                    "first_seen_iso": iso(r["first_seen"]),
                    "last_seen_iso": iso(r["last_seen"]),
                    "seconds_since": round(time.time() - r["last_seen"], 1),
                    "best_rssi": r["best_rssi"],
                    "worst_rssi": r["worst_rssi"],
                    "avg_rssi": round(r["avg_rssi"], 1) if r["avg_rssi"] is not None else None,
                    "last_rssi": last["rssi"] if last else None,
                    "last_tx_power": last["tx_power"] if last else None,
                    "last_name": clean_name(addr, nm[0] if nm else None),
                    "manufacturer_data": (last["manufacturer_data"] or "") if last else "",
                    "service_uuids": (last["service_uuids"] or "") if last else "",
                }
            )

        recent = []
        for r in c.execute(
            """select sensor_id, rssi, seen_at, received_at, name, tx_power,
                      manufacturer_data, service_uuids
               from sightings
               where address = ? and seen_at >= ?
               order by seen_at desc limit ?""",
            (addr, since, limit),
        ):
            recent.append(
                {
                    "sensor_id": r["sensor_id"],
                    "rssi": r["rssi"],
                    "tx_power": r["tx_power"],
                    "name": clean_name(addr, r["name"]),
                    "seen_at": r["seen_at"],
                    "seen_at_iso": iso(r["seen_at"]),
                    "seconds_since": round(time.time() - r["seen_at"], 1),
                    "received_lag_s": (
                        round(r["received_at"] - r["seen_at"], 1) if r["received_at"] else None
                    ),
                    "manufacturer_data": r["manufacturer_data"] or "",
                    "service_uuids": r["service_uuids"] or "",
                }
            )

        totals = c.execute(
            """select count(*), min(seen_at), max(seen_at)
               from sightings where address = ?""",
            (addr,),
        ).fetchone()

        payload = {
            "address": addr,
            "window_hours": hours,
            "limit": limit,
            "sensors": sensors,
            "recent": recent,
            "totals": {
                "sightings_all_time": totals[0],
                "first_seen_iso": iso(totals[1]),
                "last_seen_iso": iso(totals[2]),
                "sensors_in_window": len(sensors),
                "sightings_in_window": sum(s["sightings"] for s in sensors),
            },
        }
        if not sensors:
            payload.update(
                {"available": False, "error": "no sightings for this device in the window"}
            )
            return JSONResponse(payload, status_code=404)
        payload["available"] = True
        return JSONResponse(payload)
    finally:
        c.close()


_COVERAGE_CACHE: dict[int, tuple[float, dict]] = {}
_COVERAGE_TTL_SECONDS = 30.0


@app.get("/api/sensor-coverage")
def api_sensor_coverage(hours: int = Query(24, ge=0, le=24 * 90)):
    """Per-sensor device counts, and how many of those no other receiver hears.

    "Unique" is the number that says whether a receiver earns its place: a node
    with a meaningful share of unique devices adds coverage, one with zero is
    redundant where it sits. Counts are computed from per-sensor device SETS over
    the selected window, so receivers are never blended into one population.

    Cached briefly per window: a 7d scan takes ~2 s, and the page refreshes every
    60 s from potentially several viewers.
    """
    now = time.time()
    cached = _COVERAGE_CACHE.get(hours)
    if cached and now - cached[0] < _COVERAGE_TTL_SECONDS:
        return JSONResponse(cached[1])

    since = since_for(hours)
    c = db()
    try:
        rows = c.execute(
            """WITH per AS (
                   SELECT address, sensor_id, COUNT(*) AS n
                   FROM sightings WHERE seen_at >= ?
                   GROUP BY address, sensor_id
               ), tot AS (
                   SELECT address, COUNT(*) AS receivers FROM per GROUP BY address
               )
               SELECT p.sensor_id,
                      COUNT(*) AS devices,
                      SUM(CASE WHEN t.receivers = 1 THEN 1 ELSE 0 END) AS unique_devices
               FROM per p JOIN tot t USING (address)
               GROUP BY p.sensor_id""",
            (since,),
        ).fetchall()
        devices_total = c.execute(
            "select count(distinct address) from sightings where seen_at >= ?", (since,)
        ).fetchone()[0]
    finally:
        c.close()

    payload = {
        "available": True,
        "window_hours": hours,
        "devices_total": devices_total,
        "sensors": {
            r["sensor_id"]: {
                "devices": r["devices"],
                "unique_devices": r["unique_devices"],
            }
            for r in rows
        },
    }
    if len(_COVERAGE_CACHE) > 8:
        _COVERAGE_CACHE.clear()
    _COVERAGE_CACHE[hours] = (now, payload)
    return JSONResponse(payload)


@app.get("/api/events")
def api_events(hours: int = Query(24, ge=0, le=24 * 90), limit: int = Query(300, ge=1, le=2000)):
    since = since_for(hours)
    c = db()
    try:
        rows = c.execute(
            """select address, event_type, details, occurred_at
               from events where occurred_at >= ?
               order by occurred_at desc limit ?""",
            (since, limit),
        ).fetchall()
        return JSONResponse(
            [
                {
                    "address": r["address"],
                    "name": clean_name(r["address"], r["details"]),
                    "event_type": r["event_type"],
                    "occurred_at_iso": iso(r["occurred_at"]),
                    "ts": r["occurred_at"],
                }
                for r in rows
            ]
        )
    finally:
        c.close()


@app.get("/api/motion")
def api_motion(hours: int = Query(24, ge=0, le=24 * 90)):
    """Per-room motion/presence history.

    Two answers in one payload: the current state of every room (motion_state)
    and what the selected window contained (edge counts + time occupied). The
    occupied seconds are computed from real transitions including the one that
    was already in effect at the window's start — otherwise a room occupied
    before the window opens would read as empty.
    """
    now = time.time()
    since = since_for(hours)
    c = db()
    try:
        try:
            state_rows = c.execute(
                "select sensor_id, entity, state, since from motion_state"
            ).fetchall()
        except sqlite3.OperationalError as exc:
            # Collector not restarted since the motion tables were added.
            return JSONResponse({"available": False, "rooms": [],
                                 "error": f"motion tables missing: {exc}"})
        try:
            rooms = [r[0] for r in c.execute(
                "select sensor_id from sensors where sensor_id like 'ep1-%' order by 1")]
        except sqlite3.OperationalError:
            rooms = []
        for r in state_rows:
            if r["sensor_id"] not in rooms:
                rooms.append(r["sensor_id"])
        rooms = sorted(set(rooms))

        edge_counts = {}
        for r in c.execute(
            """select sensor_id, entity, count(*) n, max(observed_at) last
               from motion_events where observed_at >= ?
               group by sensor_id, entity""", (since,)
        ):
            edge_counts[(r["sensor_id"], r["entity"])] = (r["n"], r["last"])

        cur = {}
        for r in state_rows:
            cur.setdefault(r["sensor_id"], {})[r["entity"]] = r["state"]
        # "Held" is the room-level signal, not an arbitrary pick among entities.
        # Preference: occupancy, then mmWave, then PIR — except occupancy is only
        # preferred while it has actually been observed changing. On these units
        # the firmware's occupancy flag has never transitioned, and reporting a
        # hold time off a constant would be a number with no meaning.
        def _rank(entity, sid):
            if entity == "occupancy":
                return 0 if edge_counts.get((sid, "occupancy"), (0, None))[0] > 1 else 3
            return {"mmwave": 1, "pir": 2}.get(entity, 4)

        since_of = {}
        for r in state_rows:
            rank = _rank(r["entity"], r["sensor_id"])
            prev = since_of.get(r["sensor_id"])
            if prev is None or rank < prev[0]:
                since_of[r["sensor_id"]] = (rank, r["since"])
        since_of = {k: v[1] for k, v in since_of.items()}

        # Time occupied (mmWave) inside the window, per room.
        occupied = {}
        for sid in rooms:
            row = c.execute(
                """select state from motion_events
                   where sensor_id = ? and entity = 'mmwave' and observed_at < ?
                   order by observed_at desc limit 1""", (sid, since)).fetchone()
            state = int(row["state"]) if row else 0
            cursor = since
            total = 0.0
            for tr in c.execute(
                """select state, observed_at from motion_events
                   where sensor_id = ? and entity = 'mmwave' and observed_at >= ?
                   order by observed_at""", (sid, since)
            ):
                t = min(float(tr["observed_at"]), now)
                if state == 1 and t > cursor:
                    total += t - cursor
                cursor = t
                state = int(tr["state"])
            if state == 1 and now > cursor:
                total += now - cursor
            occupied[sid] = round(total, 1)
    finally:
        c.close()

    window = max(1.0, now - since)
    out = []
    for sid in rooms:
        s = cur.get(sid, {})
        mm_edges, mm_last = edge_counts.get((sid, "mmwave"), (0, None))
        pir_edges, pir_last = edge_counts.get((sid, "pir"), (0, None))
        occ_edges, _occ_last = edge_counts.get((sid, "occupancy"), (0, None))
        last = max([t for t in (mm_last, pir_last) if t], default=None)
        occ = occupied.get(sid, 0.0)
        out.append({
            "sensor_id": sid,
            "room": sid[4:] if sid.startswith("ep1-") else sid,
            "mmwave": s.get("mmwave"),
            "pir": s.get("pir"),
            "occupancy": s.get("occupancy"),
            "since_ts": since_of.get(sid),
            "since_iso": iso(since_of.get(sid)),
            "since_seconds": round(now - since_of[sid], 1) if since_of.get(sid) else None,
            "mmwave_edges": mm_edges,
            "pir_edges": pir_edges,
            "occupancy_edges": occ_edges,
            "last_event_ts": last,
            "last_event_iso": iso(last),
            "occupied_seconds": occ,
            "occupied_pct": round(100.0 * occ / window, 1),
        })
    out.sort(key=lambda r: (r["mmwave"] is not True, -(r["occupied_seconds"] or 0)))
    return JSONResponse({
        "available": True,
        "window_hours": hours,
        "window_seconds": window,
        "rooms": out,
    })


@app.get("/api/timeline")
def api_timeline(hours: int = Query(24, ge=0, le=24 * 90), buckets: int = Query(48, ge=6, le=200)):
    """Sightings per bucket, plus buckets with NO data reported as null so the
    chart shows honest gaps instead of a misleading continuous line."""
    now = time.time()
    c = db()
    try:
        if hours == 0:
            # "All": bucket from the oldest observation rather than from now.
            oldest = c.execute("select min(seen_at) from sightings").fetchone()[0]
            start = float(oldest) if oldest else now - 3600
        else:
            start = now - hours * 3600
        width = max(1.0, (now - start) / buckets)
        rows = c.execute(
            "select seen_at from sightings where seen_at >= ? order by seen_at", (start,)
        ).fetchall()
    finally:
        c.close()

    series = [{"t": start + i * width, "count": 0} for i in range(buckets)]
    for r in rows:
        idx = int((r["seen_at"] - start) / width)
        if 0 <= idx < buckets:
            series[idx]["count"] += 1
    for p in series:
        p["iso"] = iso(p["t"])
    return JSONResponse({"bucket_seconds": width, "series": series})


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BLE Presence — dashboard</title>
<style>
  :root{
    --bg:#0d1117; --panel:#161b22; --panel2:#1c2230; --line:#2a3441;
    --tx:#e6edf3; --dim:#8b98a5; --accent:#4fa3ff;
    --ok:#3fb950; --warn:#d29922; --bad:#f85149; --info:#8b949e;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--tx);
       font:14px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif}
  html{scroll-padding-top:104px}   /* keep sticky header off scrolled-to rows */
  header{position:sticky;top:0;z-index:5;background:rgba(13,17,23,.95);
         backdrop-filter:blur(8px);border-bottom:1px solid var(--line);padding:14px 20px}
  h1{margin:0;font-size:17px;font-weight:650;letter-spacing:.2px}
  h1 span{color:var(--dim);font-weight:400;font-size:13px}
  .wrap{max-width:1180px;margin:0 auto;padding:20px}
  .bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px}
  .seg{display:flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
  .seg button{background:transparent;color:var(--dim);border:0;padding:6px 13px;cursor:pointer;
              font-size:13px;font-family:inherit}
  .seg button:hover{color:var(--tx);background:var(--panel2)}
  .seg button.on{background:var(--accent);color:#04101f;font-weight:650}
  .btn{background:var(--panel);color:var(--tx);border:1px solid var(--line);border-radius:8px;
       padding:6px 13px;cursor:pointer;font-size:13px;font-family:inherit}
  .btn:hover{border-color:var(--accent);color:var(--accent)}
  .verdict{display:flex;align-items:center;gap:9px;padding:11px 15px;border-radius:9px;
           background:var(--panel);border:1px solid var(--line);margin-bottom:18px;flex-wrap:wrap}
  .dot{width:9px;height:9px;border-radius:50%;flex:0 0 auto}
  .dot.ok{background:var(--ok);box-shadow:0 0 8px var(--ok)}
  .dot.warn{background:var(--warn);box-shadow:0 0 8px var(--warn)}
  .dot.bad{background:var(--bad);box-shadow:0 0 8px var(--bad)}
  .dot.info{background:var(--info)}
  .vtext{font-weight:650;letter-spacing:.3px}
  .vnote{color:var(--dim);font-size:13px}
  .stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:18px}
  .stat{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:13px 15px}
  .stat .k{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.7px}
  .stat .v{font-size:23px;font-weight:650;margin-top:3px;font-variant-numeric:tabular-nums}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:11px;
        padding:16px;margin-bottom:18px}
  .card h2{margin:0 0 12px;font-size:13px;text-transform:uppercase;letter-spacing:.8px;color:var(--dim);font-weight:600}
  svg{width:100%;height:190px;display:block}
  .gapnote{color:var(--dim);font-size:12px;margin-top:8px}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{text-align:left;color:var(--dim);font-size:11px;text-transform:uppercase;
     letter-spacing:.6px;padding:7px 9px;border-bottom:1px solid var(--line);font-weight:600}
  td{padding:7px 9px;border-bottom:1px solid #1e252e;font-variant-numeric:tabular-nums}
  tr:last-child td{border-bottom:0}
  tbody tr:hover{background:var(--panel2)}
  th.sortable{cursor:pointer;user-select:none;white-space:nowrap}
  th.sortable:hover{color:var(--tx)}
  th.sortable:focus{outline:2px solid var(--accent);outline-offset:-2px}
  th.sortable .arrow{opacity:.35;font-size:10px;margin-left:3px}
  th.sortable .arrow.on{opacity:1;color:var(--accent)}
  th.sorted{color:var(--tx)}
  .mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
  .nm{font-weight:600}
  .unnamed{color:var(--dim);font-style:italic;font-weight:400}
  .pill{display:inline-block;padding:1px 8px;border-radius:20px;font-size:11px;font-weight:650}
  .pill.arr{background:#12351f;color:var(--ok);border:1px solid #1f6f37}
  .pill.dep{background:#3a1d1d;color:var(--bad);border:1px solid #7d2c26}
  .pill.other{background:#252c38;color:var(--dim);border:1px solid var(--line)}
  .pill.on{background:#12351f;color:var(--ok);border:1px solid #1f6f37}
  .pill.off{background:#1b2027;color:#5d6875;border:1px solid var(--line)}
  .pill.quiet{background:#241f14;color:var(--warn);border:1px solid #5c4a1f}
  .occbar{display:inline-block;width:100%;min-width:90px;height:7px;border-radius:4px;
          background:#1b2027;overflow:hidden;vertical-align:middle}
  .occbar i{display:block;height:100%;background:var(--accent);border-radius:4px}
  .sig{display:inline-flex;gap:2px;align-items:flex-end;height:12px;vertical-align:middle}
  .sig i{width:3px;background:var(--accent);border-radius:1px;opacity:.28}
  .sig i.on{opacity:1}
  .empty{color:var(--dim);padding:22px 4px;text-align:center;font-size:13px}
  tr.rowlink{cursor:pointer}
  tr.rowlink:focus{outline:2px solid var(--accent);outline-offset:-2px}
  tbody tr.sel{background:#1b2430;box-shadow:inset 3px 0 0 var(--accent)}
  .devdetail{margin:0;padding:4px 2px 14px}
  .devdetail h3{margin:0 0 4px;font-size:13px}
  .devdetail h4{margin:14px 0 6px;font-size:11px;text-transform:uppercase;
                letter-spacing:.6px;color:var(--dim)}
  .devsub{color:var(--dim);font-size:12px;margin-bottom:10px}
  .note{color:var(--dim);font-size:12px;margin:8px 0 4px;line-height:1.45}
  .val{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:#b9c4d0}
  .closebtn{float:right;background:transparent;border:1px solid var(--line);color:var(--dim);
            border-radius:6px;padding:3px 8px;font-size:11px;cursor:pointer}
  .closebtn:hover{color:#e6edf5;border-color:#3a4658}
  /* The drill-in expands as a row directly under the clicked device, so it is
     visible where the click happened instead of at the bottom of a 200-row table. */
  tr.detailrow>td{background:#131a22;border-bottom:1px solid var(--line);padding:10px 12px 14px}
  .caret{display:inline-block;width:11px;color:var(--dim);font-size:10px;
         transition:transform .12s ease;transform-origin:50% 50%}
  .caret.open{transform:rotate(90deg);color:var(--accent)}
  .warnbox{background:#3a2d10;border:1px solid #7d5f16;color:#e8d19a;
           padding:11px 14px;border-radius:9px;margin-bottom:18px;font-size:13px}
  .foot{color:var(--dim);font-size:12px;text-align:center;padding:10px 0 26px}
  .foot a{color:var(--accent);text-decoration:none}
  @media(max-width:620px){
    .hide-sm{display:none}
    .stat .v{font-size:19px}
    h1{font-size:15px}
  }
</style>
</head>
<body>
<header>
  <h1>BLE Presence <span>· /root/.ble-presence/ble.db</span></h1>
  <div class="bar">
    <div class="seg" id="win">
      <button data-h="6">6h</button>
      <button data-h="24" class="on">24h</button>
      <button data-h="168">7d</button>
      <button data-h="720">30d</button>
      <button data-h="0">All</button>
    </div>
    <button class="btn" id="reload">↻ Refresh</button>
    <a class="btn" href="/radar" style="text-decoration:none">◎ Radar</a>
    <span class="vnote" id="upd"></span>
  </div>
</header>

<div class="wrap">
  <div class="verdict" id="verdict">
    <span class="dot info"></span><span class="vtext">Loading…</span>
  </div>

  <div class="stats" id="stats"></div>

  <div class="card">
    <h2>Sensors <span id="sensorcount" style="text-transform:none;letter-spacing:0"></span></h2>
    <div id="sensorwrap"><div class="empty">Loading…</div></div>
  </div>

  <div class="card">
    <h2>Rooms — motion &amp; presence <span id="motioncount" style="text-transform:none;letter-spacing:0"></span></h2>
    <div id="motionwrap"><div class="empty">Loading…</div></div>
    <div class="note">mmWave is presence radar (holds a person sitting still); PIR is fast
      motion. Occupied is the share of the selected window the room's radar reported
      presence — tuned per sensor by its off-latency, so treat it as room occupancy,
      not a count of visits.</div>
  </div>

  <div class="card">
    <h2>Sightings over time</h2>
    <svg id="chart" viewBox="0 0 1000 190" preserveAspectRatio="none"></svg>
    <div class="gapnote" id="gapnote"></div>
  </div>

  <div class="card">
    <h2>Devices <span id="devcount" style="text-transform:none;letter-spacing:0"></span></h2>
    <div id="devwrap"><div class="empty">Loading…</div></div>
  </div>

  <div class="card">
    <h2>Recent events</h2>
    <div id="evwrap"><div class="empty">Loading…</div></div>
  </div>

  <div class="foot">
    Read-only view. Distributed ingest via the collector ·
    <a href="/api/health">/api/health</a> ·
    <a href="/api/sensors">/api/sensors</a> ·
    <a href="/api/summary">/api/summary</a> ·
    <a href="/api/devices">/api/devices</a> ·
    <a href="/api/events">/api/events</a> ·
    <a href="/api/motion">/api/motion</a> ·
    <a href="/api/timeline">/api/timeline</a> ·
    <a href="/radar">radar</a>
  </div>
</div>

<script>
let hours = 24;
const $ = s => document.querySelector(s);

function esc(s){ return (s??'').toString().replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

function bars(rssi){
  // -100..-40 dBm -> 1..5 bars
  const n = rssi == null ? 0 : Math.max(1, Math.min(5, Math.round((rssi + 100) / 12)));
  return `<span class="sig">${[1,2,3,4,5].map(i=>`<i class="${i<=n?'on':''}" style="height:${3+i*2}px"></i>`).join('')}</span>`;
}

function rel(mins){
  if (mins == null) return '—';
  if (mins < 1) return 'just now';
  if (mins < 60) return Math.round(mins) + 'm ago';
  if (mins < 1440) return (mins/60).toFixed(1) + 'h ago';
  return (mins/1440).toFixed(1) + 'd ago';
}

async function get(url){
  const r = await fetch(url, {cache:'no-store'});
  if (!r.ok) throw new Error(url + ' -> HTTP ' + r.status);
  return r.json();
}

function drawChart(data){
  const el = $('#chart'), W = 1000, H = 190, pad = 24;
  const s = data.series, max = Math.max(1, ...s.map(p=>p.count));
  const bw = (W - pad*2) / s.length;
  let bars = '', grid = '';
  for (let g = 0; g <= 4; g++){
    const y = pad + (H - pad*2) * (g/4);
    grid += `<line x1="${pad}" y1="${y}" x2="${W-pad}" y2="${y}" stroke="#2a3441" stroke-width="1"/>`;
  }
  s.forEach((p,i)=>{
    if (p.count === 0) return;   // honest gap: draw nothing
    const h = Math.max(1.5, (H - pad*2) * (p.count / max));
    bars += `<rect x="${(pad + i*bw + 1).toFixed(1)}" y="${(H-pad-h).toFixed(1)}"
             width="${Math.max(1.5, bw-2).toFixed(1)}" height="${h.toFixed(1)}"
             fill="#4fa3ff" rx="1.5"><title>${esc(p.iso)} · ${p.count} sightings</title></rect>`;
  });
  el.innerHTML = grid + bars +
    `<text x="${pad}" y="${H-6}" fill="#8b98a5" font-size="11">${esc(s[0]?.iso||'')}</text>
     <text x="${W-pad}" y="${H-6}" fill="#8b98a5" font-size="11" text-anchor="end">${esc(s[s.length-1]?.iso||'')}</text>
     <text x="${pad}" y="14" fill="#8b98a5" font-size="11">peak ${max}/bucket</text>`;
}

function renderHealth(h){
  const v = $('#verdict');
  const cls = h.verdict === 'HEALTHY' ? 'ok'
            : (h.verdict === 'WEDGED' ? 'bad'
            : (h.verdict === 'OFFLINE' ? 'bad'
            : (h.verdict === 'STALLED' ? 'warn'
            : (h.verdict === 'DEGRADED' ? 'warn' : 'info'))));
  const bits = [];
  if (h.available){
    if (h.mode === 'distributed'){
      // Multi-node: there is no single adapter/uptime to report.
      bits.push(`${h.sensor_count} sensor${h.sensor_count === 1 ? '' : 's'}`);
      if (h.seconds_since_last_sighting != null)
        bits.push(`last data ${rel(h.seconds_since_last_sighting/60)}`);
    } else {
      bits.push(`discovering ${h.discovering ? 'yes' : 'no'}`);
      if (h.seconds_since_last_sighting != null)
        bits.push(`last sighting ${rel(h.seconds_since_last_sighting/60)}`);
      bits.push(`${h.currently_visible ?? 0} visible now`);
      bits.push(`uptime ${(h.uptime_seconds/3600).toFixed(1)}h`);
      bits.push(`re-arms ${h.rearm_count}, failed ${h.consecutive_rearm_failures}`);
    }
  }
  v.innerHTML = `<span class="dot ${cls}"></span>
    <span class="vtext">${esc(h.verdict || 'UNKNOWN')}</span>
    <span class="vnote">${esc(h.verdict_note || h.error || '')}</span>
    <span class="vnote" style="margin-left:auto">${esc(bits.join(' · '))}</span>`;
}

function renderSensors(data, cov){
  const wrap = $('#sensorwrap');
  const rows = (data && data.sensors) || [];
  const windowLabel = cov && typeof cov.window_hours === 'number'
    ? (cov.window_hours === 0 ? 'all time' : `${cov.window_hours}h`) : null;
  $('#sensorcount').textContent = `· ${rows.length} reporting`
    + (windowLabel ? ` · ${(cov.devices_total ?? 0).toLocaleString()} devices in ${windowLabel}` : '');
  if (!data || !data.available){
    wrap.innerHTML = `<div class="empty">Collector unreachable${
      data && data.error ? ' — ' + esc(data.error) : ''}.</div>`;
    return;
  }
  if (!rows.length){
    wrap.innerHTML = '<div class="empty">No sensors have ever reported.</div>';
    return;
  }
  wrap.innerHTML = `<table><thead><tr>
    <th>Sensor</th><th>Kind</th><th>State</th><th>Capture</th>
    <th>Sightings</th>
    <th title="Devices this sensor hears and NO other receiver hears, in the selected window. A high share means it adds coverage; zero means it is redundant where it sits.">Unique</th>
    <th>Rate/min</th>
    <th title="When this sensor last delivered OBSERVATIONS to the collector.">Last data</th>
    <th title="When the sensor's own process last checked in. An ESPHome bridge checks in every 60 s even while its device is unreachable, so this stays fresh when Last data does not.">Last check-in</th></tr></thead><tbody>`
    + rows.map(s => {
      const vc = s.verdict === 'HEALTHY' ? 'ok'
               : ((s.verdict === 'WEDGED' || s.verdict === 'OFFLINE') ? 'bad'
               : (s.verdict === 'STALLED' ? 'warn' : 'info'));
      const stateTitle = s.verdict_reason || '';
      // Last DATA is the observation clock; last check-in is the process clock.
      // Showing only one of them is what let a dead device look 'just now'.
      const dataCell = s.seconds_since_data == null
        ? '<span style="color:#8b98a5">never</span>'
        : rel(s.seconds_since_data/60);
      const c = (cov && cov.sensors && cov.sensors[s.sensor_id]) || null;
      const uniqueCell = c
        ? `<span class="nm">${c.unique_devices.toLocaleString()}</span>`
          + ` <span style="color:#5d6875">of ${c.devices.toLocaleString()}</span>`
        : '<span style="color:#5d6875">—</span>';
      const uniqueTitle = c
        ? `${c.unique_devices} of ${c.devices} devices heard by this sensor alone in this window`
        : 'coverage not available';
      return `<tr>
        <td><span class="nm">${esc(s.sensor_id)}</span></td>
        <td class="mono" style="color:#8b98a5">${esc(s.sensor_kind || '—')}</td>
        <td title="${stateTitle}"><span class="dot ${vc}" style="display:inline-block;vertical-align:middle"></span>
            ${esc(s.verdict || '—')}</td>
        <td>${bars(s.last_health ? s.last_health.seconds_since_last_sighting : null)}</td>
        <td>${(s.total_sightings ?? 0).toLocaleString()}</td>
        <td title="${esc(uniqueTitle)}">${uniqueCell}</td>
        <td>${s.sightings_per_min != null ? s.sightings_per_min : '—'}</td>
        <td>${dataCell}</td>
        <td>${rel(s.seconds_since_ingest/60)}</td>
      </tr>`;
    }).join('') + '</tbody></table>';
}

function renderStats(s){
  const cells = [
    ['Sightings', s.sightings], ['Devices seen', s.devices_seen],
    ['Arrivals', s.arrivals], ['Departures', s.departures],
    ['Events', s.events], ['Devices (all time)', s.devices_total],
  ];
  $('#stats').innerHTML = cells.map(([k,v]) =>
    `<div class="stat"><div class="k">${k}</div><div class="v">${(v??0).toLocaleString()}</div></div>`
  ).join('');
}

let selectedAddr = null;
let lastDevices = [];

// Sortable columns. Each id is a stable state key (Signal and Best both read
// best_rssi but stay separately selectable); `get` pulls the value out of an
// /api/devices row. Text sorts A→Z first, numbers strongest/newest first, which
// is what someone means by "sort by signal" or "by last seen".
const DEVICE_COLS = [
  {id:'device',    label:'Device',    type:'text', firstDir:'asc',  get:d => d.name || ''},
  {id:'address',   label:'Address',   type:'text', firstDir:'asc',  get:d => d.address},
  {id:'signal',    label:'Signal',    type:'num',  firstDir:'desc', get:d => d.best_rssi},
  {id:'best',      label:'Best',      type:'num',  firstDir:'desc', get:d => d.best_rssi},
  {id:'avg',       label:'Avg',       type:'num',  firstDir:'desc', get:d => d.avg_rssi},
  {id:'sightings', label:'Sightings', type:'num',  firstDir:'desc', get:d => d.sightings},
  {id:'last',      label:'Last seen', type:'num',  firstDir:'desc', get:d => d.last_seen_ts},
];
let sortId = 'last';
let sortDir = 'desc';

function sortedDevices(rows){
  const col = DEVICE_COLS.find(c => c.id === sortId) || DEVICE_COLS[6];
  const dir = sortDir === 'asc' ? 1 : -1;
  return rows.slice().sort((a, b) => {
    const x = col.get(a), y = col.get(b);
    const xm = (x === null || x === undefined || x === '');
    const ym = (y === null || y === undefined || y === '');
    if (xm || ym) return (xm && ym) ? 0 : (xm ? 1 : -1);  // blanks last either way
    if (col.type === 'text'){
      // Strip leading punctuation so "[TV]Samsung tv" sorts under T, not before A,
      // then fall back to a locale-aware compare for the rest.
      const k = v => String(v).toLowerCase().replace(/^[^a-z0-9]+/, '');
      const r = k(x).localeCompare(k(y)) || String(x).toLowerCase().localeCompare(String(y).toLowerCase());
      if (r) return r * dir;
    } else {
      if (x < y) return -1 * dir;
      if (x > y) return 1 * dir;
    }
    return a.address < b.address ? -1 : (a.address > b.address ? 1 : 0);  // stable
  });
}

function deviceHead(){
  return `<tr>${DEVICE_COLS.map(c => {
    const on = c.id === sortId;
    const arrow = on ? (sortDir === 'asc' ? '▲' : '▼') : '↕';
    const aria = on ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none';
    return `<th class="sortable${on ? ' sorted' : ''}" data-sort="${c.id}"
        role="columnheader" aria-sort="${aria}" tabindex="0"
        title="Sort by ${esc(c.label)}">${esc(c.label)}<span class="arrow${on ? ' on' : ''}">${arrow}</span></th>`;
  }).join('')}</tr>`;
}

function applySort(id){
  const col = DEVICE_COLS.find(c => c.id === id);
  if (!col) return;
  if (sortId === id) sortDir = (sortDir === 'asc') ? 'desc' : 'asc';
  else { sortId = id; sortDir = col.firstDir; }
  renderDevices(lastDevices);
  if (selectedAddr) loadDeviceDetail(false);   // keep an open drill-in attached
}

function renderDevices(rows){
  lastDevices = rows || [];
  $('#devcount').textContent = `· ${rows.length} in window`;
  if (!rows.length){
    $('#devwrap').innerHTML = '<div class="empty">No sightings in this window.</div>';
    return;
  }
  const body = sortedDevices(rows).map(d => {
    const isSel = d.address === selectedAddr;
    const head = `<tr class="rowlink${isSel ? ' sel' : ''}"
        data-addr="${esc(d.address)}" tabindex="0" role="button"
        aria-expanded="${isSel}" title="Click to see what each sensor recorded">
      <td><span class="caret${isSel ? ' open' : ''}">▸</span>
        ${d.name ? `<span class="nm">${esc(d.name)}</span>` : '<span class="unnamed">unnamed</span>'}</td>
      <td class="mono" style="color:#8b98a5">${esc(d.address)}</td>
      <td>${bars(d.best_rssi)}</td>
      <td>${d.best_rssi ?? '—'}</td>
      <td>${d.avg_rssi ?? '—'}</td>
      <td>${d.sightings.toLocaleString()}</td>
      <td>${rel(d.minutes_since)}</td>
    </tr>`;
    // Expanded detail sits directly beneath its own row. Appending it after the
    // whole table (the first attempt) put it thousands of pixels below the fold,
    // which reads as "nothing happens" when the row is clicked.
    const detail = isSel
      ? `<tr class="detailrow"><td colspan="7"><div id="devdetail">
           <div class="empty">Loading device…</div></div></td></tr>`
      : '';
    return head + detail;
  }).join('');

  $('#devwrap').innerHTML = `<table><thead>${deviceHead()}</thead><tbody>${body}</tbody></table>`;

  document.querySelectorAll('#devwrap th.sortable').forEach(th => {
    const go = () => applySort(th.dataset.sort);
    th.onclick = go;
    th.onkeydown = ev => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); go(); }
    };
  });

  document.querySelectorAll('#devwrap tbody tr.rowlink').forEach(tr => {
    const open = () => toggleDevice(tr.dataset.addr);
    tr.onclick = open;
    tr.onkeydown = ev => {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); open(); }
    };
  });
}

function toggleDevice(addr){
  selectedAddr = (selectedAddr === addr) ? null : addr;
  renderDevices(lastDevices);
  if (selectedAddr) loadDeviceDetail(true);
}

function trunc(s, n){
  if (!s) return '<span style="color:#5d6875">—</span>';
  const t = String(s);
  return `<span class="val" title="${esc(t)}">${esc(t.length > n ? t.slice(0, n) + '…' : t)}</span>`;
}

async function loadDeviceDetail(scrollTo){
  const addr = selectedAddr;
  const el = document.querySelector('#devdetail');
  if (!el) return;                          // row closed or table re-rendered
  el.innerHTML = '<div class="empty">Loading device…</div>';
  try{
    const d = await get('/api/device?address=' + encodeURIComponent(addr)
                        + (hours ? `&hours=${hours}` : ''));
    if (addr !== selectedAddr) return;      // selection changed mid-flight
    renderDeviceDetail(d);
    // Only on an explicit click — the 60 s refresh must not move the page.
    // Scroll the clicked ROW into view (not the panel) so the row and the detail
    // beneath it are both visible; html{scroll-padding-top} keeps the sticky
    // header from covering it.
    if (scrollTo) {
      const row = document.querySelector('#devwrap tbody tr.sel');
      if (row) row.scrollIntoView({block:'start'});
    }
  }catch(err){
    if (addr !== selectedAddr) return;
    el.innerHTML = `<div class="empty">${esc(addr)}: ${esc(err.message)}</div>`;
  }
}

function renderDeviceDetail(d){
  const el = $('#devdetail');
  const close = `<button class="closebtn" onclick="toggleDevice(null)">✕ close</button>`;
  if (!d.available){
    el.innerHTML = `<div class="devdetail">${close}
      <h3 class="mono">${esc(d.address)}</h3>
      <div class="empty">Nothing recorded in this window${d.error ? ' — ' + esc(d.error) : ''}.
        Widen the time range to reach older observations.</div></div>`;
    return;
  }
  const t = d.totals || {};
  const name = (d.sensors.find(s => s.last_name) || {}).last_name;
  const sensorRows = d.sensors.map(s => `<tr>
      <td><span class="nm">${esc(s.sensor_id)}</span></td>
      <td>${s.sightings.toLocaleString()}</td>
      <td>${rel(s.seconds_since/60)}</td>
      <td>${s.last_rssi ?? '—'}</td>
      <td>${s.best_rssi ?? '—'}</td>
      <td>${s.avg_rssi ?? '—'}</td>
      <td>${s.worst_rssi ?? '—'}</td>
      <td>${s.last_tx_power ?? '—'}</td>
      <td>${trunc(s.manufacturer_data, 26)}</td>
      <td>${trunc(s.service_uuids, 26)}</td>
      <td>${s.last_name ? esc(s.last_name) : '<span class="unnamed">unnamed</span>'}</td>
    </tr>`).join('');
  const recentRows = d.recent.map(r => `<tr>
      <td>${esc(r.seen_at_iso || '')}</td>
      <td>${rel(r.seconds_since/60)}</td>
      <td>${esc(r.sensor_id)}</td>
      <td>${r.rssi}</td>
      <td>${r.tx_power ?? '—'}</td>
      <td>${trunc(r.manufacturer_data, 26)}</td>
      <td>${trunc(r.service_uuids, 26)}</td>
      <td>${r.name ? esc(r.name) : '<span class="unnamed">unnamed</span>'}</td>
    </tr>`).join('');
  el.innerHTML = `<div class="devdetail">${close}
    <h3>${name ? esc(name) : '<span class="unnamed">unnamed device</span>'}
      <span class="mono" style="color:#8b98a5;font-weight:400">· ${esc(d.address)}</span></h3>
    <div class="devsub">${(t.sightings_in_window ?? 0).toLocaleString()} sightings in this window from
      ${t.sensors_in_window ?? 0} sensor${(t.sensors_in_window === 1) ? '' : 's'} ·
      all time ${(t.sightings_all_time ?? 0).toLocaleString()} ·
      first ${esc(t.first_seen_iso || '—')} · last ${esc(t.last_seen_iso || '—')}</div>
    <div class="note">Readings are per receiver. RSSI is only comparable within a single sensor —
      the same stationary device reads differently at each node, so no blended value is shown.</div>
    <h4>What each sensor recorded</h4>
    <table><thead><tr><th>Sensor</th><th>Sightings</th><th>Last heard</th><th>Last RSSI</th>
      <th>Best</th><th>Avg</th><th>Worst</th><th>TX</th><th>Manufacturer data</th>
      <th>Service UUIDs</th><th>Name seen</th></tr></thead><tbody>${sensorRows}</tbody></table>
    <h4>Recent observations (last ${d.recent.length})</h4>
    <table><thead><tr><th>When</th><th>Age</th><th>Sensor</th><th>RSSI</th><th>TX</th>
      <th>Manufacturer data</th><th>Service UUIDs</th><th>Name</th></tr></thead>
      <tbody>${recentRows}</tbody></table>
  </div>`;
}

function renderMotion(data){
  const wrap = $('#motionwrap');
  if (!data || !data.available){
    wrap.innerHTML = `<div class="empty">Motion history unavailable${
      data && data.error ? ' — ' + esc(data.error) : ''}.</div>`;
    $('#motioncount').textContent = '';
    return;
  }
  const rooms = data.rooms || [];
  const live = rooms.filter(r => r.mmwave === 1).length;
  $('#motioncount').textContent = rooms.length
    ? `· ${rooms.length} rooms · ${live} occupied now` : '';
  if (!rooms.length){
    wrap.innerHTML = '<div class="empty">No motion events recorded yet.</div>';
    return;
  }
  const pill = (v, edges) => {
    if (v == null) return '<span class="pill off" title="no data from this sensor">—</span>';
    // One row == the snapshot taken when the bridge subscribed. With no further
    // transitions in the window the value is a constant, not a working signal —
    // say so instead of painting it green.
    if (edges != null && edges <= 1)
      return `<span class="pill quiet" title="Reported once, when the bridge subscribed; no transitions since. Treat as unverified rather than as live state.">no change</span>`;
    return v === 1 ? '<span class="pill on">active</span>' : '<span class="pill off">clear</span>';
  };
  const hold = s => s == null ? '—'
    : (s < 90 ? Math.round(s) + 's' : s < 5400 ? (s/60).toFixed(0) + 'm' : (s/3600).toFixed(1) + 'h');
  // If PIR has never fired anywhere, say it once under the table rather than
  // letting four "no change" pills read as four broken rooms.
  const pirDead = rooms.length > 0 && rooms.every(r => (r.pir_edges ?? 0) <= 1);
  const occDead = rooms.length > 0 && rooms.every(r => (r.occupancy_edges ?? 0) <= 1);
  const dead = [pirDead && 'PIR', occDead && 'occupancy'].filter(Boolean);
  wrap.innerHTML = `<table><thead><tr>
    <th>Room</th>
    <th title="24 GHz presence radar: detects a person who is not moving">mmWave</th>
    <th title="Passive infra-red: fast movement only">PIR</th>
    <th title="Combined/latched occupancy reported by the sensor firmware">Occupancy</th>
    <th title="How long the room's occupancy signal has held its current value">Held</th>
    <th title="Time the radar reported presence inside the selected window">Occupied</th>
    <th title="mmWave transitions recorded in the selected window">mmWave edges</th>
    <th>Last edge</th></tr></thead><tbody>`
    + rooms.map(r => `<tr>
      <td><span class="nm">${esc(r.room)}</span></td>
      <td>${pill(r.mmwave, r.mmwave_edges)}</td>
      <td>${pill(r.pir, r.pir_edges)}</td>
      <td>${pill(r.occupancy, r.occupancy_edges)}</td>
      <td>${hold(r.since_seconds)}</td>
      <td><span class="occbar" title="${r.occupied_pct}% of window"><i style="width:${Math.min(100, r.occupied_pct)}%"></i></span>
          <span style="color:#8b98a5;font-size:12px">${r.occupied_pct}%</span></td>
      <td>${(r.mmwave_edges ?? 0).toLocaleString()}</td>
      <td>${r.last_event_iso ? esc(r.last_event_iso) : '<span style="color:#8b98a5">—</span>'}</td>
    </tr>`).join('') + '</tbody></table>'
    + (dead.length ? `<div class="gapnote">⚠ ${esc(dead.join(' and '))} reported only a single state in this window on every unit, so nothing here shows them changing. Before calling them dead, check whether mmWave is simply re-triggering the latch (occupancy) or whether no fast motion occurred (PIR).</div>` : '');
}

function renderEvents(rows){
  if (!rows.length){
    $('#evwrap').innerHTML = '<div class="empty">No events in this window.</div>';
    return;
  }
  $('#evwrap').innerHTML = `<table><thead><tr>
    <th>When</th><th>Event</th><th>Device</th><th class="mono">Address</th></tr></thead><tbody>`
    + rows.map(e => {
      const t = e.event_type || '';
      const cls = (t === 'arrived' || t === 'appeared') ? 'arr' : (t === 'disappeared' ? 'dep' : 'other');
      return `<tr>
        <td>${esc(e.occurred_at_iso || '')}</td>
        <td><span class="pill ${cls}">${esc(t)}</span></td>
        <td>${e.name ? `<span class="nm">${esc(e.name)}</span>` : '<span class="unnamed">unnamed</span>'}</td>
        <td class="mono" style="color:#8b98a5">${esc(e.address)}</td>
      </tr>`;
    }).join('') + '</tbody></table>';
}

async function load(){
  $('#upd').textContent = 'refreshing…';
  // Always send the window: 0 means all time, and the endpoints honour it.
  const q = `?hours=${hours}`;
  try{
    const [h, sn, cov, s, d, e, t, mo] = await Promise.all([
      get('/api/health'),
      get('/api/sensors'),
      get('/api/sensor-coverage' + q).catch(() => ({sensors: {}})),
      get('/api/summary' + q),
      get('/api/devices' + q),
      get('/api/events' + q),
      get('/api/timeline' + q),
      get('/api/motion' + q).catch(err => ({available: false, error: err.message, rooms: []})),
    ]);
    renderHealth(h);
    renderSensors(sn, cov);
    renderStats(s);
    renderMotion(mo);
    drawChart(t);
    renderDevices(d);
    if (selectedAddr) loadDeviceDetail();   // keep an open drill-in live
    renderEvents(e);
    const gaps = t.series.filter(p => p.count === 0).length;
    $('#gapnote').textContent =
      `Sparse history is expected — the legacy logger was broken for most of its life. ` +
      `${gaps}/${t.series.length} buckets in this window have no data and are left blank ` +
      `(not interpolated). Coverage: ${s.first_sighting_iso || '—'} → ${s.last_sighting_iso || '—'}`;
    $('#upd').textContent = 'updated ' + new Date().toLocaleTimeString();
  }catch(err){
    $('#upd').textContent = 'error: ' + err.message;
    renderHealth({verdict:'UNKNOWN', verdict_note:'API error: ' + err.message});
  }
}

document.querySelectorAll('#win button').forEach(b => {
  b.onclick = () => {
    document.querySelectorAll('#win button').forEach(x => x.classList.remove('on'));
    b.classList.add('on');
    hours = parseInt(b.dataset.h, 10);
    load();
  };
});
$('#reload').onclick = load;
load();
setInterval(load, 60000);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
