"""Startup statistics must not scan the whole sightings table.

COUNT(*) and COUNT(DISTINCT address) over a 52M-row / 11.7 GB table cost ~23 GB
of reads and minutes of cold-cache startup, and the only consumer is a banner
line. The light mode keeps the banner honest (rowid tracks the row count) while
/stats keeps the exact figures.
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "collector"))

_spec = importlib.util.spec_from_file_location("ble_collector", ROOT / "collector" / "collector.py")
assert _spec is not None and _spec.loader is not None
collector = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collector)


class StartupStats(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        setattr(collector, "DB_PATH", Path(self._tmp.name) / "ble.db")
        collector.ensure_schema()
        for i in range(5):
            collector.ingest(
                {"sensor_id": "s1", "sensor_kind": "test",
                 "batch": [{"address": f"AA:BB:CC:DD:EE:0{i}", "rssi": -60}]},
                "127.0.0.1",
            )

    def tearDown(self):
        self._tmp.cleanup()

    def test_light_mode_reports_rows_without_the_heavy_scan(self):
        st = collector.db_stats(heavy=False)
        self.assertEqual(st["total_sightings"], 5)
        self.assertIsNone(st["unique_devices"])
        self.assertEqual(st["by_sensor"], [])

    def test_heavy_mode_is_unchanged(self):
        st = collector.db_stats()
        self.assertEqual(st["total_sightings"], 5)
        self.assertEqual(st["unique_devices"], 5)
        self.assertEqual(st["by_sensor"][0]["sensor_id"], "s1")

    def test_light_mode_still_reports_the_event_clocks(self):
        st = collector.db_stats(heavy=False)
        self.assertIn("newest_event_at", st)
        self.assertIn("motion_events_total", st)


if __name__ == "__main__":
    unittest.main()
