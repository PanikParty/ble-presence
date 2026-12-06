"""Bridge side of motion capture: entity discovery, edge dedupe, flush ack."""
import asyncio
import types
import unittest

from bridge import Bridge, MOTION_ENTITIES


def make_args(**kw):
    a = types.SimpleNamespace(host='h', sensor_id='ep1-test', collector='http://c:8093/ingest',
                              duration=0, min_interval=10, live=False, motion_url='')
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def state(key, value, missing=False):
    return types.SimpleNamespace(key=key, state=value, missing_state=missing)


class MotionWatcher(unittest.TestCase):
    def setUp(self):
        self.b = Bridge(make_args())
        # The firmware assigns keys; wire them the way _wire_motion does.
        self.b.motion_keys = {1662846680: 'mmwave', 1115118798: 'pir', 1263039176: 'occupancy'}

    def test_url_is_derived_from_collector(self):
        self.assertEqual(self.b._motion_url(), 'http://c:8093/motion')

    def test_explicit_url_wins(self):
        b = Bridge(make_args(motion_url='http://other/motion'))
        self.assertEqual(b._motion_url(), 'http://other/motion')

    def test_transitions_queue_and_repeats_are_ignored(self):
        self.b._on_state(state(1662846680, True))
        self.b._on_state(state(1662846680, True))     # ESPHome re-send
        self.b._on_state(state(1662846680, False))
        self.assertEqual([r['state'] for r in self.b.motion_q], [1, 0])
        self.assertEqual(self.b.motion_last['mmwave'], 0)

    def test_unknown_entity_and_non_bool_ignored(self):
        self.b._on_state(state(999, True))            # not a motion entity
        self.b._on_state(types.SimpleNamespace(key=1662846680, state=3.5))
        self.b._on_state(state(1662846680, True, missing=True))
        self.assertEqual(len(self.b.motion_q), 0)

    def test_flush_removes_acked_edges(self):
        self.b._on_state(state(1115118798, True))
        self.b._on_state(state(1115118798, False))
        ok = asyncio.run(self.b._flush_motion())
        self.assertTrue(ok)
        self.assertEqual(len(self.b.motion_q), 0)
        # dry-run (live=False) acks without counting sent — the counter is a
        # delivery figure, not a queue figure.
        self.assertEqual(self.b.motion_sent, 0)
        self.assertIsNotNone(self.b.motion_last_ok)

    def test_health_reports_motion_separately(self):
        self.b._on_state(state(1263039176, True))
        h = self.b._health()
        self.assertIn('motion', h)
        self.assertEqual(h['motion']['last'], {'occupancy': 1})
        self.assertEqual(h['motion']['entities'], ['mmwave', 'occupancy', 'pir'])
        self.assertTrue(h['stale'])                   # BLE stale is independent

    def test_entity_names_match_the_firmware(self):
        self.assertEqual(set(MOTION_ENTITIES), {'mmwave', 'pir', 'occupancy'})


if __name__ == '__main__':
    unittest.main()
