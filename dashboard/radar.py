"""
BLE Presence Radar — a live "scope" view over the same read-only ble.db.

What the radar does and does NOT show (be honest about it):
  * RANGE is real-ish: radius is driven by smoothed RSSI. RSSI is noisy and
    depends on TX power, body blocking and walls, so the metre figures are a
    log-distance estimate, not a measurement.
  * BEARING is NOT measured. A single adapter has no angle-of-arrival. Each
    device is given a stable angle hashed from its address, purely so blips
    do not pile on top of each other. Movement on this scope is radial only.
  * MODALITY is inferred from advertised name, service UUIDs and the
    manufacturer company ID (+ Apple's continuity sub-type). It is a heuristic
    and every device carries the reason it was classified the way it was.
  * Most phones rotate their random BLE address every ~15 minutes, so one
    person walking around can appear as a device leaving and a new one arriving.

Queries go through presence_log (small) and the (address, seen_at) index on
sightings, so polling every couple of seconds never full-scans sightings.
"""
import math
import re
import time

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse, JSONResponse

# Matches the daemon's LOST_THRESHOLD: after this long unseen, the daemon
# itself records the device as 'disappeared'.
DEFAULT_WINDOW = 120

# Log-distance path-loss model: RSSI at 1 m and environment exponent.
# Typical phone advert at 1 m is ~-59 dBm; indoors n is ~2-3.
REF_RSSI_1M = -59
PATH_LOSS_N = 2.5

SMOOTH_SECONDS = 8     # median over this trailing span = "current" RSSI
TREND_SECONDS = 30     # linear fit over this span = approaching / receding
TRAIL_POINTS = 40      # history samples returned per device

router = APIRouter()


# ---------------------------------------------------------------------------
#  Modality classification
# ---------------------------------------------------------------------------

def _u16(uuid):
    """'0000180d-0000-1000-8000-00805f9b34fb' -> 0x180D, else None."""
    u = uuid.strip().lower()
    if len(u) == 36 and u.startswith("0000") and u.endswith("-0000-1000-8000-00805f9b34fb"):
        try:
            return int(u[4:8], 16)
        except ValueError:
            return None
    return None


UUID_MODALITY = {
    0xFD6F: ("phone", "Exposure Notification service"),
    0x180D: ("wearable", "Heart Rate service"),
    0x1814: ("wearable", "Running Speed service"),
    0x1816: ("wearable", "Cycling Speed service"),
    0x1818: ("wearable", "Cycling Power service"),
    0x1812: ("computer", "HID service (keyboard / mouse)"),
    0x110B: ("audio", "Audio Sink service"),
    0x184E: ("audio", "LE Audio stream control"),
    0x1850: ("audio", "LE Audio published capabilities"),
    0xFE2C: ("audio", "Google Fast Pair (mostly earbuds)"),
    0xFEED: ("tracker", "Tile tracker"),
    0xFEEC: ("tracker", "Tile tracker"),
    0xFD5A: ("tracker", "Samsung SmartTag"),
    0xFEAA: ("tracker", "Eddystone beacon"),
    0xFE95: ("home", "Xiaomi Mi home device"),
    0xFFF6: ("home", "Matter commissioning"),
}

# Bluetooth SIG company identifiers.
COMPANY_MODALITY = {
    6: ("computer", "Microsoft (Windows Swift Pair / CDP)"),
    117: ("phone", "Samsung manufacturer data"),
    224: ("phone", "Google manufacturer data"),
    135: ("wearable", "Garmin manufacturer data"),
    158: ("audio", "Bose manufacturer data"),
    369: ("home", "Amazon manufacturer data (Echo)"),
    1447: ("home", "Sonos manufacturer data"),
}

# Apple (company 76 / 0x004C) continuity message type = first payload byte.
APPLE_TYPE_MODALITY = {
    0x02: ("tracker", "Apple iBeacon"),
    0x05: ("phone", "Apple AirDrop"),
    0x07: ("audio", "Apple proximity pairing (AirPods / Beats)"),
    0x09: ("home", "Apple AirPlay target"),
    0x0A: ("phone", "Apple AirPlay source"),
    0x0B: ("wearable", "Apple Watch (Magic Switch)"),
    0x0C: ("phone", "Apple Handoff (iPhone / iPad / Mac)"),
    0x0D: ("phone", "Apple Instant Hotspot target"),
    0x0E: ("phone", "Apple Instant Hotspot source"),
    0x0F: ("phone", "Apple Nearby Action"),
    0x10: ("phone", "Apple Nearby Info (iPhone / iPad / Mac / Watch)"),
    0x12: ("tracker", "Apple Find My (AirTag or offline device)"),
}

NAME_PATTERNS = [
    ("audio", re.compile(r"airpods|buds|beats|bose|jbl|headphone|earbud|speaker|soundbar|\bwh-|\bwf-|\bqc", re.I)),
    ("wearable", re.compile(r"watch|band|fitbit|garmin|whoop|oura|forerunner|fenix|venu|\bring\b", re.I)),
    ("tracker", re.compile(r"\btile\b|airtag|smarttag|\btag\b|beacon", re.I)),
    ("computer", re.compile(r"macbook|imac|mac ?mini|mac ?studio|desktop-|laptop-|thinkpad|surface|keyboard|mouse|trackpad|magic", re.I)),
    ("phone", re.compile(r"iphone|ipad|galaxy|pixel|oneplus|phone|android", re.I)),
    ("home", re.compile(r"\btv\b|\[tv\]|roku|chromecast|echo|nest|hue|sonos|homepod|printer|bulb|plug|sensor|thermostat", re.I)),
]

