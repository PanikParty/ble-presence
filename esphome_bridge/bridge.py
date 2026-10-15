#!/usr/bin/env python3
import argparse, asyncio, collections, json, logging, signal, time, urllib.request
from aioesphomeapi import APIClient

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('bridge')

MAX_QUEUE = 2000
MAX_ADDR = 4096
ADDR_EXPIRE = 120
STALE_SEC = 600
FLUSH_COUNT = 25
FLUSH_SEC = 5
HB_SEC = 60

def fmt_mac(addr_int):
    b = addr_int.to_bytes(6, 'big')
    return ':'.join(f'{x:02X}' for x in b)

def valid_addr(addr_int):
    return 0 < addr_int < (1 << 48)

def valid_rssi(rssi):
    return -127 <= rssi <= 0

def parse_adv(data: bytes) -> dict:
    out = {}
    i = 0
    while i < len(data):
        if i + 1 > len(data): break
        length = data[i]; i += 1
        if length == 0: break
        if i + length > len(data): break
        chunk = data[i:i+length]; i += length
        if not chunk: break
        typ = chunk[0]; payload = chunk[1:]
        if typ in (0x08, 0x09):
            out['name'] = payload.decode('utf-8', errors='replace')
        elif typ == 0xFF and len(payload) >= 2:
            out['manufacturer_data'] = payload.hex()[:128]
        elif typ in (0x02, 0x03):
            uuids = []
            for j in range(0, len(payload)-1, 2):
                uuids.append(f'{int.from_bytes(payload[j:j+2],"little"):04X}')
            out['service_uuids'] = ','.join(uuids)[:256]
        elif typ == 0x0A and len(payload) >= 1:
            out['tx_power'] = payload[0] if payload[0] < 128 else payload[0] - 256
    return out

def _strip_seq(rec):
    return {k: v for k, v in rec.items() if k != 'seq'}

