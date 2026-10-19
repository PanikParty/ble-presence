"""The sensors table carries two clocks, and they must never be conflated.

last_ingest_at — last POST received (includes empty "heartbeat health" batches)
last_data_at   — last POST that actually carried observations

Regression this file exists for: ESPHome bridges keep POSTing `batch: []` with
health while their own device is unreachable. The collector advanced
last_ingest_at on every POST and the dashboard rendered that as "last ingest
just now", so an offline EP1 looked like it was delivering data.
"""
import importlib.util
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "collector"))

_spec = importlib.util.spec_from_file_location(
    "ble_collector", ROOT / "collector" / "collector.py"
)
assert _spec is not None and _spec.loader is not None
collector = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collector)


class SensorClockSemantics(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        setattr(collector, "DB_PATH", Path(self._tmp.name) / "ble.db")
        collector.ensure_schema()

    def tearDown(self):
        self._tmp.cleanup()

    def ingest(self, batch, health=None, sensor_id="ep1-test"):
        status, body = collector.ingest(
            {
                "sensor_id": sensor_id,
                "sensor_kind": "esphome-ble",
                "batch": batch,
                "health": health or {},
            },
            "127.0.0.1",
        )
        self.assertEqual(status, 200, body)
        return body

    def registry_row(self, sensor_id="ep1-test"):
        rows = [s for s in collector.sensor_registry() if s["sensor_id"] == sensor_id]
        self.assertTrue(rows, f"{sensor_id} missing from registry")
        return rows[0]

    # -- the bug ------------------------------------------------------------
    def test_heartbeat_does_not_advance_the_data_clock(self):
        self.ingest([{"address": "AA:BB:CC:DD:EE:01", "rssi": -60}])
        before = self.registry_row()
        self.assertIsNotNone(before["last_data_at"])
        data_at = before["last_data_at"]

        time.sleep(0.15)
        for _ in range(3):
            self.ingest([], {"connected": False, "discovering": False, "stale": True})
        after = self.registry_row()

        self.assertEqual(
            after["last_data_at"], data_at, "an empty heartbeat batch moved the data clock"
        )
        self.assertGreater(
            after["last_ingest_at"], data_at, "the contact clock should still advance"
        )
        self.assertIsNotNone(after["seconds_since_data"])
        self.assertGreaterEqual(
            after["seconds_since_data"], before["seconds_since_data"]
        )
        self.assertLess(after["seconds_since_ingest"], after["seconds_since_data"] + 1e-6)

    def test_data_batch_advances_the_data_clock(self):
        self.ingest([{"address": "AA:BB:CC:DD:EE:02", "rssi": -70}])
        first = self.registry_row()["last_data_at"]
        time.sleep(0.02)
        self.ingest([{"address": "AA:BB:CC:DD:EE:03", "rssi": -55}])
        second = self.registry_row()["last_data_at"]
        self.assertGreater(second, first)

    def test_sensor_that_never_delivered_has_no_data_clock(self):
        self.ingest([], {"connected": False, "discovering": False, "stale": True})
        row = self.registry_row()
        self.assertIsNone(row["last_data_at"])
        self.assertIsNone(row["seconds_since_data"])
        self.assertTrue(row["data_stale"])
        # ...while the contact clock is fresh, which is exactly the trap.
        self.assertFalse(row["stale"])
        self.assertLess(row["seconds_since_ingest"], 5)

    def test_data_stale_flag_follows_the_data_clock_threshold(self):
        self.ingest([{"address": "AA:BB:CC:DD:EE:04", "rssi": -65}])
        row = self.registry_row()
        self.assertFalse(row["data_stale"])
        self.assertEqual(row["data_stale_after_seconds"], 900)

    # -- migration ----------------------------------------------------------
    def test_migration_backfills_data_clock_from_sightings(self):
        # Simulate a pre-fix DB: the column does not exist yet.
        conn = sqlite3.connect(str(collector.DB_PATH))
        conn.execute("ALTER TABLE sensors DROP COLUMN last_data_at")
        old_sighting = time.time() - 3 * 86400
        conn.execute(
            """INSERT INTO sightings
               (sensor_id, address, name, rssi, seen_at, received_at)
               VALUES ('ep1-test','AA:BB:CC:DD:EE:05','',-60,?,?)""",
            (old_sighting, old_sighting),
        )
        conn.execute(
            """INSERT INTO sensors
               (sensor_id, sensor_kind, first_seen_at, last_seen_at, last_ingest_at,
                total_sightings, total_batches, last_health, remote_addr)
               VALUES ('ep1-test','esphome-ble',?,?,?,1,1,'{}','127.0.0.1')""",
            (old_sighting, time.time(), time.time()),
        )
        conn.commit()
        conn.close()

        collector.ensure_schema()
        row = self.registry_row()

        self.assertAlmostEqual(row["last_data_at"], old_sighting, places=3)
        self.assertGreater(row["seconds_since_data"], 2 * 86400)
        self.assertTrue(row["data_stale"])
        # The heartbeat-polluted ingest clock stays fresh; that is the point.
        self.assertFalse(row["stale"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
