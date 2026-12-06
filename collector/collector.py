#!/usr/bin/env python3
"""
BLE Presence Collector — central ingest + storage for distributed BLE sensors.

Sensors (Linux/BlueZ today, ESP32 later) POST sightings here. This service owns
the database; sensors hold no durable state. Runs on g9.

Endpoints:
  POST /ingest          accept a batch of sightings from a sensor
  POST /motion          accept motion/presence edges from an ESPHome bridge
  GET  /health          collector liveness
  GET  /sensors         registry of known sensors + last-seen + counters
  GET  /stats           aggregate DB statistics
  GET  /api/sites       (compat shim so the index can probe this service)

Listens on 0.0.0.0:8093 by default. Unauthenticated per LAN convention.
"""

import argparse
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

DB_PATH = Path("/root/.ble-presence/ble.db")
MAX_BATCH = 500            # hard reject above this; protocol says 100
MAX_BODY = 4 * 1024 * 1024  # 4 MB request cap
SKEW_WARN_SECONDS = 300

# Presence transitions. A device is "here" while it has been seen within
# AWAY_SECONDS; a sweeper turns the absence of sightings into a 'disappeared'
# event, because absence cannot be observed at ingest time.
AWAY_SECONDS = float(os.environ.get("BLE_AWAY_SECONDS", "300"))
SWEEP_INTERVAL = float(os.environ.get("BLE_SWEEP_SECONDS", "30"))
# Only devices with a real history produce events. BLE rotates random MACs, so
# recording every address that shows up once floods "Recent events" with
# anonymous churn (~12/min observed) and hides the devices that matter. A device
# must have been seen this many times over its lifetime before its arrivals and
# departures are recorded.
MIN_EVENT_SIGHTINGS = int(os.environ.get("BLE_EVENT_MIN_SIGHTINGS", "20"))

# Motion/presence edges come from the EP1s' mmWave + PIR sensors via their
# bridge. Stored as an append-only transition log plus a per-(room, entity)
# current-state row, so both "what happened at 3am" and "who is here now" are
# answerable without reading the whole log.
MOTION_ENTITIES = {"mmwave", "pir", "occupancy"}
MAX_MOTION_BATCH = 500

# ---------------------------------------------------------------------------
#  Schema
# ---------------------------------------------------------------------------

# Schema lives in ensure_schema(), which must order CREATE TABLE -> ALTER TABLE
# -> CREATE INDEX so a legacy DB migrates in place. See its docstring.


