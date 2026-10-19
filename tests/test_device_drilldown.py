"""Regression: /api/device must report per-receiver values, never blended.

RSSI is only meaningful inside a single receiver, so the drill-in has to keep
each sensor's numbers separate and label which sensor produced each row. These
tests pin that contract (and the 404 shape for a device outside the window).

Run with the dashboard venv (needs fastapi + httpx):
    /opt/ble-dash/.venv/bin/python -m unittest discover -s tests -v
"""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

_TMP = tempfile.TemporaryDirectory()
_DB = Path(_TMP.name) / "ble.db"

_TABLES = """
CREATE TABLE sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sensor_id TEXT NOT NULL DEFAULT 'unknown',
    address TEXT NOT NULL, name TEXT DEFAULT '',
    rssi INTEGER NOT NULL, seen_at REAL NOT NULL, received_at REAL NOT NULL,
    tx_power INTEGER, manufacturer_data TEXT DEFAULT '', service_uuids TEXT DEFAULT ''
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT NOT NULL,
    event_type TEXT NOT NULL, details TEXT DEFAULT '', occurred_at REAL NOT NULL
);
CREATE TABLE presence_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT NOT NULL,
    device_name TEXT DEFAULT '', first_seen REAL NOT NULL, last_seen REAL NOT NULL,
    max_rssi INTEGER DEFAULT -127, sighting_count INTEGER DEFAULT 0
);
"""