class Bridge:
    def __init__(self, args):
        self.args = args
        self.queue = collections.deque(maxlen=MAX_QUEUE)
        self.seq = 0
        self.last_emit = {}
        self.raw = 0
        self.sent = 0
        self.dropped = 0
        self.reconnects = 0
        self.last_adv_at = None
        self.scanner_running = False
        self.client = None
        self.stop_event = asyncio.Event()
        self.dryrun = not args.live
        self._http_backoff = 2
        self._subs = []
        self._next_http = 0.0
        self._ever_connected = False

    def _on_adv(self, response):
        now = time.time()
        coalesce = self.args.min_interval
        for adv in response.advertisements:
            self.raw += 1
            addr = adv.address
            rssi = adv.rssi
            if not valid_addr(addr) or not valid_rssi(rssi): continue
            mac = fmt_mac(addr)
            cutoff = now - ADDR_EXPIRE
            if len(self.last_emit) >= MAX_ADDR:
                expired = [k for k, v in self.last_emit.items() if v < cutoff]
                for k in expired: del self.last_emit[k]
            last = self.last_emit.get(mac)
            self.last_adv_at = now
            if last and (now - last) < coalesce: continue
            if len(self.last_emit) >= MAX_ADDR: continue
            self.last_emit[mac] = now
            parsed = parse_adv(bytes(adv.data))
            self.seq += 1
            before = len(self.queue)
            rec = {
                'seq': self.seq,
                'address': mac,
                'name': parsed.get('name', ''),
                'rssi': rssi,
                'seen_at': now,
                'manufacturer_data': parsed.get('manufacturer_data', ''),
                'service_uuids': parsed.get('service_uuids', ''),
            }
            if 'tx_power' in parsed:
                rec['tx_power'] = parsed['tx_power']
            self.queue.append(rec)
            if len(self.queue) == self.queue.maxlen and len(self.queue) == before:
                self.dropped += 1
            elif before == self.queue.maxlen:
                self.dropped += 1

    def _on_scanner(self, response):
        self.scanner_running = (response.state.name == 'RUNNING')

    def _health(self):
        now = time.time()
        connected = bool(self.client and self.client.is_connected)
        discovering = connected and self.scanner_running
        stale = (not connected or not self.scanner_running or
            self.last_adv_at is None or (now - self.last_adv_at) > STALE_SEC)
        return {
            'connected': connected,
            'discovering': discovering,
            'stale': stale,
            'last_sighting_at': self.last_adv_at,
            'seconds_since_last_sighting': round(now - self.last_adv_at, 1) if self.last_adv_at else None,
            'raw': self.raw, 'queued': len(self.queue),
            'sent': self.sent, 'dropped': self.dropped, 'reconnects': self.reconnects,
        }

    async def _post(self, batch):
        if self.dryrun:
            return 200, {'ok': True, 'accepted': len(batch), 'sensor_id': self.args.sensor_id}
        rows = [_strip_seq(r) for r in batch]
        payload = json.dumps({'sensor_id': self.args.sensor_id, 'sensor_kind': 'esphome-ble',
            'batch': rows, 'health': self._health()}).encode()
        def do_post():
            req = urllib.request.Request(self.args.collector, data=payload,
                headers={'Content-Type': 'application/json'}, method='POST')
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except Exception as e:
                return 0, {'error': str(e)}
        return await asyncio.to_thread(do_post)

    def _ack_ok(self, resp, batch):
        code, body = resp
        return (code == 200 and isinstance(body, dict) and body.get('ok') is True and
            body.get('accepted') == len(batch) and body.get('sensor_id') == self.args.sensor_id)

    async def _flush(self):
        if not self.queue:
            return False
        snap = list(self.queue)[:100]
        last_seq = snap[-1]['seq']
        resp = await self._post(snap)
        if self._ack_ok(resp, snap):
            keep = [r for r in self.queue if r['seq'] > last_seq]
            self.queue.clear()
            self.queue.extend(keep)
            if not self.dryrun:
                self.sent += len(snap)
            log.info('flushed %d records, queued=%d', len(snap), len(self.queue))
            self._http_backoff = 2
            self._next_http = 0.0
            return True
        else:
            log.warning('flush failed: %s', resp)
            self._next_http = time.monotonic() + self._http_backoff
            self._http_backoff = min(self._http_backoff * 2, 30)
            return False

    async def _close_client(self):
        for handle in self._subs:
            try:
                handle()
            except Exception:
                pass
        self._subs.clear()
        c = self.client
        self.client = None
        self.scanner_running = False
        if c is not None:
            try:
                await asyncio.wait_for(c.disconnect(), timeout=3)
            except Exception:
                pass

    async def _connect(self):
        c = APIClient(self.args.host, 6053, '')
        self.client = c
        await asyncio.wait_for(c.connect(login=True), timeout=8)
        info = await asyncio.wait_for(c.device_info(), timeout=8)
        if not (info.bluetooth_proxy_feature_flags > 0):
            raise RuntimeError('no BLE proxy support')
        h1 = c.subscribe_bluetooth_le_raw_advertisements(self._on_adv)
        h2 = c.subscribe_bluetooth_scanner_state(self._on_scanner)
        self._subs = [h for h in (h1, h2) if callable(h)]
        if self._ever_connected:
            self.reconnects += 1
        self._ever_connected = True
        log.info('connected to %s', self.args.host)

    async def run(self):
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stop_event.set)
        deadline = (time.time() + self.args.duration) if self.args.duration > 0 else None
        conn_backoff = 2
        next_connect_time = 0.0
        last_flush_time = time.monotonic()
        last_hb_time = time.monotonic()
        while not self.stop_event.is_set():
            now_mono = time.monotonic()
            now_wall = time.time()
            if deadline and now_wall >= deadline:
                self.stop_event.set()
                break
            if now_mono - last_hb_time >= HB_SEC:
                last_hb_time = now_mono
                await self._heartbeat()
            connected = bool(self.client and self.client.is_connected)
            if not connected and now_mono >= next_connect_time:
                await self._close_client()
                try:
                    remaining = max(0.1, (deadline - time.time())) if deadline else 10
                    await asyncio.wait_for(self._connect(), timeout=min(10, remaining))
                    conn_backoff = 2
                    next_connect_time = 0.0
                except Exception as e:
                    log.error('connect failed: %s, retry in %ds', e, conn_backoff)
                    await self._close_client()
                    next_connect_time = time.monotonic() + conn_backoff
                    conn_backoff = min(conn_backoff * 2, 30)
            now_mono = time.monotonic()
            if self.queue and now_mono >= self._next_http:
                if len(self.queue) >= FLUSH_COUNT or (now_mono - last_flush_time) >= FLUSH_SEC:
                    await self._flush()
                    last_flush_time = now_mono
            remaining_duration = max(0.0, deadline - time.time()) if deadline else 9999
            sleep_time = min(0.5, remaining_duration)
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=sleep_time)
            except asyncio.TimeoutError:
                pass
        log.info('shutting down...')
        await self._close_client()
        if self.queue:
            try:
                await asyncio.wait_for(self._flush(), timeout=8)
            except Exception:
                pass
        summary = self._health()
        print(json.dumps({'summary': summary}))

    async def _heartbeat(self):
        log.info('heartbeat health: %s', self._health())
        await self._post([])

def main():
    p = argparse.ArgumentParser()
    p.add_argument('--host', default='192.168.2.121')
    p.add_argument('--sensor-id', default='ep1-20f218')
    p.add_argument('--collector', default='http://127.0.0.1:8093/ingest')
    p.add_argument('--duration', type=float, default=0)
    p.add_argument('--min-interval', type=float, default=10)
    p.add_argument('--live', action='store_true', default=False)
    args = p.parse_args()
    asyncio.run(Bridge(args).run())

if __name__ == '__main__':
    main()
