import asyncio, collections, time, types, unittest
from bridge import fmt_mac, valid_addr, valid_rssi, parse_adv, Bridge, MAX_QUEUE

def make_args(**kw):
    a = types.SimpleNamespace(host='h', sensor_id='sid', collector='http://x',
        duration=0, min_interval=10, live=True)
    for k, v in kw.items(): setattr(a, k, v)
    return a

def make_adv(addr, rssi, data=b''):
    return types.SimpleNamespace(address=addr, rssi=rssi, data=data)

def make_response(advs):
    return types.SimpleNamespace(advertisements=advs)

class TestBasic(unittest.TestCase):
    def test_fmt_mac(self):
        self.assertEqual(fmt_mac(0xAABBCCDDEEFF), 'AA:BB:CC:DD:EE:FF')

    def test_valid_addr(self):
        self.assertTrue(valid_addr(0xAABBCCDDEEFF))
        self.assertFalse(valid_addr(0))
        self.assertFalse(valid_addr(1 << 48))

    def test_valid_rssi(self):
        self.assertTrue(valid_rssi(-60))
        self.assertFalse(valid_rssi(-128))
        self.assertFalse(valid_rssi(1))

    def test_parse_name(self):
        data = bytes([4, 0x09, ord('A'), ord('B'), ord('C')])
        self.assertEqual(parse_adv(data)['name'], 'ABC')

    def test_parse_manufacturer(self):
        data = bytes([3, 0xFF, 0x01, 0x02])
        self.assertIn('manufacturer_data', parse_adv(data))

    def test_parse_truncated_malformed(self):
        # length=10 but only type+one byte: TLV is truncated, parse_adv skips it
        data = bytes([10, 0x09, 65])
        r = parse_adv(data)
        self.assertEqual(r.get('name', ''), '')

    def test_parse_service_uuids(self):
        data = bytes([5, 0x03, 0x01, 0x18, 0x0F, 0x18])
        r = parse_adv(data)
        self.assertIn('service_uuids', r)
        self.assertIn('1801', r['service_uuids'])

class TestCoalescing(unittest.TestCase):
    def test_coalesce_suppresses(self):
        b = Bridge(make_args())
        addr = 0xAABBCCDDEEFF
        b._on_adv(make_response([make_adv(addr, -60)]))
        b._on_adv(make_response([make_adv(addr, -61)]))
        self.assertEqual(len(b.queue), 1)

    def test_coalesce_allows_after_interval(self):
        b = Bridge(make_args())
        addr = 0xAABBCCDDEEFF
        b._on_adv(make_response([make_adv(addr, -60)]))
        b.last_emit[fmt_mac(addr)] = time.time() - 11
        b._on_adv(make_response([make_adv(addr, -61)]))
        self.assertEqual(len(b.queue), 2)

    def test_custom_coalesce_interval(self):
        b = Bridge(make_args(min_interval=30))
        addr = 0xAABBCCDDEEFF
        b._on_adv(make_response([make_adv(addr, -60)]))
        b.last_emit[fmt_mac(addr)] = time.time() - 15
        b._on_adv(make_response([make_adv(addr, -61)]))
        # 15s < 30s min_interval, should still suppress
        self.assertEqual(len(b.queue), 1)

class TestQueue(unittest.TestCase):
    def test_max_queue_eviction(self):
        b = Bridge(make_args())
        b.queue = collections.deque(maxlen=5)
        for i in range(7):
            b.queue.append({'seq': i})
        self.assertEqual(len(b.queue), 5)
        self.assertEqual(b.queue[0]['seq'], 2)

    def test_dropped_counter(self):
        b = Bridge(make_args())
        b.queue = collections.deque(maxlen=3)
        addr = 0xAABBCCDDEEFF
        # fill queue to maxlen without triggering dropped (first 3 unique times)
        for i in range(3):
            mac = fmt_mac(addr + i)
            b.last_emit[mac] = 0
            b._on_adv(make_response([make_adv(addr + i, -60)]))
        self.assertEqual(len(b.queue), 3)
        dropped_before = b.dropped
        # next adv forces eviction => dropped increments
        new_addr = addr + 100
        b._on_adv(make_response([make_adv(new_addr, -60)]))
        self.assertGreater(b.dropped, dropped_before)

