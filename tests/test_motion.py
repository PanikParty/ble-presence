"""Motion/presence history: ingest, state machine, and the dashboard's rollup.

The EP1s report mmWave (presence) and PIR (motion) as binary sensors. The bridge
turns state messages into transitions, the collector stores them append-only
plus a current-state row per (room, entity), and the dashboard derives how long
each room was occupied inside the selected window.

Run: /opt/ble-dash/.venv/bin/python -m unittest tests.test_motion -v
"""
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "collector"))
sys.path.insert(0, str(ROOT / "dashboard"))

_spec = importlib.util.spec_from_file_location("ble_collector", ROOT / "collector" / "collector.py")
assert _spec is not None and _spec.loader is not None
collector = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collector)

_tmp_dir = tempfile.TemporaryDirectory()
DB = Path(_tmp_dir.name) / "ble.db"
setattr(collector, "DB_PATH", DB)
os.environ["BLE_DB"] = str(DB)

_dspec = importlib.util.spec_from_file_location("ble_dash_app", ROOT / "dashboard" / "app.py")
dash = importlib.util.module_from_spec(_dspec)
_dspec.loader.exec_module(dash)


class MotionIngest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        setattr(collector, "DB_PATH", Path(self._tmp.name) / "ble.db")
        collector.ensure_schema()
        setattr(dash, "DB_PATH", collector.DB_PATH)

    def tearDown(self):
        self._tmp.cleanup()

    def motion(self, batch, sensor_id="ep1-office"):
        return collector.motion_ingest(
            {"sensor_id": sensor_id, "sensor_kind": "esphome-motion", "batch": batch},
            "127.0.0.1",
        )

    def rows(self):
        c = sqlite3.connect(str(collector.DB_PATH))
        r = c.execute(
            "select sensor_id, entity, state, observed_at from motion_events order by id"
        ).fetchall()
        c.close()
        return r

    def state(self):
        c = sqlite3.connect(str(collector.DB_PATH))
        r = c.execute("select entity, state, since from motion_state order by entity").fetchall()
        c.close()
        return r

    def test_edge_is_stored_and_state_mirrors_it(self):
        now = time.time()
        status, body = self.motion([
            {"entity": "mmwave", "state": True, "observed_at": now - 5},
            {"entity": "pir", "state": 0, "observed_at": now - 5},
        ])
        self.assertEqual(status, 200, body)
        self.assertEqual(body["accepted"], 2)
        self.assertEqual(len(self.rows()), 2)
        st = {e: (s, round(now - f)) for e, s, f in self.state()}
        self.assertEqual(st["mmwave"][0], 1)
        self.assertEqual(st["pir"][0], 0)
        self.assertEqual(st["mmwave"][1], 5)          # since == the transition

    def test_repeated_value_does_not_advance_since(self):
        """A bridge restart re-reports current state; that is not a new edge."""
        t0 = time.time() - 600
        self.motion([{"entity": "mmwave", "state": 1, "observed_at": t0}])
        first_since = self.state()[0][2]
        self.motion([{"entity": "mmwave", "state": 1, "observed_at": time.time()}])
        since_after = self.state()[0][2]
        self.assertAlmostEqual(first_since, since_after, delta=0.001)

    def test_toggle_records_two_edges(self):
        t0 = time.time() - 100
        self.motion([{"entity": "mmwave", "state": 1, "observed_at": t0}])
        self.motion([{"entity": "mmwave", "state": 0, "observed_at": t0 + 60}])
        rows = self.rows()
        self.assertEqual([r[2] for r in rows], [1, 0])
        self.assertEqual(self.state()[0][1], 0)

    def test_unknown_entity_rejected(self):
        status, body = self.motion([{"entity": "temperature", "state": 1}])
        self.assertEqual(status, 400)
        self.assertIn("unknown entity", body["error"])

    def test_absent_sensor_id_rejected(self):
        status, _ = collector.motion_ingest({"batch": []}, "127.0.0.1")
        self.assertEqual(status, 400)

    def test_bool_and_int_states_are_equivalent(self):
        self.motion([{"entity": "pir", "state": False, "observed_at": time.time()}])
        self.motion([{"entity": "pir", "state": 1, "observed_at": time.time()}])
        self.assertEqual([r[2] for r in self.rows()], [0, 1])