def connect(write=True):
    """Open the DB. Collectors need write access; readers should pass ro."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if write:
        conn = sqlite3.connect(str(DB_PATH), timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn
    uri = f"file:{DB_PATH}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10.0)


def ensure_schema():
    """Create the schema, then migrate a legacy DB in place.

    Order matters: the legacy ble.db has a `sightings` table WITHOUT sensor_id.
    `SCHEMA` contains a CREATE INDEX on sensor_id, which fails on that table
    before the ALTER TABLE adds the column. So: create tables first, add any
    missing columns, and only then create indexes.
    """
    conn = connect()
    try:
        # 1. Tables only — no indexes that depend on migrated columns.
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sightings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sensor_id TEXT NOT NULL DEFAULT 'unknown',
                address TEXT NOT NULL,
                name TEXT DEFAULT '',
                rssi INTEGER NOT NULL,
                seen_at REAL NOT NULL,
                received_at REAL NOT NULL,
                tx_power INTEGER,
                manufacturer_data TEXT DEFAULT '',
                service_uuids TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS sensors (
                sensor_id TEXT PRIMARY KEY,
                sensor_kind TEXT DEFAULT 'unknown',
                first_seen_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                last_ingest_at REAL,
                last_data_at REAL,
                total_sightings INTEGER DEFAULT 0,
                total_batches INTEGER DEFAULT 0,
                last_health TEXT DEFAULT '',
                remote_addr TEXT DEFAULT ''
            );
            -- presence_log is the per-device rollup the radar view reads. The
            -- collector maintains it on ingest so it stays correct across
            -- multiple sensors. Create it here for a fresh DB.
            CREATE TABLE IF NOT EXISTS presence_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                device_name TEXT DEFAULT '',
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                max_rssi INTEGER DEFAULT -127,
                sighting_count INTEGER DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_presence_addr ON presence_log(address);
            CREATE INDEX IF NOT EXISTS idx_presence_last_seen ON presence_log(last_seen);
            -- The legacy daemon created `events`; the distributed collector now
            -- writes it too, so it must exist on a fresh database or the first
            -- arrival would raise "no such table".
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                address TEXT NOT NULL,
                event_type TEXT NOT NULL,   -- 'appeared' | 'disappeared'
                details TEXT DEFAULT '',
                occurred_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_time ON events(occurred_at);
            CREATE INDEX IF NOT EXISTS idx_events_addr ON events(address);
            -- Per-device presence state, so absence (which cannot be seen at
            -- ingest) becomes a 'disappeared' event exactly once.
            CREATE TABLE IF NOT EXISTS presence_state (
                address TEXT PRIMARY KEY,
                present INTEGER NOT NULL DEFAULT 0,
                since REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_presence_state_present ON presence_state(present);
            -- Motion/presence history. Append-only transitions (one row per real
            -- edge, not per poll) so a room's day can be replayed; motion_state
            -- holds the current value per room+entity for "now" queries.
            CREATE TABLE IF NOT EXISTS motion_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sensor_id TEXT NOT NULL,
                entity TEXT NOT NULL,       -- 'mmwave' | 'pir' | 'occupancy'
                state INTEGER NOT NULL,     -- 1 = active, 0 = clear
                observed_at REAL NOT NULL,  -- bridge receive clock
                received_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_motion_sensor_time
                ON motion_events(sensor_id, observed_at);
            CREATE INDEX IF NOT EXISTS idx_motion_time ON motion_events(observed_at);
            CREATE TABLE IF NOT EXISTS motion_state (
                sensor_id TEXT NOT NULL,
                entity TEXT NOT NULL,
                state INTEGER NOT NULL,
                since REAL NOT NULL,        -- observed_at of the last transition
                updated_at REAL NOT NULL,
                PRIMARY KEY (sensor_id, entity)
            );
        """)

        # 2. Add columns a pre-existing legacy table is missing. Historical rows
        #    are attributed to g9-local rather than dropped.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sightings)")}
        if "sensor_id" not in cols:
            conn.execute("ALTER TABLE sightings ADD COLUMN sensor_id TEXT DEFAULT 'g9-local'")
            conn.execute("UPDATE sightings SET sensor_id='g9-local' WHERE sensor_id IS NULL")
        if "received_at" not in cols:
            conn.execute("ALTER TABLE sightings ADD COLUMN received_at REAL")
            conn.execute("UPDATE sightings SET received_at=seen_at WHERE received_at IS NULL")
        if "tx_power" not in cols:
            conn.execute("ALTER TABLE sightings ADD COLUMN tx_power INTEGER")

        # sensors.last_data_at: the last POST that actually carried observations.
        # last_ingest_at advances on EVERY post, including the empty "heartbeat
        # health" batches an ESPHome bridge sends while its device is unreachable
        # — so it can never answer "when did this node last deliver data?".
        # Backfill from sightings, not from last_ingest_at, which carries exactly
        # the heartbeat pollution this column exists to avoid.
        sensor_cols = {r[1] for r in conn.execute("PRAGMA table_info(sensors)")}
        if "last_data_at" not in sensor_cols:
            conn.execute("ALTER TABLE sensors ADD COLUMN last_data_at REAL")
            conn.execute(
                """UPDATE sensors SET last_data_at = (
                       SELECT MAX(s.seen_at) FROM sightings s
                       WHERE s.sensor_id = sensors.sensor_id)"""
            )
        conn.commit()

        # 3. Indexes last, now that every referenced column exists.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sightings_addr_time ON sightings(address, seen_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sightings_sensor_time ON sightings(sensor_id, seen_at)")
        # seen_at must be indexed ALONE: both indexes above LEAD on a low-cardinality
        # column, so `WHERE seen_at >= ?` cannot seek them and falls back to a full
        # walk. The dashboard's 60 s poll issues six of those, which cost 6.3 s per
        # poll on a 28.7M-row table. This index takes count()/min()/max() to
        # milliseconds. IF NOT EXISTS keeps it a no-op on a DB that already has it.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sightings_seen ON sightings(seen_at)")
        # Covering variant for the dashboard's per-device window rollup
        # (`group by address` with max/avg(rssi)). Without it the planner picks
        # idx_sightings_addr_time to avoid a sort, then needs a table lookup per
        # row for rssi. With all three columns in the index the window scan is
        # index-only. /api/devices pins this with `INDEXED BY`, so the name here
        # is load-bearing: rename it and the dashboard falls back to the slow
        # plan (it degrades, it does not error).
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sightings_seen_addr_rssi "
            "ON sightings(seen_at, address, rssi)"
        )

        # 4. Seed presence state for devices that are visible RIGHT NOW, so their
        #    departure is observable. Devices already silent are deliberately not
        #    seeded: nobody watched them leave, and seeding them would emit a
        #    flood of 'disappeared' events for absences that happened before this
        #    feature existed.
        conn.execute(
            """INSERT OR IGNORE INTO presence_state (address, present, since)
               SELECT address, 1, last_seen FROM presence_log
               WHERE last_seen >= ? AND sighting_count >= ?""",
            (time.time() - AWAY_SECONDS, MIN_EVENT_SIGHTINGS),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
#  Ingest
# ---------------------------------------------------------------------------

def ingest(body: dict, remote_addr: str) -> tuple[int, dict]:
    """Validate + persist one batch. Returns (http_status, response_dict)."""
    if not isinstance(body, dict):
        return 400, {"ok": False, "error": "body must be an object"}

    sensor_id = str(body.get("sensor_id") or "").strip().lower()
    if not sensor_id:
        return 400, {"ok": False, "error": "sensor_id required"}
    sensor_kind = str(body.get("sensor_kind") or "unknown")[:32]

    batch = body.get("batch")
    if batch is None:
        return 400, {"ok": False, "error": "batch required (may be empty list)"}
    if not isinstance(batch, list):
        return 400, {"ok": False, "error": "batch must be a list"}
    if len(batch) > MAX_BATCH:
        return 413, {"ok": False, "error": f"batch too large ({len(batch)} > {MAX_BATCH})"}

    now = time.time()
    rows = []
    skews = 0
    for item in batch:
        if not isinstance(item, dict):
            continue
        addr = str(item.get("address") or "").strip().upper()
        if not addr:
            continue
        try:
            rssi = int(item.get("rssi", -127))
        except (TypeError, ValueError):
            continue
        try:
            seen_at = float(item.get("seen_at") or now)
        except (TypeError, ValueError):
            seen_at = now
        # Clamp absurd timestamps rather than store them: a sensor with a wildly
        # wrong clock would otherwise poison every downstream time series.
        if abs(seen_at - now) > 86400 * 365:
            seen_at = now
        if abs(seen_at - now) > SKEW_WARN_SECONDS:
            skews += 1
        try:
            tx_power = int(item["tx_power"]) if item.get("tx_power") is not None else None
        except (TypeError, ValueError):
            tx_power = None
        rows.append((
            sensor_id, addr,
            str(item.get("name") or "")[:128],
            rssi, seen_at, now, tx_power,
            str(item.get("manufacturer_data") or "")[:128],
            str(item.get("service_uuids") or "")[:256],
        ))

    conn = connect()
    try:
        if rows:
            conn.executemany(
                """INSERT INTO sightings
                   (sensor_id, address, name, rssi, seen_at, received_at,
                    tx_power, manufacturer_data, service_uuids)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                rows,
            )
            # Maintain presence_log here, not on the sensor. The legacy daemon
            # owned this table; in a distributed deployment no single sensor can
            # (they see the same device independently, with different clocks).
            # The radar view reads presence_log, so keeping it current is the
            # collector's job. Upsert by address: first_seen is retained,
            # last_seen/rssi advance, count accumulates across ALL sensors.
            seen_by_addr = {}
            for (_sid, addr, name, rssi, seen_at, _recv, _tx, _md, _su) in rows:
                cur = seen_by_addr.get(addr)
                if cur is None:
                    seen_by_addr[addr] = [seen_at, seen_at, rssi, name, 1]
                else:
                    cur[0] = min(cur[0], seen_at)
                    cur[1] = max(cur[1], seen_at)
                    cur[2] = max(cur[2], rssi)
                    if name and not cur[3]:
                        cur[3] = name
                    cur[4] += 1
            # Read the previous last_seen BEFORE merging this batch in — after the
            # upsert every address reads as "just seen" and no arrival would fire.
            addrs = list(seen_by_addr)
            marks = ",".join("?" * len(addrs))
            prev = {
                r[0]: r[1]
                for r in conn.execute(
                    f"select address, last_seen from presence_log where address in ({marks})",
                    addrs,
                )
            }

            conn.executemany(
                """INSERT INTO presence_log
                   (address, device_name, first_seen, last_seen, max_rssi, sighting_count)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(address) DO UPDATE SET
                     device_name    = CASE WHEN excluded.device_name != ''
                                           THEN excluded.device_name
                                           ELSE presence_log.device_name END,
                     first_seen     = MIN(presence_log.first_seen, excluded.first_seen),
                     last_seen      = MAX(presence_log.last_seen, excluded.last_seen),
                     max_rssi       = MAX(presence_log.max_rssi, excluded.max_rssi),
                     sighting_count = presence_log.sighting_count + excluded.sighting_count""",
                [(a, v[3][:128], v[0], v[1], v[2], v[4]) for a, v in seen_by_addr.items()],
            )

            # Arrivals are observable here (a device that was away is back); the
            # departures are not — those need the sweeper. Only devices with a
            # real history are tracked, so rotating MACs never reach the panel.
            candidates = [
                addr for addr, _v in seen_by_addr.items()
                if prev.get(addr) is None or (now - prev[addr]) > AWAY_SECONDS
            ]
            appeared = []
            if candidates:
                marks = ",".join("?" * len(candidates))
                for r in conn.execute(
                    f"""select address, sighting_count from presence_log
                        where address in ({marks})""",
                    candidates,
                ):
                    if (r[1] or 0) >= MIN_EVENT_SIGHTINGS:
                        appeared.append((r[0], (seen_by_addr[r[0]][3] or "")[:128], now))
            if appeared:
                conn.executemany(
                    """INSERT INTO events (address, event_type, details, occurred_at)
                       VALUES (?,?,?,?)""",
                    [(a, "appeared", d, t) for a, d, t in appeared],
                )
                conn.executemany(
                    """INSERT INTO presence_state (address, present, since) VALUES (?,1,?)
                       ON CONFLICT(address) DO UPDATE SET
                         present = 1, since = excluded.since""",
                    [(a, now) for a, _d, _t in appeared],
                )
        health = body.get("health") or {}
        health_txt = json.dumps(health)[:2000] if isinstance(health, dict) else ""
        # Empty batches are liveness pings, not observations. Only a batch that
        # carries rows may advance last_data_at.
        data_at = now if rows else None
        conn.execute(
            """INSERT INTO sensors
               (sensor_id, sensor_kind, first_seen_at, last_seen_at,
                last_ingest_at, last_data_at, total_sightings, total_batches,
                last_health, remote_addr)
               VALUES (?,?,?,?,?,?,?,1,?,?)
               ON CONFLICT(sensor_id) DO UPDATE SET
                 sensor_kind     = excluded.sensor_kind,
                 last_seen_at    = excluded.last_seen_at,
                 last_ingest_at  = excluded.last_ingest_at,
                 last_data_at    = COALESCE(excluded.last_data_at, sensors.last_data_at),
                 total_sightings = sensors.total_sightings + excluded.total_sightings,
                 total_batches   = sensors.total_batches + 1,
                 last_health     = excluded.last_health,
                 remote_addr     = excluded.remote_addr""",
            (sensor_id, sensor_kind, now, now, now, data_at, len(rows), health_txt, remote_addr),
        )
        conn.commit()
    finally:
        conn.close()

    resp = {
        "ok": True,
        "accepted": len(rows),
        "sensor_id": sensor_id,
        "server_time": now,
    }
    if skews:
        resp["clock_skew_warnings"] = skews
    return 200, resp


def motion_ingest(body: dict, remote_addr: str) -> tuple[int, dict]:
    """Validate + persist motion/presence edges from an ESPHome bridge.

    A batch is a list of {entity, state, observed_at}. Transitions only — the
    bridge dedupes, so a repeated value here means a restart re-reporting the
    current state, which must NOT be written as a new edge (it is recorded as
    the current state and left in history untouched).
    """
    if not isinstance(body, dict):
        return 400, {"ok": False, "error": "body must be an object"}

    sensor_id = str(body.get("sensor_id") or "").strip().lower()
    if not sensor_id:
        return 400, {"ok": False, "error": "sensor_id required"}

    batch = body.get("batch")
    if batch is None or not isinstance(batch, list):
        return 400, {"ok": False, "error": "batch must be a list"}
    if len(batch) > MAX_MOTION_BATCH:
        return 413, {"ok": False, "error": f"batch too large ({len(batch)} > {MAX_MOTION_BATCH})"}

    now = time.time()
    rows = []
    latest = {}          # (entity) -> (state, observed_at), last value wins
    for item in batch:
        if not isinstance(item, dict):
            continue
        entity = str(item.get("entity") or "").strip().lower()
        if entity not in MOTION_ENTITIES:
            return 400, {"ok": False, "error": f"unknown entity {entity!r}"}
        state = item.get("state")
        if state is None:
            continue
        if isinstance(state, bool):
            state = 1 if state else 0
        try:
            state = int(state)
        except (TypeError, ValueError):
            continue
        if state not in (0, 1):
            continue
        try:
            observed_at = float(item.get("observed_at") or now)
        except (TypeError, ValueError):
            observed_at = now
        # Same clamp as sightings: a bridge with a bad clock must not poison the
        # series. A year is the absurdity threshold, not a business rule.
        if abs(observed_at - now) > 86400 * 365:
            observed_at = now
        rows.append((sensor_id, entity, state, observed_at, now))
        latest[entity] = (state, observed_at)

    conn = connect()
    try:
        if rows:
            conn.executemany(
                """INSERT INTO motion_events
                   (sensor_id, entity, state, observed_at, received_at)
                   VALUES (?,?,?,?,?)""",
                rows,
            )
            # Keep `since` pinned to the last actual transition: an unchanged
            # repeated value (bridge restart) must not reset how long a room has
            # been occupied.
            conn.executemany(
                """INSERT INTO motion_state (sensor_id, entity, state, since, updated_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(sensor_id, entity) DO UPDATE SET
                     since = CASE WHEN motion_state.state != excluded.state
                                  THEN excluded.since ELSE motion_state.since END,
                     state = excluded.state,
                     updated_at = excluded.updated_at""",
                [(sensor_id, e, s, t, now) for e, (s, t) in latest.items()],
            )
        conn.commit()
    finally:
        conn.close()

    return 200, {
        "ok": True,
        "accepted": len(rows),
        "sensor_id": sensor_id,
        "server_time": now,
    }


def sweep_once(conn, away_seconds=None, now=None) -> list[tuple]:
    """Emit 'disappeared' for devices that were present and have gone silent.

    Absence cannot be observed at ingest time — nothing arrives to say a device
    left — so presence is a state machine driven by a periodic sweep. Returns the
    (address, last_seen) pairs that were retired, and flips their state so a
    single absence produces exactly one event.
    """
    away = AWAY_SECONDS if away_seconds is None else away_seconds
    now = time.time() if now is None else now
    rows = conn.execute(
        """SELECT p.address, p.device_name, p.last_seen
           FROM presence_log p
           JOIN presence_state s ON s.address = p.address
           WHERE s.present = 1 AND p.last_seen < ?""",
        (now - away,),
    ).fetchall()
    if not rows:
        return []
    conn.executemany(
        """INSERT INTO events (address, event_type, details, occurred_at)
           VALUES (?,?,?,?)""",
        [(r[0], "disappeared", (r[1] or "")[:128], now) for r in rows],
    )
    conn.executemany(
        "UPDATE presence_state SET present = 0, since = ? WHERE address = ?",
        [(now, r[0]) for r in rows],
    )
    conn.commit()
    return [(r[0], r[2]) for r in rows]


def event_sweeper(stop_event):
    """Background thread: turn long silences into departure events."""
    while not stop_event.wait(SWEEP_INTERVAL):
        conn = None
        try:
            conn = connect()
            gone = sweep_once(conn)
            if gone:
                print(f"events: {len(gone)} device(s) disappeared", flush=True)
        except Exception as exc:                      # never let the sweeper die
            print(f"events: sweep failed: {type(exc).__name__}: {exc}", flush=True)
        finally:
            if conn is not None:
                conn.close()


def sensor_registry(stale_after=180, data_stale_after=900) -> list[dict]:
    """Per-sensor registry rows.

    Two different clocks are reported, and conflating them is a lie:
      seconds_since_ingest — seconds since the node last POSTed anything, which
        includes empty heartbeat batches. Answers "is the bridge process alive?"
      seconds_since_data — seconds since the node last POSTed a batch that
        actually carried observations. Answers "is this node delivering data?"
    A bridge whose device is unreachable keeps posting heartbeats forever, so
    the first stays near zero while the second grows without bound.
    """
    conn = connect(write=False)
    try:
        now = time.time()
        out = []
        for r in conn.execute(
            """SELECT sensor_id, sensor_kind, first_seen_at, last_seen_at,
                      last_ingest_at, last_data_at, total_sightings, total_batches,
                      last_health, remote_addr
               FROM sensors ORDER BY sensor_id"""
        ):
            last = r[4] or r[3]
            last_data = r[5]
            out.append({
                "sensor_id": r[0],
                "sensor_kind": r[1],
                "first_seen_at": r[2],
                "last_seen_at": r[3],
                "last_ingest_at": r[4],
                "last_data_at": last_data,
                "seconds_since_ingest": round(now - last, 1) if last else None,
                "seconds_since_data": round(now - last_data, 1) if last_data else None,
                "stale": (now - last) > stale_after if last else True,
                "data_stale": (now - last_data) > data_stale_after if last_data else True,
                "stale_after_seconds": stale_after,
                "data_stale_after_seconds": data_stale_after,
                "total_sightings": r[6],
                "total_batches": r[7],
                "last_health": json.loads(r[8]) if r[8] else None,
                "remote_addr": r[9],
            })
        return out
    finally:
        conn.close()


def db_stats(heavy: bool = True) -> dict:
    """Aggregate DB statistics.

    `heavy=False` skips the two statements that scan the whole sightings table
    (COUNT(*) and COUNT(DISTINCT address)). At 52M rows that is ~23 GB of reads
    and minutes of cold-cache startup time — for a banner line. The startup path
    uses the light mode; /stats keeps the exact numbers.
    """
    conn = connect(write=False)
    try:
        if heavy:
            total = conn.execute("SELECT COUNT(*) FROM sightings").fetchone()[0]
            devices = conn.execute("SELECT COUNT(DISTINCT address) FROM sightings").fetchone()[0]
        else:
            # rowid is AUTOINCREMENT, so max(id) tracks the row count.
            total = conn.execute("SELECT MAX(id) FROM sightings").fetchone()[0] or 0
            devices = None
        newest = conn.execute("SELECT MAX(seen_at) FROM sightings").fetchone()[0]
        # Event pipeline health: a collector that has stopped writing events is
        # invisible otherwise — "Recent events" just quietly grows stale.
        events_total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        newest_event = conn.execute("SELECT MAX(occurred_at) FROM events").fetchone()[0]
        present_now = conn.execute(
            "SELECT COUNT(*) FROM presence_state WHERE present = 1"
        ).fetchone()[0]
        # Motion pipeline health: a bridge that stops writing edges is invisible
        # otherwise — the room panel would just freeze on an old state.
        motion_total = conn.execute("SELECT COUNT(*) FROM motion_events").fetchone()[0]
        newest_motion = conn.execute("SELECT MAX(observed_at) FROM motion_events").fetchone()[0]
        bysensor = [
            {"sensor_id": r[0], "sightings": r[1], "devices": r[2], "last": r[3]}
            for r in conn.execute(
                """SELECT sensor_id, COUNT(*), COUNT(DISTINCT address), MAX(seen_at)
                   FROM sightings GROUP BY sensor_id ORDER BY COUNT(*) DESC"""
            )
        ] if heavy else []
        return {
            "total_sightings": total,
            "unique_devices": devices,
            "newest_sighting_at": newest,
            "newest_sighting_iso": (
                datetime.fromtimestamp(newest, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                if newest else None
            ),
            "events_total": events_total,
            "newest_event_at": newest_event,
            "newest_event_iso": (
                datetime.fromtimestamp(newest_event, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                if newest_event else None
            ),
            "devices_present_now": present_now,
            "motion_events_total": motion_total,
            "newest_motion_at": newest_motion,
            "newest_motion_iso": (
                datetime.fromtimestamp(newest_motion, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                if newest_motion else None
            ),
            "by_sensor": bysensor,
        }
    finally:
        conn.close()


# ---------------------------------------------------------------------------
#  HTTP
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "ble-collector/1.0"

    def log_message(self, format, *args):
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {self.address_string()} {format % args}", flush=True)

    def _send(self, status, payload):
        blob = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(blob)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(blob)
        except BrokenPipeError:
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path in ("/", "/health"):
                self._send(200, {"ok": True, "service": "ble-collector",
                                 "server_time": time.time()})
            elif path == "/sensors":
                self._send(200, {"ok": True, "sensors": sensor_registry()})
            elif path == "/stats":
                self._send(200, {"ok": True, **db_stats()})
            elif path == "/api/sites":
                # Compat shim: the homelab index probes /api/sites on every
                # registered endpoint. Answering it makes this service show up
                # as healthy without special-casing the index.
                self._send(200, {"ok": True, "name": "BLE Collector", "sites": []})
            else:
                self._send(404, {"ok": False, "error": "not found"})
        except Exception as exc:
            self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path not in ("/ingest", "/motion"):
            self._send(404, {"ok": False, "error": "not found"})
            return
        # Motion batches are tiny (a handful of edges); 64 KB is generous.
        cap = MAX_BODY if path == "/ingest" else 64 * 1024
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                self._send(400, {"ok": False, "error": "empty body"})
                return
            if length > cap:
                self._send(413, {"ok": False, "error": "body too large"})
                return
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError as exc:
                self._send(400, {"ok": False, "error": f"invalid JSON: {exc}"})
                return
            remote = self.client_address[0]
            if path == "/motion":
                status, payload = motion_ingest(body, remote)
            else:
                status, payload = ingest(body, remote)
            self._send(status, payload)
        except Exception as exc:
            self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})


def main():
    global DB_PATH

    ap = argparse.ArgumentParser(description="BLE Presence Collector")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8093)
    ap.add_argument("--db", default=str(DB_PATH))
    args = ap.parse_args()

    DB_PATH = Path(args.db)
    ensure_schema()

    started = time.time()
    stats = db_stats(heavy=False)
    print(f"BLE collector starting on {args.host}:{args.port}", flush=True)
    print(f"DB: {DB_PATH}", flush=True)
    print(f"  {stats['total_sightings']} sightings"
          f"{'' if stats['unique_devices'] is None else ', ' + format(stats['unique_devices'], ',') + ' devices'}"
          f" (ready in {time.time() - started:.1f}s)", flush=True)

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    stop_event = threading.Event()
    threading.Thread(
        target=event_sweeper, args=(stop_event,), daemon=True, name="event-sweeper"
    ).start()
    print(f"events: sweeper every {SWEEP_INTERVAL:.0f}s, away threshold {AWAY_SECONDS:.0f}s", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("shutting down", flush=True)
        stop_event.set()
        srv.shutdown()


if __name__ == "__main__":
    main()