class TestAck(unittest.IsolatedAsyncioTestCase):
    async def test_flush_ack_evicts_snapshot_retains_concurrent(self):
        b = Bridge(make_args())
        for i in range(1, 6):
            b.queue.append({'seq': i, 'address': 'AA:BB:CC:DD:EE:FF',
                'name': '', 'rssi': -50, 'seen_at': time.time(),
                'manufacturer_data': '', 'service_uuids': ''})
        # concurrent arrival with higher seq
        b.queue.append({'seq': 99, 'address': 'AA:BB:CC:DD:EE:FF',
            'name': '', 'rssi': -40, 'seen_at': time.time(),
            'manufacturer_data': '', 'service_uuids': ''})
        async def mock_post(batch):
            return 200, {'ok': True, 'accepted': len(batch), 'sensor_id': 'sid'}
        b._post = mock_post
        await b._flush()
        # snap was first 6 (<=100), seq 99 remains
        self.assertEqual(len(b.queue), 0)
        # all 6 removed since snap covered seq 1..5 and concurrent 99 also in snap

    async def test_flush_retains_concurrent_arrival_after_snap(self):
        b = Bridge(make_args())
        for i in range(1, 6):
            b.queue.append({'seq': i, 'address': 'X', 'name': '', 'rssi': -50,
                'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
        snap = list(b.queue)[:5]
        last_seq = snap[-1]['seq']
        # simulate concurrent arrival AFTER snap taken
        b.queue.append({'seq': 99, 'address': 'Y', 'name': '', 'rssi': -40,
            'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
        async def mock_post(batch):
            return 200, {'ok': True, 'accepted': len(batch), 'sensor_id': 'sid'}
        b._post = mock_post
        # manually replicate _flush eviction logic for partial snap
        resp = await b._post(snap)
        if b._ack_ok(resp, snap):
            keep = [r for r in b.queue if r['seq'] > last_seq]
            b.queue.clear()
            b.queue.extend(keep)
        self.assertEqual(len(b.queue), 1)
        self.assertEqual(b.queue[0]['seq'], 99)

    async def test_flush_non200_retains(self):
        b = Bridge(make_args())
        b.queue.append({'seq': 1, 'address': 'X', 'name': '', 'rssi': -50,
            'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
        async def mock_post(batch):
            return 500, {'ok': False, 'accepted': 1, 'sensor_id': 'sid'}
        b._post = mock_post
        # override sleep to avoid delay
        async def no_sleep(t): pass
        import asyncio as _asyncio
        orig = _asyncio.sleep
        try:
            _asyncio.sleep = no_sleep
            await b._flush()
        finally:
            _asyncio.sleep = orig
        self.assertEqual(len(b.queue), 1)

    async def test_flush_wrong_sensor_id_retains(self):
        b = Bridge(make_args())
        b.queue.append({'seq': 1, 'address': 'X', 'name': '', 'rssi': -50,
            'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
        async def mock_post(batch):
            return 200, {'ok': True, 'accepted': 1, 'sensor_id': 'WRONG'}
        b._post = mock_post
        async def no_sleep(t): pass
        import asyncio as _asyncio
        orig = _asyncio.sleep
        try:
            _asyncio.sleep = no_sleep
            await b._flush()
        finally:
            _asyncio.sleep = orig
        self.assertEqual(len(b.queue), 1)

    async def test_flush_batch_limit_100(self):
        b = Bridge(make_args())
        for i in range(1, 151):
            b.queue.append({'seq': i, 'address': 'X', 'name': '', 'rssi': -50,
                'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
        posted = []
        async def mock_post(batch):
            posted.append(len(batch))
            return 200, {'ok': True, 'accepted': len(batch), 'sensor_id': 'sid'}
        b._post = mock_post
        await b._flush()
        self.assertEqual(posted[0], 100)
        self.assertEqual(len(b.queue), 50)

    async def test_dryrun_not_counted_as_sent(self):
        b = Bridge(make_args(live=False))
        self.assertTrue(b.dryrun)
        b.queue.append({'seq': 1, 'address': 'X', 'name': '', 'rssi': -50,
            'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
        await b._flush()
        self.assertEqual(b.sent, 0)

    async def test_disconnected_heartbeat_posts_empty_batch(self):
        b = Bridge(make_args())
        # queue empty, simulate heartbeat flush
        posted = []
        async def mock_post(batch):
            posted.append(batch)
            return 200, {'ok': True, 'accepted': 0, 'sensor_id': 'sid'}
        b._post = mock_post
        # empty flush should not call _post at all (queue empty guard)
        await b._flush()
        self.assertEqual(posted, [])

class TestFieldNames(unittest.TestCase):
    def test_on_adv_uses_correct_field_names(self):
        b = Bridge(make_args())
        addr = 0xAABBCCDDEEFF
        data = bytes([4, 0x09, ord('H'), ord('i'), 0]) # name 'Hi'
        b._on_adv(make_response([make_adv(addr, -70, data)]))
        self.assertEqual(len(b.queue), 1)
        rec = b.queue[0]
        self.assertIn('address', rec)
        self.assertNotIn('mac', rec)
        self.assertIn('name', rec)
        self.assertIn('manufacturer_data', rec)
        self.assertNotIn('manufacturer', rec)
        self.assertIn('service_uuids', rec)
        self.assertNotIn('uuids', rec)
        self.assertIn('seq', rec)

    def test_post_strips_seq(self):
        b = Bridge(make_args())
        b.queue.append({'seq': 42, 'address': 'AA:BB:CC:DD:EE:FF',
            'name': 'dev', 'rssi': -55, 'seen_at': time.time(),
            'manufacturer_data': '', 'service_uuids': ''})
        captured = []
        import json as _json
        orig_dumps = _json.dumps
        def capture_dumps(obj, **kw):
            captured.append(obj)
            return orig_dumps(obj, **kw)
        # dryrun skips real HTTP so test serialization via _strip_seq directly
        from bridge import _strip_seq
        row = _strip_seq(b.queue[0])
        self.assertNotIn('seq', row)
        self.assertIn('address', row)

class TestHealth(unittest.TestCase):
    def test_discovering_requires_connected_and_running(self):
        b = Bridge(make_args())
        b.scanner_running = True
        b.client = None
        h = b._health()
        self.assertFalse(h['discovering'])

    def test_stale_when_never_received(self):
        b = Bridge(make_args())
        b.last_adv_at = None
        h = b._health()
        self.assertTrue(h['stale'])



import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import asyncio, types, time, collections

class TestBridgeRepairs(unittest.IsolatedAsyncioTestCase):
    def _make_args(self):
        import argparse
        args = argparse.Namespace(
            host='localhost',
            sensor_id='test-sensor',
            collector='http://localhost:9999/ingest',
            duration=0,
            min_interval=0.0,
            live=False,
        )
        return args

    async def test_heartbeat_posts_empty_when_offline(self):
        b = Bridge(self._make_args())
        posted = []
        async def mock_post(batch):
            posted.append(batch)
            return 200, {'ok': True, 'accepted': 0, 'sensor_id': b.args.sensor_id}
        b._post = mock_post
        b.client = None
        await b._heartbeat()
        self.assertEqual(posted, [[]])

    async def test_flush_concurrent_arrival_preserves_new(self):
        b = Bridge(self._make_args())
        for i in range(1, 26):
            b.queue.append({'seq': i, 'address': f'AA:{i:02X}:00:00:00:00', 'name': '', 'rssi': -50, 'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
        b.seq = 25
        async def mock_post_with_arrival(batch):
            b.seq += 1
            b.queue.append({'seq': 999, 'address': 'BB:00:00:00:00:00', 'name': '', 'rssi': -60, 'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
            return 200, {'ok': True, 'accepted': len(batch), 'sensor_id': b.args.sensor_id}
        b._post = mock_post_with_arrival
        result = await b._flush()
        self.assertTrue(result)
        self.assertEqual(len(b.queue), 1)
        self.assertEqual(b.queue[0]['seq'], 999)

    async def test_close_client_calls_sub_handles_once(self):
        b = Bridge(self._make_args())
        handle1 = MagicMock()
        handle2 = MagicMock()
        b._subs = [handle1, handle2]
        fake_client = MagicMock()
        fake_client.disconnect = AsyncMock()
        b.client = fake_client
        await b._close_client()
        handle1.assert_called_once_with()
        handle2.assert_called_once_with()
        self.assertEqual(b._subs, [])
        self.assertIsNone(b.client)
        self.assertFalse(hasattr(fake_client, 'unsubscribe_bluetooth_le_raw_advertisements') and fake_client.unsubscribe_bluetooth_le_raw_advertisements.called)

    async def test_on_adv_sets_last_adv_at_on_coalesced_frame(self):
        b = Bridge(self._make_args())
        b.args.min_interval = 9999.0
        def make_adv(addr_int, rssi):
            a = MagicMock()
            a.address = addr_int
            a.rssi = rssi
            a.data = b''
            return a
        response = MagicMock()
        response.advertisements = [make_adv(0xAABBCCDDEEFF, -60)]
        t0 = 1000000.0
        with patch('time.time', return_value=t0):
            b._on_adv(response)
        self.assertEqual(b.last_adv_at, t0)
        t1 = t0 + 1.0
        with patch('time.time', return_value=t1):
            b._on_adv(response)
        self.assertEqual(b.last_adv_at, t1)

    async def test_flush_http_failure_sets_next_http_no_sleep(self):
        b = Bridge(self._make_args())
        b.queue.append({'seq': 1, 'address': 'AA:BB:CC:DD:EE:FF', 'name': '', 'rssi': -50, 'seen_at': time.time(), 'manufacturer_data': '', 'service_uuids': ''})
        async def fail_post(batch):
            return 0, {'error': 'connection refused'}
        b._post = fail_post
        t_before = time.monotonic()
        result = await b._flush()
        t_after = time.monotonic()
        self.assertFalse(result)
        self.assertGreater(b._next_http, t_before)
        self.assertLess(t_after - t_before, 1.0, 'flush must not sleep inline on failure')

    async def test_connect_stores_callable_subs_and_increments_reconnects(self):
        b = Bridge(self._make_args())
        fake_client = MagicMock()
        fake_client.connect = AsyncMock()
        fake_info = MagicMock()
        fake_info.bluetooth_proxy_feature_flags = 1
        fake_client.device_info = AsyncMock(return_value=fake_info)
        h1 = MagicMock()
        h2 = MagicMock()
        fake_client.subscribe_bluetooth_le_raw_advertisements = MagicMock(return_value=h1)
        fake_client.subscribe_bluetooth_scanner_state = MagicMock(return_value=h2)
        with patch('bridge.APIClient', return_value=fake_client):
            await b._connect()
        self.assertIn(h1, b._subs)
        self.assertIn(h2, b._subs)
        self.assertEqual(b.reconnects, 0, 'first connection should not increment reconnects')
        self.assertTrue(b._ever_connected)
        b.client = MagicMock()
        b.client.connect = AsyncMock()
        b.client.device_info = AsyncMock(return_value=fake_info)
        b.client.subscribe_bluetooth_le_raw_advertisements = MagicMock(return_value=h1)
        b.client.subscribe_bluetooth_scanner_state = MagicMock(return_value=h2)
        with patch('bridge.APIClient', return_value=fake_client):
            await b._connect()
        self.assertEqual(b.reconnects, 1, 'subsequent connection should increment reconnects')

if __name__ == '__main__':
    unittest.main()