class MotionRollup(unittest.TestCase):
    """The dashboard reports how long each room was occupied in the window."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        setattr(collector, "DB_PATH", Path(self._tmp.name) / "ble.db")
        collector.ensure_schema()
        setattr(dash, "DB_PATH", collector.DB_PATH)
        self.now = time.time()
        self.hours = 6
        self.since = self.now - self.hours * 3600

    def tearDown(self):
        self._tmp.cleanup()

    def add(self, entity, state, ts, sensor="ep1-office"):
        collector.motion_ingest({"sensor_id": sensor,
                                 "batch": [{"entity": entity, "state": state, "observed_at": ts}]},
                                "127.0.0.1")

    def rollup(self):
        resp = dash.api_motion(hours=self.hours)
        return json.loads(resp.body)

    def test_occupied_counts_inside_the_window(self):
        # present 2h -> 1h clear -> present until now
        self.add("mmwave", 1, self.since + 600)
        self.add("mmwave", 0, self.since + 3600)
        self.add("mmwave", 1, self.since + 7200)
        data = self.rollup()
        room = data["rooms"][0]
        expect = 3000 + (self.now - (self.since + 7200))
        self.assertAlmostEqual(room["occupied_seconds"], expect, delta=5)
        self.assertEqual(room["mmwave"], 1)
        self.assertEqual(room["mmwave_edges"], 3)

    def test_presence_open_before_the_window_still_counts(self):
        """A room already occupied when the window starts must not read as empty."""
        self.add("mmwave", 1, self.since - 3600)     # one hour BEFORE the window
        data = self.rollup()
        room = data["rooms"][0]
        self.assertAlmostEqual(room["occupied_seconds"], self.hours * 3600, delta=5)
        self.assertEqual(room["occupied_pct"], 100.0)

    def test_room_with_no_edges_is_listed_empty_not_missing(self):
        c = sqlite3.connect(str(collector.DB_PATH))
        c.execute("""insert into sensors (sensor_id, sensor_kind, first_seen_at, last_seen_at)
                     values ('ep1-garage','esphome-motion',?,?)""", (self.now, self.now))
        c.commit()
        c.close()
        data = self.rollup()
        gar = [r for r in data["rooms"] if r["sensor_id"] == "ep1-garage"][0]
        self.assertIsNone(gar["mmwave"])
        self.assertEqual(gar["occupied_seconds"], 0.0)

    def test_missing_tables_degrade_instead_of_500(self):
        setattr(dash, "DB_PATH", Path(self._tmp.name) / "empty.db")
        sqlite3.connect(str(dash.DB_PATH)).close()
        resp = dash.api_motion(hours=24)
        data = json.loads(resp.body)
        self.assertFalse(data["available"])
        self.assertIn("motion tables missing", data["error"])

    def test_held_falls_back_to_mmwave_when_occupancy_never_transitions(self):
        """These units latch `occupancy`; a hold time off a constant is a lie."""
        self.add("occupancy", 1, self.since + 600)        # one snapshot, never clears
        self.add("mmwave", 1, self.since + 1800)
        self.add("mmwave", 0, self.since + 2400)
        self.add("mmwave", 1, self.since + 3000)          # mmWave really transitions
        room = self.rollup()["rooms"][0]
        self.assertEqual(room["occupancy"], 1)
        self.assertEqual(room["occupancy_edges"], 1)
        # Held must follow the mmWave transition, not the frozen occupancy flag.
        self.assertAlmostEqual(room["since_seconds"], self.now - (self.since + 3000), delta=5)

    def test_held_prefers_occupancy_when_it_does_transition(self):
        self.add("occupancy", 0, self.since + 600)
        self.add("occupancy", 1, self.since + 1200)
        self.add("mmwave", 1, self.since + 3000)
        room = self.rollup()["rooms"][0]
        self.assertAlmostEqual(room["since_seconds"], self.now - (self.since + 1200), delta=5)
        self.assertEqual(room["occupancy_edges"], 2)


if __name__ == "__main__":
    unittest.main()