# dbus.Dictionary({dbus.UInt16(76): dbus.Array([dbus.Byte(16), ...
# The daemon stores this repr truncated to 256 chars; the company id and the
# first payload byte are always at the front, which is all we need.
_MFG_RE = re.compile(r"UInt16\((\d+)\)\s*:\s*dbus\.Array\(\[\s*(?:dbus\.Byte\((\d+)\))?")


def parse_mfg(mfg):
    """[(company_id, first_byte_or_None), ...] from the daemon's repr string."""
    out = []
    for cid, first in _MFG_RE.findall(mfg or ""):
        out.append((int(cid), int(first) if first else None))
    return out


def classify(name, mfg, uuids):
    """-> (modality, reason). Most specific evidence wins: name, UUIDs, mfg."""
    if name:
        for modality, pat in NAME_PATTERNS:
            if pat.search(name):
                return modality, f'name "{name}"'
    for u in (uuids or "").split(","):
        hit = UUID_MODALITY.get(_u16(u))
        if hit:
            return hit
    for cid, first in parse_mfg(mfg):
        if cid == 76:
            hit = APPLE_TYPE_MODALITY.get(first)
            if hit:
                return hit
            return "unknown", "Apple device, unrecognised continuity type"
        hit = COMPANY_MODALITY.get(cid)
        if hit:
            return hit
    return "unknown", "no identifying name, service or manufacturer data"


# ---------------------------------------------------------------------------
#  Signal processing
# ---------------------------------------------------------------------------

def est_distance_m(rssi):
    return round(10 ** ((REF_RSSI_1M - rssi) / (10 * PATH_LOSS_N)), 1)


def median(xs):
    s = sorted(xs)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def trend_db_per_s(samples, now):
    """Least-squares slope of RSSI vs time over the trailing TREND window.
    Positive = signal rising = approaching. None if too little evidence."""
    pts = [(t, r) for t, r in samples if t >= now - TREND_SECONDS]
    if len(pts) < 4 or pts[-1][0] - pts[0][0] < 6:
        return None
    mt = sum(t for t, _ in pts) / len(pts)
    mr = sum(r for _, r in pts) / len(pts)
    den = sum((t - mt) ** 2 for t, _ in pts)
    if den == 0:
        return None
    return round(sum((t - mt) * (r - mr) for t, r in pts) / den, 3)


def downsample(samples, n):
    if len(samples) <= n:
        return samples
    step = len(samples) / n
    return [samples[int(i * step)] for i in range(n - 1)] + [samples[-1]]


# ---------------------------------------------------------------------------
#  API
# ---------------------------------------------------------------------------

def register(app, db, clean_name):
    """Attach radar routes. db/clean_name come from app.py so there is exactly
    one read-only connection policy and one naming rule."""

    @router.get("/api/radar")
    def api_radar(window: int = Query(DEFAULT_WINDOW, ge=10, le=900)):
        now = time.time()
        since = now - window
        c = db()
        try:
            addrs = [
                r[0]
                for r in c.execute(
                    "select address from presence_log where last_seen >= ?", (since,)
                ).fetchall()
            ]
            devices = []
            for addr in addrs:
                rows = c.execute(
                    "select seen_at, rssi, name, manufacturer_data, service_uuids "
                    "from sightings where address = ? and seen_at >= ? order by seen_at",
                    (addr, since),
                ).fetchall()
                rows = [r for r in rows if r["rssi"] is not None and r["rssi"] > -127]
                if not rows:
                    continue
                samples = [(r["seen_at"], r["rssi"]) for r in rows]
                name = mfg = uuids = ""
                for r in reversed(rows):
                    name = name or (r["name"] or "")
                    mfg = mfg or (r["manufacturer_data"] or "")
                    uuids = uuids or (r["service_uuids"] or "")
                    if name and mfg and uuids:
                        break
                name = clean_name(addr, name)
                last_t = samples[-1][0]
                recent = [rs for t, rs in samples if t >= last_t - SMOOTH_SECONDS]
                rssi = round(median(recent), 1)
                modality, reason = classify(name, mfg, uuids)
                devices.append(
                    {
                        "address": addr,
                        "name": name,
                        "modality": modality,
                        "modality_reason": reason,
                        "rssi": rssi,
                        "rssi_last": samples[-1][1],
                        "est_m": est_distance_m(rssi),
                        "trend": trend_db_per_s(samples, last_t),
                        "last_seen_ts": last_t,
                        "age_s": round(now - last_t, 1),
                        "first_seen_in_window_ts": samples[0][0],
                        "samples": len(samples),
                        "trail": [[round(t, 2), r] for t, r in downsample(samples, TRAIL_POINTS)],
                    }
                )
        finally:
            c.close()

        devices.sort(key=lambda d: -d["rssi"])
        return JSONResponse(
            {
                "now": now,
                "window_s": window,
                "model": {"ref_rssi_1m": REF_RSSI_1M, "n": PATH_LOSS_N},
                "devices": devices,
            }
        )

    @router.get("/radar", response_class=HTMLResponse)
    def radar_page():
        return RADAR_PAGE

    app.include_router(router)