def _build_db() -> None:
    c = sqlite3.connect(str(_DB))
    c.executescript(_TABLES)
    now = time.time()
    rows = [
        # the same stationary tag, heard by two receivers at very different levels
        ("alpha", "AA:BB:CC:DD:EE:FF", "Tag", -50, now - 10, now - 10, None, "acme1", ""),
        ("alpha", "AA:BB:CC:DD:EE:FF", "Tag", -55, now - 5, now - 5, None, "acme1", ""),
        ("beta", "AA:BB:CC:DD:EE:FF", "Tag", -88, now - 8, now - 6, -4, "beef", "0000fff0"),
        ("alpha", "11:22:33:44:55:66", "Other", -70, now - 60, now - 60, None, "", ""),
    ]
    c.executemany(
        """INSERT INTO sightings
           (sensor_id, address, name, rssi, seen_at, received_at, tx_power,
            manufacturer_data, service_uuids)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    c.commit()
    c.close()


_build_db()
os.environ["BLE_DB"] = str(_DB)
os.environ["BLE_HEALTH"] = str(Path(_TMP.name) / "health.json")

_spec = importlib.util.spec_from_file_location("ble_dash_app", ROOT / "dashboard" / "app.py")
assert _spec is not None and _spec.loader is not None
dash = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dash)

from fastapi.testclient import TestClient  # noqa: E402  (import after env is set)


class DeviceDrilldown(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(dash.app)

    def get(self, address, **params):
        return self.client.get("/api/device", params={"address": address, **params})

    def test_per_sensor_values_stay_separate(self):
        r = self.get("aa:bb:cc:dd:ee:ff", hours=24)  # lower-case input, upper-cased back
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["address"], "AA:BB:CC:DD:EE:FF")
        self.assertTrue(d["available"])

        by = {s["sensor_id"]: s for s in d["sensors"]}
        self.assertEqual(set(by), {"alpha", "beta"})
        self.assertEqual(by["alpha"]["sightings"], 2)
        self.assertEqual(by["alpha"]["last_rssi"], -55)
        self.assertEqual(by["alpha"]["best_rssi"], -50)
        self.assertEqual(by["alpha"]["worst_rssi"], -55)
        self.assertEqual(by["beta"]["last_rssi"], -88)
        # the receivers disagree, and neither is blended into the other
        self.assertNotEqual(by["alpha"]["avg_rssi"], by["beta"]["avg_rssi"])
        # per-receiver payload values are reported as that receiver saw them
        self.assertEqual(by["alpha"]["manufacturer_data"], "acme1")
        self.assertEqual(by["beta"]["manufacturer_data"], "beef")
        self.assertEqual(by["beta"]["service_uuids"], "0000fff0")
        self.assertEqual(by["beta"]["last_tx_power"], -4)

    def test_recent_rows_name_the_observing_sensor(self):
        d = self.get("AA:BB:CC:DD:EE:FF", hours=24, limit=10).json()
        self.assertEqual(len(d["recent"]), 3)
        # newest first, each row attributed to the sensor that recorded it
        self.assertEqual(d["recent"][0]["sensor_id"], "alpha")
        self.assertEqual(d["recent"][1]["sensor_id"], "beta")
        self.assertEqual(d["recent"][1]["rssi"], -88)
        self.assertEqual(d["recent"][1]["received_lag_s"], 2.0)
        self.assertTrue(all(r["seen_at_iso"] for r in d["recent"]))

    def test_totals_span_all_time_while_sensors_respect_the_window(self):
        d = self.get("AA:BB:CC:DD:EE:FF", hours=24).json()
        self.assertEqual(d["totals"]["sightings_all_time"], 3)
        self.assertEqual(d["totals"]["sightings_in_window"], 3)
        self.assertEqual(d["totals"]["sensors_in_window"], 2)

    def test_unknown_device_is_404_and_explicitly_unavailable(self):
        r = self.get("DE:AD:BE:EF:00:01", hours=24)
        self.assertEqual(r.status_code, 404)
        d = r.json()
        self.assertFalse(d["available"])
        self.assertEqual(d["sensors"], [])
        self.assertIn("no sightings", d["error"])

    def test_detail_panel_is_rendered_inside_the_table_not_after_it(self):
        """Guard the layout bug: the panel must expand as a row, not below 200 rows.

        The first implementation put a container after #devwrap, which placed the
        opened panel ~8,000 px below the fold — the click worked but the user saw
        nothing happen. Assert the page ships the inline row template and no
        page-level #devdetail container.
        """
        html = self.client.get("/").text
        self.assertIn("tr.detailrow", html)
        self.assertIn('colspan="7"', html)
        self.assertNotIn('<div id="devdetail"></div>', html)
        # the expanded row is concatenated straight after its own row
        self.assertIn("return head + detail;", html)


    def test_device_table_headers_are_sortable(self):
        """Every Devices column must ship as a keyboard-operable sort control."""
        html = self.client.get("/").text
        self.assertIn("function sortedDevices(", html)
        self.assertIn("function applySort(", html)
        self.assertIn("aria-sort", html)
        self.assertIn('data-sort="${c.id}"', html)  # headers are rendered from DEVICE_COLS
        for col in ("device", "address", "signal", "best", "avg", "sightings", "last"):
            self.assertIn(f"id:'{col}'", html, f"missing sortable column: {col}")
        # the drill-in has to survive a re-sort, i.e. be emitted inside the row map
        self.assertIn("return head + detail;", html)


class SensorCoverage(unittest.TestCase):
    """Unique-device accounting: who hears something nobody else hears."""

    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(dash.app)

    def setUp(self):
        dash._COVERAGE_CACHE.clear()   # these assertions must not read a cached window

    def test_unique_counts_are_per_sensor_and_never_blended(self):
        d = self.client.get("/api/sensor-coverage", params={"hours": 24}).json()
        self.assertTrue(d["available"])
        # alpha hears the shared tag and 11:22:..; beta hears only the shared tag
        self.assertEqual(d["sensors"]["alpha"], {"devices": 2, "unique_devices": 1})
        self.assertEqual(d["sensors"]["beta"], {"devices": 1, "unique_devices": 0})
        self.assertEqual(d["devices_total"], 2)

    def test_window_is_honoured_and_zero_means_all_time(self):
        con = sqlite3.connect(str(_DB))
        con.execute(
            """insert into sightings (sensor_id,address,name,rssi,seen_at,received_at)
               values ('gamma','DE:AD:00:00:00:01','',-70,?,?)""",
            (time.time() - 7200, time.time() - 7200),
        )
        con.commit()
        con.close()

        recent = self.client.get("/api/sensor-coverage", params={"hours": 1}).json()
        self.assertNotIn("gamma", recent["sensors"], "2h-old sighting leaked into a 1h window")

        dash._COVERAGE_CACHE.clear()
        alltime = self.client.get("/api/sensor-coverage", params={"hours": 0}).json()
        self.assertEqual(alltime["window_hours"], 0)
        self.assertEqual(alltime["sensors"]["gamma"]["unique_devices"], 1)

    def test_every_windowed_endpoint_accepts_all_time(self):
        # The All button used to send no hours at all, so each endpoint silently
        # served its 24h default. hours=0 must be accepted and mean "everything".
        for path in (
            "/api/summary",
            "/api/devices",
            "/api/events",
            "/api/timeline",
            "/api/device?address=AA:BB:CC:DD:EE:FF",
        ):
            sep = "&" if "?" in path else "?"
            r = self.client.get(f"{path}{sep}hours=0")
            self.assertEqual(r.status_code, 200, f"{path} rejected hours=0: {r.text[:120]}")

    def test_arrivals_counts_the_event_type_the_writer_actually_stores(self):
        con = sqlite3.connect(str(_DB))
        con.execute(
            """insert into events (address, event_type, details, occurred_at)
               values ('AA:BB:CC:DD:EE:FF','appeared','',?)""",
            (time.time() - 60,),
        )
        con.commit()
        con.close()
        d = self.client.get("/api/summary", params={"hours": 24}).json()
        self.assertGreaterEqual(d["arrivals"], 1, "arrivals ignored event_type='appeared'")


class SensorVerdict(unittest.TestCase):
    """The verdict must survive lying health payloads.

    Two concrete failures seen live: a power-cut EP1 whose bridge kept reporting
    connected:true for ~150 s, and the general case of a bridge process that dies
    while its last payload still claims everything is fine.
    """

    def v(self, **row):
        base = {"sensor_id": "x", "seconds_since_data": 1.0, "stale": False}
        base.update(row)
        return dash.sensor_verdict(base)

    def test_healthy_when_everything_agrees(self):
        verdict, reason = self.v(last_health={"connected": True, "discovering": True, "stale": False})
        self.assertEqual(verdict, "HEALTHY")
        self.assertEqual(reason, "")

    def test_offline_when_bridge_reports_device_unreachable(self):
        verdict, _ = self.v(last_health={"connected": False, "discovering": False, "stale": True})
        self.assertEqual(verdict, "OFFLINE")

    def test_stalled_when_health_claims_connected_but_data_is_silent(self):
        verdict, reason = self.v(
            seconds_since_data=400.0,
            last_health={"connected": True, "discovering": True, "stale": False},
        )
        self.assertEqual(verdict, "STALLED")
        self.assertIn("nothing has been observed", reason)

    def test_stalled_when_the_process_stops_checking_in_even_if_health_looks_fine(self):
        verdict, reason = self.v(
            stale=True,  # contact clock: no POST for >3 min
            seconds_since_data=400.0,
            last_health={"connected": True, "discovering": True, "stale": False},
        )
        self.assertEqual(verdict, "STALLED")
        self.assertIn("No check-in", reason)

    def test_wedged_outranks_everything(self):
        verdict, _ = self.v(last_health={"wedged": True, "connected": False})
        self.assertEqual(verdict, "WEDGED")

    def test_quiet_is_not_stalled_while_within_the_sensor_threshold(self):
        verdict, _ = self.v(
            seconds_since_data=90.0,
            last_health={"connected": True, "discovering": True, "stale": True},
        )
        self.assertEqual(verdict, "QUIET")

    def test_bluez_long_silence_is_quiet_not_stalled(self):
        # A BlueZ sensor reports no "connected" field; a long gap is flagged but
        # not called a fault (g9 idles for minutes between catches).
        verdict, reason = self.v(
            seconds_since_data=700.0,
            last_health={"discovering": True, "stale": False},
        )
        self.assertEqual(verdict, "QUIET")
        self.assertIn("No observations", reason)

    def test_mid_reconnect_flag_gap_does_not_flap_a_delivering_node(self):
        # Observed live: one batch reported discovering:false while the bridge was
        # reconnecting, and a node with data 1.8s old flashed STALLED. Data wins.
        verdict, _ = self.v(
            seconds_since_data=1.8,
            last_health={"connected": True, "discovering": False, "stale": True},
        )
        self.assertEqual(verdict, "HEALTHY")

    def test_discovery_off_with_no_data_is_still_stalled(self):
        verdict, reason = self.v(
            seconds_since_data=400.0,
            last_health={"connected": True, "discovering": False, "stale": False},
        )
        self.assertEqual(verdict, "STALLED")
        self.assertIn("Discovery", reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
