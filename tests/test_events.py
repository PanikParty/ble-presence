"""Presence transition events: 'appeared' at ingest, 'disappeared' by sweep.

Absence cannot be observed when data arrives, so the collector keeps per-device
presence state and a sweeper converts silence into exactly one departure event.
Run: /usr/bin/python3 -m unittest tests.test_events -v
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

_spec = importlib.util.spec_from_file_location("ble_collector", ROOT / "collector" / "collector.py")
assert _spec is not None and _spec.loader is not None
collector = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collector)

AWAY = collector.AWAY_SECONDS


class PresenceEvents(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        setattr(collector, "DB_PATH", Path(self._tmp.name) / "ble.db")
        # Tests exercise transitions, not the popularity filter, unless they set it.
        setattr(collector, "MIN_EVENT_SIGHTINGS", 1)
        collector.ensure_schema()

    def tearDown(self):
        self._tmp.cleanup()

    def ingest(self, addresses, sensor_id="s1"):
        batch = [{"address": a, "rssi": -60, "name": "tag"} for a in addresses]
        status, body = collector.ingest(
            {"sensor_id": sensor_id, "sensor_kind": "esphome-ble", "batch": batch, "health": {}},
            "127.0.0.1",
        )
        self.assertEqual(status, 200, body)

    def events(self, kind=None):
        c = sqlite3.connect(str(collector.DB_PATH))
        q = "select address, event_type, details from events"
        args = ()
        if kind:
            q += " where event_type = ?"
            args = (kind,)
        rows = c.execute(q + " order by id", args).fetchall()
        c.close()
        return rows

    def backdate(self, address, seconds):
        """Pretend this device was last seen `seconds` ago."""
        c = sqlite3.connect(str(collector.DB_PATH))
        c.execute(
            "update presence_log set last_seen = ? where address = ?",
            (time.time() - seconds, address),
        )
        c.commit()
        c.close()

    def present(self, address):
        c = sqlite3.connect(str(collector.DB_PATH))
        row = c.execute(
            "select present from presence_state where address = ?", (address,)
        ).fetchone()
        c.close()
        return None if row is None else row[0]

    # -- arrivals -----------------------------------------------------------
    def test_first_sighting_emits_appeared(self):
        self.ingest(["AA:BB:CC:DD:EE:01"])
        ev = self.events()
        self.assertEqual([(e[0], e[1]) for e in ev], [("AA:BB:CC:DD:EE:01", "appeared")])
        self.assertEqual(ev[0][2], "tag", "details should carry the device name")
        self.assertEqual(self.present("AA:BB:CC:DD:EE:01"), 1)

    def test_continuous_sightings_emit_nothing(self):
        self.ingest(["AA:BB:CC:DD:EE:02"])
        self.ingest(["AA:BB:CC:DD:EE:02"])
        self.ingest(["AA:BB:CC:DD:EE:02"])
        self.assertEqual(len(self.events()), 1, "a steady device must not re-announce")

    def test_returning_device_emits_appeared_again(self):
        self.ingest(["AA:BB:CC:DD:EE:03"])
        self.backdate("AA:BB:CC:DD:EE:03", AWAY + 60)
        self.ingest(["AA:BB:CC:DD:EE:03"])
        kinds = [e[1] for e in self.events()]
        self.assertEqual(kinds, ["appeared", "appeared"])

    # -- departures ---------------------------------------------------------
    def test_sweep_emits_disappeared_once_and_clears_presence(self):
        self.ingest(["AA:BB:CC:DD:EE:04"])
        conn = sqlite3.connect(str(collector.DB_PATH))
        try:
            # still within the away window: nothing should fire
            self.assertEqual(collector.sweep_once(conn, away_seconds=AWAY), [])
            self.backdate("AA:BB:CC:DD:EE:04", AWAY + 30)
            gone = collector.sweep_once(conn, away_seconds=AWAY)
            self.assertEqual([g[0] for g in gone], ["AA:BB:CC:DD:EE:04"])
            # second sweep must not re-report the same departure
            self.assertEqual(collector.sweep_once(conn, away_seconds=AWAY), [])
        finally:
            conn.close()
        self.assertEqual([e[1] for e in self.events()], ["appeared", "disappeared"])
        self.assertEqual(self.present("AA:BB:CC:DD:EE:04"), 0)

    def test_sweep_is_silent_for_devices_that_left_before_the_feature(self):
        # A device already silent when the feature ships was never watched leaving;
        # it must not generate a synthetic departure.
        c = sqlite3.connect(str(collector.DB_PATH))
        c.execute(
            """INSERT INTO presence_log (address, device_name, first_seen, last_seen,
                                         max_rssi, sighting_count)
               VALUES ('AA:BB:CC:DD:EE:05','old',?,?,-80,3)""",
            (time.time() - 86400, time.time() - 86400),
        )
        c.commit()
        c.close()
        collector.ensure_schema()          # seeds only currently-visible devices
        conn = sqlite3.connect(str(collector.DB_PATH))
        try:
            self.assertEqual(collector.sweep_once(conn, away_seconds=AWAY), [])
        finally:
            conn.close()
        self.assertEqual(self.events("disappeared"), [])

    def test_schema_seeds_devices_visible_right_now(self):
        c = sqlite3.connect(str(collector.DB_PATH))
        c.execute(
            """INSERT INTO presence_log (address, device_name, first_seen, last_seen,
                                         max_rssi, sighting_count)
               VALUES ('AA:BB:CC:DD:EE:06','visible',?,?,-70,1)""",
            (time.time() - 30, time.time() - 30),
        )
        c.commit()
        c.close()
        collector.ensure_schema()
        self.assertEqual(self.present("AA:BB:CC:DD:EE:06"), 1)

    def test_stats_expose_event_health(self):
        self.ingest(["AA:BB:CC:DD:EE:07"])
        s = collector.db_stats()
        self.assertEqual(s["events_total"], 1)
        self.assertIsNotNone(s["newest_event_at"])
        self.assertEqual(s["devices_present_now"], 1)

    # -- the popularity filter ---------------------------------------------
    def test_devices_without_history_are_not_tracked(self):
        # Rotating MACs arrive constantly; recording each one would bury the panel.
        setattr(collector, "MIN_EVENT_SIGHTINGS", 20)
        try:
            self.ingest(["AA:BB:CC:DD:EE:08"])
            self.assertEqual(self.events(), [], "a one-off MAC must not create an event")
            self.assertIsNone(self.present("AA:BB:CC:DD:EE:08"))

            # Promote it to a device with real history, then let it leave and return.
            c = sqlite3.connect(str(collector.DB_PATH))
            c.execute("update presence_log set sighting_count = 25 where address = 'AA:BB:CC:DD:EE:08'")
            c.commit()
            c.close()
            self.backdate("AA:BB:CC:DD:EE:08", AWAY + 60)
            self.ingest(["AA:BB:CC:DD:EE:08"])
            self.assertEqual([e[1] for e in self.events()], ["appeared"])
            self.assertEqual(self.present("AA:BB:CC:DD:EE:08"), 1)
        finally:
            setattr(collector, "MIN_EVENT_SIGHTINGS", 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