RADAR_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BLE Presence — radar</title>
<style>
  :root{
    --bg:#0d1117; --panel:#161b22; --panel2:#1c2230; --line:#2a3441;
    --tx:#e6edf3; --dim:#8b98a5; --accent:#4fa3ff;
    --ok:#3fb950; --warn:#d29922; --bad:#f85149; --info:#8b949e;
    --scope:#0a1410; --scope-line:#1d3a2c; --scope-ink:#5f8f78; --sweep:63,185,80;
    /* modality: hue + shape always travel together (shape is the primary
       channel — no 6-hue set survives every-pair CVD comparison). */
    --m-phone:#3987e5; --m-computer:#d95926; --m-wearable:#199e70;
    --m-audio:#c98500; --m-tracker:#d55181; --m-home:#9085e9; --m-unknown:#8b98a5;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--tx);
       font:14px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif}
  header{position:sticky;top:0;z-index:5;background:rgba(13,17,23,.95);
         backdrop-filter:blur(8px);border-bottom:1px solid var(--line);padding:14px 20px}
  h1{margin:0;font-size:17px;font-weight:650;letter-spacing:.2px}
  h1 span{color:var(--dim);font-weight:400;font-size:13px}
  nav{display:flex;gap:4px;margin-top:10px;flex-wrap:wrap;align-items:center}
  nav a{color:var(--dim);text-decoration:none;padding:5px 12px;border-radius:8px;
        border:1px solid var(--line);font-size:13px}
  nav a:hover{color:var(--tx);background:var(--panel2)}
  nav a.on{background:var(--accent);color:#04101f;border-color:var(--accent);font-weight:650}
  .vnote{color:var(--dim);font-size:13px}
  .wrap{max-width:1280px;margin:0 auto;padding:20px}
  .verdict{display:flex;align-items:center;gap:9px;padding:11px 15px;border-radius:9px;
           background:var(--panel);border:1px solid var(--line);margin-bottom:18px;flex-wrap:wrap}
  .dot{width:9px;height:9px;border-radius:50%;flex:0 0 auto}
  .dot.ok{background:var(--ok);box-shadow:0 0 8px var(--ok)}
  .dot.warn{background:var(--warn);box-shadow:0 0 8px var(--warn)}
  .dot.bad{background:var(--bad);box-shadow:0 0 8px var(--bad)}
  .dot.info{background:var(--info)}
  .vtext{font-weight:650;letter-spacing:.3px}
  .grid{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:18px;align-items:start}
  @media(max-width:960px){.grid{grid-template-columns:minmax(0,1fr)}}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:16px}
  .card h2{margin:0 0 12px;font-size:13px;text-transform:uppercase;letter-spacing:.8px;
           color:var(--dim);font-weight:600;display:flex;gap:8px;align-items:baseline}
  .card h2 small{text-transform:none;letter-spacing:0;font-weight:400}
  .scopewrap{position:relative;width:100%;max-width:760px;margin:0 auto;aspect-ratio:1/1}
  canvas#scope{width:100%;height:100%;display:block;cursor:crosshair;touch-action:manipulation}
  .overlay{position:absolute;inset:0;display:none;align-items:center;justify-content:center;
           text-align:center;padding:24px;pointer-events:none}
  .overlay.on{display:flex}
  .overlay div{background:rgba(13,17,23,.88);border:1px solid var(--line);border-radius:10px;
               padding:14px 18px;max-width:340px}
  .overlay b{display:block;font-size:15px;margin-bottom:4px}
  .overlay.bad b{color:var(--bad)} .overlay.warn b{color:var(--warn)}
  #tip{position:absolute;pointer-events:none;background:rgba(22,27,34,.97);border:1px solid var(--line);
       border-radius:8px;padding:8px 10px;font-size:12px;min-width:180px;display:none;z-index:3;
       box-shadow:0 6px 24px rgba(0,0,0,.45)}
  #tip .t{font-weight:650;font-size:13px;margin-bottom:2px;display:flex;gap:6px;align-items:center}
  #tip .r{color:var(--dim);display:flex;justify-content:space-between;gap:14px}
  #tip .r span:last-child{color:var(--tx);font-variant-numeric:tabular-nums}
  .legend{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:14px}
  .chip{display:inline-flex;align-items:center;gap:6px;background:var(--panel2);color:var(--tx);
        border:1px solid var(--line);border-radius:20px;padding:3px 10px 3px 6px;cursor:pointer;
        font:inherit;font-size:12px}
  .chip:hover{border-color:var(--dim)}
  .chip.off{opacity:.38}
  .chip.off .lbl{text-decoration:line-through}
  .chip .n{color:var(--dim);font-variant-numeric:tabular-nums}
  canvas.glyph{width:16px;height:16px;flex:0 0 auto}
  .list{max-height:560px;overflow:auto;margin:0 -6px}
  .row{display:grid;grid-template-columns:18px minmax(0,1fr) auto;gap:4px 9px;align-items:center;
       padding:7px 6px;border-radius:7px;cursor:pointer;border:1px solid transparent}
  .row:hover{background:var(--panel2)}
  .row.sel{border-color:var(--accent);background:var(--panel2)}
  .row.stale{opacity:.55}
  .row .nm{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .row .nm.unnamed{color:var(--dim);font-style:italic;font-weight:400}
  .row .sub{grid-column:2/4;color:var(--dim);font-size:12px;display:flex;gap:10px;flex-wrap:wrap}
  .row .val{text-align:right;font-variant-numeric:tabular-nums;font-size:13px;white-space:nowrap}
  .mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
  .tr-in{color:var(--tx)} .tr-out{color:var(--dim)}
  .empty{color:var(--dim);padding:22px 4px;text-align:center;font-size:13px}
  .detail{margin-top:14px;border-top:1px solid var(--line);padding-top:12px;display:none}
  .detail.on{display:block}
  .detail .kv{display:grid;grid-template-columns:auto 1fr;gap:3px 12px;font-size:12px}
  .detail .kv span:nth-child(odd){color:var(--dim)}
  .detail svg{width:100%;height:70px;display:block;margin-top:10px}
  .ctl{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-left:auto}
  .seg{display:flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
  .seg button{background:transparent;color:var(--dim);border:0;padding:5px 11px;cursor:pointer;
              font-size:12px;font-family:inherit}
  .seg button:hover{color:var(--tx);background:var(--panel2)}
  .seg button.on{background:var(--accent);color:#04101f;font-weight:650}
  .notes{color:var(--dim);font-size:12px;margin-top:12px;line-height:1.55}
  .notes b{color:var(--tx);font-weight:600}
  @media(max-width:620px){ .wrap{padding:14px 16px} h1{font-size:15px} }
</style>
</head>
<body>
<header>
  <h1>BLE Presence <span>· live radar</span></h1>
  <nav>
    <a href="/">Dashboard</a>
    <a href="/radar" class="on">Radar</a>
    <div class="ctl">
      <span class="vnote">window</span>
      <div class="seg" id="win">
        <button data-w="60">1m</button>
        <button data-w="120" class="on">2m</button>
        <button data-w="300">5m</button>
      </div>
      <span class="vnote" id="upd"></span>
    </div>
  </nav>
</header>

<div class="wrap">
  <div class="verdict" id="verdict"><span class="dot info"></span><span class="vtext">Loading…</span></div>

  <div class="grid">
    <div class="card">
      <h2>Scope <small id="scopeinfo"></small></h2>
      <div class="scopewrap" id="scopewrap">
        <canvas id="scope" aria-label="Radar of nearby Bluetooth devices; the device list beside it carries the same data"></canvas>
        <div class="overlay" id="overlay"><div><b id="ovt"></b><span class="vnote" id="ovn"></span></div></div>
        <div id="tip"></div>
      </div>
      <div class="notes">
        <b>Distance</b> from centre is smoothed RSSI (median of the last 8 s); metre labels use a
        log-distance estimate (−59 dBm @ 1 m, n = 2.5) and can be off by 2× or more.
        <b>Angle is not measured</b> — one adapter has no direction finding, so each device keeps
        a fixed bearing derived from its address. Movement is radial only.
        A <b>tail</b> shows where the signal came from; a <b>chevron</b> marks a sustained trend
        (▸ toward centre = closer). Blips fade as they age toward the window edge.
        Most phones rotate their address every ~15 min, so one person can show up as a departure plus a new arrival.
      </div>
    </div>

    <div class="card">
      <h2>Devices <small id="devcount"></small></h2>
      <div class="legend" id="legend"></div>
      <div class="list" id="list"><div class="empty">Loading…</div></div>
      <div class="detail" id="detail"></div>
    </div>
  </div>
</div>

<script>
// ---------------------------------------------------------------- config
const MODES = [
  // key, label, glyph
  ['phone',    'Phone / tablet',       'circle'],
  ['computer', 'Computer / peripheral','square'],
  ['wearable', 'Wearable',             'diamond'],
  ['audio',    'Audio',                'triangle'],
  ['tracker',  'Tracker / beacon',     'star'],
  ['home',     'Home / media',         'hexagon'],
  ['unknown',  'Unidentified',         'ring'],
];
const MODE = Object.fromEntries(MODES.map(([k,l,g]) => [k, {label:l, glyph:g}]));
const css = getComputedStyle(document.documentElement);
for (const [k] of MODES) MODE[k].color = css.getPropertyValue('--m-' + k).trim();

// RSSI -> radius. -35 dBm sits at the centre, -100 at the rim.
const R_IN = -35, R_OUT = -100;
const RINGS = [-50, -60, -70, -80, -90];
const REF = -59, N = 2.5;
const estM = rssi => Math.pow(10, (REF - rssi) / (10 * N));
const POLL_MS = 2000, HEALTH_MS = 15000, SWEEP_S = 4, GHOST_S = 6, TREND_MIN = 0.2;   // dB/s ≈ 6 dB over the 30 s fit
const reduceMotion = matchMedia('(prefers-reduced-motion: reduce)').matches;

let windowS = 120;
let devs = new Map();     // address -> state (persisted across polls for easing)
let hidden = new Set(JSON.parse(safeGet('radar.hidden') || '[]'));
let selected = null, hoverAddr = null;
let lastOk = 0, apiError = null, health = null;

function safeGet(k){ try { return localStorage.getItem(k); } catch { return null; } }
function safeSet(k, v){ try { localStorage.setItem(k, v); } catch {} }
const $ = s => document.querySelector(s);
function esc(s){ return (s ?? '').toString().replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

// Stable bearing from the address (FNV-1a). Purely cosmetic — see notes.
function bearing(addr){
  let h = 2166136261;
  for (const ch of addr) { h ^= ch.charCodeAt(0); h = Math.imul(h, 16777619); }
  // murmur3 finaliser: addresses differing only in the last byte must still spread
  h ^= h >>> 16; h = Math.imul(h, 0x85ebca6b); h ^= h >>> 13; h = Math.imul(h, 0xc2b2ae35); h ^= h >>> 16;
  return ((h >>> 0) / 4294967296) * Math.PI * 2;
}
function rssiFrac(rssi){ return Math.min(1, Math.max(0, (R_IN - rssi) / (R_IN - R_OUT))); }
function fmtM(m){ return m < 10 ? m.toFixed(1) + ' m' : Math.round(m) + ' m'; }
function rel(s){ return s < 2 ? 'now' : s < 60 ? Math.round(s) + 's ago' : Math.round(s/60) + 'm ago'; }
function trendWord(t){
  if (t == null) return ['—', ''];
  if (t >= TREND_MIN) return ['closer', 'tr-in'];
  if (t <= -TREND_MIN) return ['farther', 'tr-out'];
  return ['steady', ''];
}

// ---------------------------------------------------------------- glyphs
// One path function for canvas blips AND legend/list icons, so shapes match.
function glyphPath(ctx, g, x, y, s){
  ctx.beginPath();
  switch (g){
    case 'circle':  ctx.arc(x, y, s, 0, Math.PI*2); break;
    case 'ring':    ctx.arc(x, y, s*0.85, 0, Math.PI*2); break;
    case 'square':  ctx.roundRect ? ctx.roundRect(x-s*.88, y-s*.88, s*1.76, s*1.76, 2) : ctx.rect(x-s*.88, y-s*.88, s*1.76, s*1.76); break;
    case 'diamond': ctx.moveTo(x, y-s*1.2); ctx.lineTo(x+s*1.05, y); ctx.lineTo(x, y+s*1.2); ctx.lineTo(x-s*1.05, y); ctx.closePath(); break;
    case 'triangle':ctx.moveTo(x, y-s*1.15); ctx.lineTo(x+s*1.1, y+s*.85); ctx.lineTo(x-s*1.1, y+s*.85); ctx.closePath(); break;
    case 'hexagon': for (let i=0;i<6;i++){ const a=Math.PI/6+i*Math.PI/3; ctx[i?'lineTo':'moveTo'](x+Math.cos(a)*s*1.08, y+Math.sin(a)*s*1.08); } ctx.closePath(); break;
    case 'star':    for (let i=0;i<10;i++){ const a=-Math.PI/2+i*Math.PI/5, r=i%2?s*.55:s*1.3; ctx[i?'lineTo':'moveTo'](x+Math.cos(a)*r, y+Math.sin(a)*r); } ctx.closePath(); break;
  }
}
function drawGlyph(ctx, mode, x, y, s, alpha, ringColor){
  const m = MODE[mode] || MODE.unknown;
  ctx.globalAlpha = alpha;
  glyphPath(ctx, m.glyph, x, y, s);
  ctx.lineJoin = 'round';
  if (ringColor){ ctx.lineWidth = 4; ctx.strokeStyle = ringColor; ctx.stroke(); }   // 2px surface gap
  if (m.glyph === 'ring'){ ctx.lineWidth = 2.2; ctx.strokeStyle = m.color; ctx.stroke(); }
  else { ctx.fillStyle = m.color; ctx.fill(); }
  ctx.globalAlpha = 1;
}
function glyphCanvas(mode){
  const c = document.createElement('canvas'), d = devicePixelRatio || 1;
  c.className = 'glyph'; c.width = c.height = 16 * d;
  const x = c.getContext('2d'); x.scale(d, d);
  drawGlyph(x, mode, 8, 8, 5.2, 1, null);
  return c;
}

// ---------------------------------------------------------------- data
async function get(url){
  const r = await fetch(url, {cache:'no-store'});
  if (!r.ok) throw new Error(url.split('?')[0] + ' → HTTP ' + r.status);
  return r.json();
}

async function poll(){
  try {
    const data = await get('/api/radar?window=' + windowS);
    const nowWall = performance.now() / 1000, seen = new Set();
    // server/client clock skew doesn't matter: ages are computed server-side.
    for (const d of data.devices){
      seen.add(d.address);
      let s = devs.get(d.address);
      if (!s){
        s = {address:d.address, angle:bearing(d.address), r:rssiFrac(d.rssi), born:nowWall, pinged:nowWall};
        devs.set(d.address, s);
      } else if (s.goneAt){
        delete s.goneAt; s.born = nowWall;
      }
      if (d.last_seen_ts !== s.last_seen_ts) s.pinged = nowWall;
      Object.assign(s, d, {target: rssiFrac(d.rssi), polledAt: nowWall});
    }
    for (const [a, s] of devs){
      if (!seen.has(a) && !s.goneAt) s.goneAt = nowWall;          // left the window
      if (s.goneAt && nowWall - s.goneAt > GHOST_S) devs.delete(a);
    }
    if (selected && !devs.has(selected)) selected = null;
    lastOk = Date.now(); apiError = null;
    renderSide();
  } catch (e){
    apiError = e.message;
  }
  updateOverlay();
  $('#upd').textContent = apiError ? 'error: ' + apiError
                                   : 'updated ' + new Date(lastOk).toLocaleTimeString();
}

async function pollHealth(){
  try { health = await get('/api/health'); }
  catch (e){ health = {verdict:'UNKNOWN', verdict_note:'health API error: ' + e.message}; }
  renderHealth(); updateOverlay();
}

function renderHealth(){
  const h = health || {};
  const cls = h.verdict === 'HEALTHY' ? 'ok' : h.verdict === 'WEDGED' ? 'bad'
            : h.verdict === 'STALLED' ? 'warn' : 'info';
  const bits = [];
  if (h.available){
    bits.push(`discovering ${h.discovering ? 'yes' : 'no'}`);
    if (h.seconds_since_last_sighting != null) bits.push(`last sighting ${rel(h.seconds_since_last_sighting)}`);
    bits.push(`${h.currently_visible ?? 0} visible to daemon`);
  }
  $('#verdict').innerHTML = `<span class="dot ${cls}"></span>
    <span class="vtext">${esc(h.verdict || 'UNKNOWN')}</span>
    <span class="vnote">${esc(h.verdict_note || h.error || '')}</span>
    <span class="vnote" style="margin-left:auto">${esc(bits.join(' · '))}</span>`;
}

// An empty scope must never look like an empty room when the scanner is dead.
function updateOverlay(){
  const o = $('#overlay');
  let cls = '', t = '', n = '';
  if (apiError && Date.now() - lastOk > POLL_MS * 3){
    cls = 'bad'; t = 'Radar API unreachable';
    n = 'Blips below are frozen at their last known state. ' + apiError;
  } else if (health && (health.verdict === 'WEDGED' || health.verdict === 'STALLED')){
    cls = health.verdict === 'WEDGED' ? 'bad' : 'warn';
    t = 'Scanner ' + health.verdict;
    n = (health.verdict_note || '') + ' An empty scope here does NOT mean an empty room.';
  } else if (health && !health.available){
    cls = 'warn'; t = 'Scanner health unknown'; n = health.error || 'health.json unreadable.';
  }
  o.className = 'overlay' + (t ? ' on ' + cls : '');
  $('#ovt').textContent = t; $('#ovn').textContent = n;
}

// ---------------------------------------------------------------- side panel
function visibleDevs(){
  return [...devs.values()].filter(d => !d.goneAt && !hidden.has(d.modality));
}

function renderLegend(){
  const counts = {};
  for (const d of devs.values()) if (!d.goneAt) counts[d.modality] = (counts[d.modality] || 0) + 1;
  const el = $('#legend'); el.innerHTML = '';
  for (const [k, label] of MODES){
    const b = document.createElement('button');
    b.className = 'chip' + (hidden.has(k) ? ' off' : '');
    b.title = hidden.has(k) ? 'Show ' + label : 'Hide ' + label;
    b.setAttribute('aria-pressed', String(!hidden.has(k)));
    b.append(glyphCanvas(k));
    b.insertAdjacentHTML('beforeend', `<span class="lbl">${esc(label)}</span><span class="n">${counts[k] || 0}</span>`);
    b.onclick = () => {
      hidden.has(k) ? hidden.delete(k) : hidden.add(k);
      safeSet('radar.hidden', JSON.stringify([...hidden]));
      renderSide();
    };
    el.append(b);
  }
}

function renderSide(){
  renderLegend();
  const rows = visibleDevs().sort((a, b) => b.rssi - a.rssi);
  const total = [...devs.values()].filter(d => !d.goneAt).length;
  $('#devcount').textContent = `· ${rows.length}${rows.length !== total ? ' of ' + total : ''} in last ${windowS >= 120 ? windowS/60 + ' min' : windowS + ' s'}`;
  $('#scopeinfo').textContent = `· rim ${R_OUT} dBm (≈${fmtM(estM(R_OUT))})`;
  const list = $('#list');
  if (!rows.length){
    list.innerHTML = `<div class="empty">${total ? 'All devices are filtered out.' : 'Nothing heard in this window.'}</div>`;
  } else {
    list.innerHTML = '';
    for (const d of rows){
      const [tw, tc] = trendWord(d.trend);
      const r = document.createElement('div');
      r.className = 'row' + (d.address === selected ? ' sel' : '') + (d.age_s > windowS * 0.5 ? ' stale' : '');
      r.append(glyphCanvas(d.modality));
      r.insertAdjacentHTML('beforeend', `
        <div class="nm ${d.name ? '' : 'unnamed'}">${esc(d.name || 'unnamed')}</div>
        <div class="val">${Math.round(d.rssi)} dBm</div>
        <div class="sub"><span>${esc(MODE[d.modality].label)}</span><span>≈${fmtM(d.est_m)}</span>
          <span class="${tc}">${tw === '—' ? '' : (tw === 'closer' ? '▲ ' : tw === 'farther' ? '▼ ' : '● ') + tw}</span>
          <span>${rel(d.age_s)}</span></div>`);
      r.onclick = () => { selected = selected === d.address ? null : d.address; renderSide(); };
      r.onmouseenter = () => hoverAddr = d.address;
      list.append(r);
    }
  }
  renderDetail();
}

function renderDetail(){
  const el = $('#detail'), d = selected && devs.get(selected);
  if (!d){ el.className = 'detail'; el.innerHTML = ''; return; }
  const [tw] = trendWord(d.trend);
  const t0 = d.trail[0][0], t1 = d.trail[d.trail.length-1][0], span = Math.max(1, t1 - t0);
  const W = 320, H = 70, y = r => 6 + (H - 12) * rssiFrac(r);
  const pts = d.trail.map(([t, r]) => `${(((t - t0) / span) * W).toFixed(1)},${y(r).toFixed(1)}`).join(' ');
  const grid = RINGS.map(r => `<line x1="0" x2="${W}" y1="${y(r)}" y2="${y(r)}" stroke="#2a3441" stroke-width="1"/>
     <text x="${W-2}" y="${y(r)-2}" fill="#8b98a5" font-size="9" text-anchor="end">${r}</text>`).join('');
  el.className = 'detail on';
  el.innerHTML = `<div class="kv">
      <span>Device</span><span>${esc(d.name || 'unnamed')}</span>
      <span>Address</span><span class="mono">${esc(d.address)}</span>
      <span>Modality</span><span>${esc(MODE[d.modality].label)} — <span style="color:var(--dim)">${esc(d.modality_reason)}</span></span>
      <span>Signal</span><span>${d.rssi} dBm smoothed · ${d.rssi_last} last · ≈${fmtM(d.est_m)}</span>
      <span>Trend</span><span>${d.trend == null ? 'not enough samples' : (d.trend > 0 ? '+' : '') + d.trend.toFixed(2) + ' dB/s · ' + tw}</span>
      <span>Samples</span><span>${d.samples} in window · last ${rel(d.age_s)}</span>
    </div>
    <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-label="RSSI over the window">${grid}
      <polyline points="${pts}" fill="none" stroke="${MODE[d.modality].color}" stroke-width="2" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>
    </svg>
    <div class="vnote" style="font-size:11px">RSSI over the window · higher = closer</div>`;
}

// ---------------------------------------------------------------- scope
const cv = $('#scope'), ctx = cv.getContext('2d');
let size = 0, cx = 0, cy = 0, R = 0, hits = [];

function resize(){
  const d = devicePixelRatio || 1, w = cv.clientWidth;
  cv.width = cv.height = Math.round(w * d);
  ctx.setTransform(d, 0, 0, d, 0, 0);
  size = w; cx = cy = w / 2; R = w / 2 - 22;
}
new ResizeObserver(resize).observe(cv);

function polar(frac, ang){ return [cx + Math.cos(ang) * frac * R, cy + Math.sin(ang) * frac * R]; }

function drawScope(t){
  // face
  const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, R);
  g.addColorStop(0, '#0f2219'); g.addColorStop(1, '#08110d');
  ctx.fillStyle = '#0d1117'; ctx.fillRect(0, 0, size, size);
  ctx.beginPath(); ctx.arc(cx, cy, R, 0, Math.PI*2); ctx.fillStyle = g; ctx.fill();

  // spokes + rings
  ctx.strokeStyle = '#1d3a2c'; ctx.lineWidth = 1;
  for (let i = 0; i < 12; i++){
    const a = i * Math.PI / 6;
    ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(...polar(1, a)); ctx.stroke();
  }
  ctx.font = '10px ui-sans-serif,-apple-system,sans-serif'; ctx.textBaseline = 'middle';
  for (const r of RINGS.concat([R_OUT])){
    const f = rssiFrac(r);
    ctx.beginPath(); ctx.arc(cx, cy, f * R, 0, Math.PI*2);
    ctx.strokeStyle = r === R_OUT ? '#2f5a45' : '#1d3a2c'; ctx.lineWidth = r === R_OUT ? 1.5 : 1; ctx.stroke();
    // labels up the 12 o'clock-ish spoke, off the axis line
    const [lx, ly] = polar(f, -Math.PI/2 - 0.09);
    ctx.fillStyle = '#5f8f78'; ctx.textAlign = 'right';
    ctx.fillText(`${r}`, lx - 3, ly);
    ctx.textAlign = 'left'; ctx.fillStyle = '#466b5a';
    const [mx, my] = polar(f, -Math.PI/2 + 0.09);
    ctx.fillText(`≈${fmtM(estM(r))}`, mx + 3, my);
  }

  // sweep (decorative — it does not gate when data appears)
  const sweepA = reduceMotion ? null : ((t / 1000) / SWEEP_S % 1) * Math.PI * 2 - Math.PI/2;
  if (sweepA != null){
    if (ctx.createConicGradient){
      const cg = ctx.createConicGradient(sweepA - 0.9, cx, cy);
      cg.addColorStop(0, 'rgba(63,185,80,0)'); cg.addColorStop(0.143, 'rgba(63,185,80,.16)');
      cg.addColorStop(0.1431, 'rgba(63,185,80,0)'); cg.addColorStop(1, 'rgba(63,185,80,0)');
      ctx.beginPath(); ctx.moveTo(cx, cy); ctx.arc(cx, cy, R, sweepA - 0.9, sweepA); ctx.closePath();
      ctx.fillStyle = cg; ctx.fill();
    }
    ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(...polar(1, sweepA));
    ctx.strokeStyle = 'rgba(63,185,80,.55)'; ctx.lineWidth = 1.5; ctx.stroke();
  }

  // scanner at centre
  ctx.beginPath(); ctx.arc(cx, cy, 4, 0, Math.PI*2); ctx.fillStyle = '#3fb950'; ctx.fill();
  ctx.fillStyle = '#5f8f78'; ctx.textAlign = 'center'; ctx.fillText('G9', cx, cy + 14);
  return sweepA;
}

function drawDevices(t, sweepA){
  const now = performance.now() / 1000;
  hits = [];
  const list = [...devs.values()].filter(d => !hidden.has(d.modality))
                                 .sort((a, b) => a.r < b.r ? 1 : -1);   // far first, near on top
  for (const d of list){
    // ease radius toward target so movement reads as motion, not teleport
    d.r += (d.target - d.r) * Math.min(1, 0.06 * (reduceMotion ? 10 : 1));
    const ang = d.angle, [x, y] = polar(d.r, ang);
    const m = MODE[d.modality] || MODE.unknown;
    const ghost = d.goneAt ? Math.max(0, 1 - (now - d.goneAt) / GHOST_S) : 1;
    // freshness: solid while recently heard, fading toward the window edge
    const ageNow = d.age_s + (now - d.polledAt);
    const fresh = Math.max(0.3, 1 - Math.max(0, ageNow - 10) / Math.max(1, windowS - 10));
    const alpha = fresh * ghost;
    const emph = d.address === selected || d.address === hoverAddr;

    // tail: past positions along the same bearing, older = fainter
    if (d.trail && d.trail.length > 1 && !d.goneAt){
      const tr = d.trail.slice(-24);
      for (let i = 0; i < tr.length - 1; i++){
        const [px, py] = polar(rssiFrac(tr[i][1]), ang);
        ctx.globalAlpha = alpha * (0.08 + 0.32 * i / tr.length);
        ctx.beginPath(); ctx.arc(px, py, 1.8, 0, Math.PI*2); ctx.fillStyle = m.color; ctx.fill();
      }
      ctx.globalAlpha = 1;
    }

    // new-arrival pulse + fresh-advert ping
    const sinceBorn = now - d.born, sincePing = now - d.pinged;
    if (sinceBorn < 1.6 && !reduceMotion){
      ctx.globalAlpha = (1 - sinceBorn / 1.6) * 0.8;
      ctx.beginPath(); ctx.arc(x, y, 8 + sinceBorn * 26, 0, Math.PI*2);
      ctx.strokeStyle = m.color; ctx.lineWidth = 2; ctx.stroke(); ctx.globalAlpha = 1;
    }
    // sweep afterglow: a soft halo just after the beam passes the blip
    if (sweepA != null){
      let dA = (sweepA - ang) % (Math.PI*2); if (dA < 0) dA += Math.PI*2;
      if (dA < 1.2){
        ctx.globalAlpha = (1 - dA / 1.2) * 0.35 * alpha;
        ctx.beginPath(); ctx.arc(x, y, 13, 0, Math.PI*2); ctx.fillStyle = m.color; ctx.fill();
        ctx.globalAlpha = 1;
      }
    }

    const s = emph ? 8 : 6.2 + (sincePing < 0.5 ? 1.2 * (1 - sincePing / 0.5) : 0);
    if (d.goneAt){
      ctx.setLineDash([3, 3]); ctx.globalAlpha = ghost * 0.7;
      glyphPath(ctx, m.glyph, x, y, s); ctx.strokeStyle = m.color; ctx.lineWidth = 1.5; ctx.stroke();
      ctx.setLineDash([]); ctx.globalAlpha = 1;
    } else {
      drawGlyph(ctx, d.modality, x, y, s, alpha, '#08110d');
    }
    if (emph){
      ctx.beginPath(); ctx.arc(x, y, s + 6, 0, Math.PI*2);
      ctx.strokeStyle = '#e6edf3'; ctx.lineWidth = 1.5; ctx.stroke();
    }

    // trend chevron, on the radial line: inward = approaching
    if (!d.goneAt && d.trend != null && Math.abs(d.trend) >= TREND_MIN){
      const inward = d.trend > 0, off = s + 7;
      const dir = inward ? ang + Math.PI : ang;          // unit vector of travel
      const bx = x + Math.cos(dir) * off, by = y + Math.sin(dir) * off;
      const tip = 4.5, wing = 3.6;
      ctx.beginPath();
      ctx.moveTo(bx - Math.cos(dir) * 0 + Math.cos(dir + 2.4) * wing, by + Math.sin(dir + 2.4) * wing);
      ctx.lineTo(bx + Math.cos(dir) * tip * 0.6, by + Math.sin(dir) * tip * 0.6);
      ctx.lineTo(bx + Math.cos(dir - 2.4) * wing, by + Math.sin(dir - 2.4) * wing);
      ctx.strokeStyle = '#e6edf3'; ctx.globalAlpha = alpha; ctx.lineWidth = 1.8; ctx.lineCap = 'round';
      ctx.stroke(); ctx.globalAlpha = 1;
    }

    // selective direct labels: named devices and the focused one
    if (!d.goneAt && (d.name || emph)){
      ctx.font = (emph ? '600 ' : '') + '11px ui-sans-serif,-apple-system,sans-serif';
      ctx.textBaseline = 'middle';
      const right = Math.cos(ang) >= -0.2;
      ctx.textAlign = right ? 'left' : 'right';
      const lx = x + (right ? s + 8 : -(s + 8));
      ctx.globalAlpha = Math.max(0.55, alpha);
      ctx.lineWidth = 3; ctx.strokeStyle = '#08110d';
      const txt = d.name || d.address.slice(-8);
      ctx.strokeText(txt, lx, y - 1); ctx.fillStyle = '#e6edf3'; ctx.fillText(txt, lx, y - 1);
      ctx.globalAlpha = 1;
    }
    if (!d.goneAt) hits.push({x, y, d});
  }
}

function frame(t){
  if (size){ const a = drawScope(t); drawDevices(t, a); }
  requestAnimationFrame(frame);
}

// ---------------------------------------------------------------- hover / click
function nearest(ev){
  const b = cv.getBoundingClientRect(), mx = ev.clientX - b.left, my = ev.clientY - b.top;
  let best = null, bd = 16 * 16;
  for (const h of hits){ const dd = (h.x-mx)**2 + (h.y-my)**2; if (dd < bd){ bd = dd; best = h; } }
  return {best, mx, my};
}
cv.addEventListener('mousemove', ev => {
  const {best, mx, my} = nearest(ev), tip = $('#tip');
  hoverAddr = best ? best.d.address : null;
  if (!best){ tip.style.display = 'none'; return; }
  const d = best.d, [tw] = trendWord(d.trend);
  tip.innerHTML = `<div class="t"></div>
    <div class="r"><span>${esc(MODE[d.modality].label)}</span><span></span></div>
    <div class="r"><span>Signal</span><span>${Math.round(d.rssi)} dBm</span></div>
    <div class="r"><span>Est. distance</span><span>≈${fmtM(d.est_m)}</span></div>
    <div class="r"><span>Trend</span><span>${tw}</span></div>
    <div class="r"><span>Last heard</span><span>${rel(d.age_s)}</span></div>`;
  const tt = tip.querySelector('.t');
  tt.append(glyphCanvas(d.modality));
  tt.append(document.createTextNode(d.name || d.address));
  tip.style.display = 'block';
  const w = tip.offsetWidth, h = tip.offsetHeight, W = cv.clientWidth;
  tip.style.left = Math.min(W - w - 4, Math.max(4, mx + 14)) + 'px';
  tip.style.top = Math.max(4, my - h - 10 < 0 ? my + 16 : my - h - 10) + 'px';
});
cv.addEventListener('mouseleave', () => { hoverAddr = null; $('#tip').style.display = 'none'; });
cv.addEventListener('click', ev => {
  const {best} = nearest(ev);
  selected = best ? (selected === best.d.address ? null : best.d.address) : null;
  renderSide();
});

// rows are rebuilt every poll, so clear hover on the stable container
$('#list').addEventListener('mouseleave', () => hoverAddr = null);

document.querySelectorAll('#win button').forEach(b => b.onclick = () => {
  document.querySelectorAll('#win button').forEach(x => x.classList.remove('on'));
  b.classList.add('on'); windowS = parseInt(b.dataset.w, 10); poll();
});

resize();
requestAnimationFrame(frame);
poll(); pollHealth();
setInterval(poll, POLL_MS);
setInterval(pollHealth, HEALTH_MS);
// keep "Ns ago" honest between polls
setInterval(() => { if (!apiError) renderSide(); }, 5000);
</script>
</body>
</html>
"""
