#!/usr/bin/env python3
"""
BLE Presence Dashboard — read-only web UI over /root/.ble-presence/ble.db

Design notes:
  * The SQLite DB is opened READ-ONLY (mode=ro) so this UI can never corrupt
    or lock the live daemon's database.
  * Health comes straight from health.json, so the page itself reports when the
    logger is STALLED or WEDGED rather than silently showing stale data.
  * Sparse history is rendered honestly (real gaps, no interpolation).

Served on 0.0.0.0:8092.
"""
import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse, JSONResponse

import radar

DB_PATH = Path(os.environ.get("BLE_DB", "/root/.ble-presence/ble.db"))
HEALTH_PATH = Path(os.environ.get("BLE_HEALTH", "/root/.ble-presence/health.json"))
PORT = int(os.environ.get("BLE_DASH_PORT", "8092"))

app = FastAPI(title="BLE Presence Dashboard")


def db():
    """Read-only connection. Fails loudly rather than silently degrading."""
    uri = f"file:{DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def iso(ts):
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except Exception:
        return None


def clean_name(addr, name):
    """Daemon stores unnamed devices as the address with dashes; treat as unnamed."""
    if not name:
        return None
    if name.replace("-", ":").upper() == (addr or "").upper():
        return None
    return name


radar.register(app, lambda: db(), lambda a, n: clean_name(a, n))


@app.get("/api/health")
def api_health():
    """Live daemon state, plus a derived verdict."""
    out = {"available": False}
    try:
        h = json.loads(HEALTH_PATH.read_text())
    except Exception as e:
        out["error"] = f"health.json unreadable: {e}"
        return JSONResponse(out)

    out.update(h)
    out["available"] = True
    out["last_sighting_iso"] = iso(h.get("last_sighting_at"))
    out["updated_at_iso_local"] = iso(h.get("updated_at"))

    # Derived verdict — the whole point of the health file.
    if h.get("wedged"):
        out["verdict"] = "WEDGED"
        out["verdict_note"] = "Bluetooth adapter unresponsive. Needs host reboot."
    elif not h.get("discovering"):
        out["verdict"] = "STALLED"
        out["verdict_note"] = "Not discovering — discovery re-arm failing."
    elif h.get("stale"):
        out["verdict"] = "STALLED"
        out["verdict_note"] = "No capture within stale threshold — scanner suspect."
    elif (h.get("seconds_since_last_sighting") or 0) < (h.get("stale_after_seconds") or 600):
        out["verdict"] = "HEALTHY"
        out["verdict_note"] = "Scanning; quiet periods are normal."
    else:
        out["verdict"] = "UNKNOWN"
        out["verdict_note"] = ""
    return JSONResponse(out)


@app.get("/api/summary")
def api_summary(hours: int = Query(24, ge=1, le=24 * 90)):
    """Headline counts for the selected window."""
    since = time.time() - hours * 3600
    c = db()
    try:
        q = lambda s, *a: c.execute(s, a).fetchone()[0]
        return JSONResponse(
            {
                "window_hours": hours,
                "since_iso": iso(since),
                "sightings": q("select count(*) from sightings where seen_at >= ?", since),
                "events": q("select count(*) from events where occurred_at >= ?", since),
                "devices_seen": q(
                    "select count(distinct address) from sightings where seen_at >= ?", since
                ),
                "arrivals": q(
                    "select count(*) from events where occurred_at >= ? and event_type='arrived'",
                    since,
                ),
                "departures": q(
                    "select count(*) from events where occurred_at >= ? and event_type='disappeared'",
                    since,
                ),
                "devices_total": q("select count(distinct address) from sightings"),
                "events_total": q("select count(*) from events"),
                "first_sighting_iso": iso(q("select min(seen_at) from sightings")),
                "last_sighting_iso": iso(q("select max(seen_at) from sightings")),
            }
        )
    finally:
        c.close()


@app.get("/api/devices")
def api_devices(hours: int = Query(24, ge=1, le=24 * 90), limit: int = Query(200, ge=1, le=2000)):
    """Per-device rollup in the window. Latest sighting gives rssi + name."""
    since = time.time() - hours * 3600
    c = db()
    try:
        rows = c.execute(
            """
            select s.address,
                   count(*)              as sightings,
                   min(s.seen_at)        as first_seen,
                   max(s.seen_at)        as last_seen,
                   max(s.rssi)           as best_rssi,
                   avg(s.rssi)           as avg_rssi
            from sightings s
            where s.seen_at >= ?
            group by s.address
            order by last_seen desc
            limit ?
            """,
            (since, limit),
        ).fetchall()

        out = []
        for r in rows:
            nm = c.execute(
                "select name from sightings where address=? and name is not null "
                "and name != '' order by seen_at desc limit 1",
                (r["address"],),
            ).fetchone()
            out.append(
                {
                    "address": r["address"],
                    "name": clean_name(r["address"], nm[0] if nm else None),
                    "sightings": r["sightings"],
                    "first_seen_iso": iso(r["first_seen"]),
                    "last_seen_iso": iso(r["last_seen"]),
                    "last_seen_ts": r["last_seen"],
                    "best_rssi": r["best_rssi"],
                    "avg_rssi": round(r["avg_rssi"], 1) if r["avg_rssi"] is not None else None,
                    "minutes_since": round((time.time() - r["last_seen"]) / 60, 1),
                }
            )
        return JSONResponse(out)
    finally:
        c.close()


@app.get("/api/events")
def api_events(hours: int = Query(24, ge=1, le=24 * 90), limit: int = Query(300, ge=1, le=2000)):
    since = time.time() - hours * 3600
    c = db()
    try:
        rows = c.execute(
            """select address, event_type, details, occurred_at
               from events where occurred_at >= ?
               order by occurred_at desc limit ?""",
            (since, limit),
        ).fetchall()
        return JSONResponse(
            [
                {
                    "address": r["address"],
                    "name": clean_name(r["address"], r["details"]),
                    "event_type": r["event_type"],
                    "occurred_at_iso": iso(r["occurred_at"]),
                    "ts": r["occurred_at"],
                }
                for r in rows
            ]
        )
    finally:
        c.close()


@app.get("/api/timeline")
def api_timeline(hours: int = Query(24, ge=1, le=24 * 90), buckets: int = Query(48, ge=6, le=200)):
    """Sightings per bucket, plus buckets with NO data reported as null so the
    chart shows honest gaps instead of a misleading continuous line."""
    now = time.time()
    start = now - hours * 3600
    width = (now - start) / buckets

    c = db()
    try:
        rows = c.execute(
            "select seen_at from sightings where seen_at >= ? order by seen_at", (start,)
        ).fetchall()
    finally:
        c.close()

    series = [{"t": start + i * width, "count": 0} for i in range(buckets)]
    for r in rows:
        idx = int((r["seen_at"] - start) / width)
        if 0 <= idx < buckets:
            series[idx]["count"] += 1
    for p in series:
        p["iso"] = iso(p["t"])
    return JSONResponse({"bucket_seconds": width, "series": series})


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>BLE Presence — dashboard</title>
<style>
  :root{
    --bg:#0d1117; --panel:#161b22; --panel2:#1c2230; --line:#2a3441;
    --tx:#e6edf3; --dim:#8b98a5; --accent:#4fa3ff;
    --ok:#3fb950; --warn:#d29922; --bad:#f85149; --info:#8b949e;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--tx);
       font:14px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif}
  header{position:sticky;top:0;z-index:5;background:rgba(13,17,23,.95);
         backdrop-filter:blur(8px);border-bottom:1px solid var(--line);padding:14px 20px}
  h1{margin:0;font-size:17px;font-weight:650;letter-spacing:.2px}
  h1 span{color:var(--dim);font-weight:400;font-size:13px}
  .wrap{max-width:1180px;margin:0 auto;padding:20px}
  .bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px}
  .seg{display:flex;border:1px solid var(--line);border-radius:8px;overflow:hidden}
  .seg button{background:transparent;color:var(--dim);border:0;padding:6px 13px;cursor:pointer;
              font-size:13px;font-family:inherit}
  .seg button:hover{color:var(--tx);background:var(--panel2)}
  .seg button.on{background:var(--accent);color:#04101f;font-weight:650}
  .btn{background:var(--panel);color:var(--tx);border:1px solid var(--line);border-radius:8px;
       padding:6px 13px;cursor:pointer;font-size:13px;font-family:inherit}
  .btn:hover{border-color:var(--accent);color:var(--accent)}
  .verdict{display:flex;align-items:center;gap:9px;padding:11px 15px;border-radius:9px;
           background:var(--panel);border:1px solid var(--line);margin-bottom:18px;flex-wrap:wrap}
  .dot{width:9px;height:9px;border-radius:50%;flex:0 0 auto}
  .dot.ok{background:var(--ok);box-shadow:0 0 8px var(--ok)}
  .dot.warn{background:var(--warn);box-shadow:0 0 8px var(--warn)}
  .dot.bad{background:var(--bad);box-shadow:0 0 8px var(--bad)}
  .dot.info{background:var(--info)}
  .vtext{font-weight:650;letter-spacing:.3px}
  .vnote{color:var(--dim);font-size:13px}
  .stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:18px}
  .stat{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:13px 15px}
  .stat .k{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.7px}
  .stat .v{font-size:23px;font-weight:650;margin-top:3px;font-variant-numeric:tabular-nums}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:11px;
        padding:16px;margin-bottom:18px}
  .card h2{margin:0 0 12px;font-size:13px;text-transform:uppercase;letter-spacing:.8px;color:var(--dim);font-weight:600}
  svg{width:100%;height:190px;display:block}
  .gapnote{color:var(--dim);font-size:12px;margin-top:8px}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th{text-align:left;color:var(--dim);font-size:11px;text-transform:uppercase;
     letter-spacing:.6px;padding:7px 9px;border-bottom:1px solid var(--line);font-weight:600}
  td{padding:7px 9px;border-bottom:1px solid #1e252e;font-variant-numeric:tabular-nums}
  tr:last-child td{border-bottom:0}
  tbody tr:hover{background:var(--panel2)}
  .mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
  .nm{font-weight:600}
  .unnamed{color:var(--dim);font-style:italic;font-weight:400}
  .pill{display:inline-block;padding:1px 8px;border-radius:20px;font-size:11px;font-weight:650}
  .pill.arr{background:#12351f;color:var(--ok);border:1px solid #1f6f37}
  .pill.dep{background:#3a1d1d;color:var(--bad);border:1px solid #7d2c26}
  .pill.other{background:#252c38;color:var(--dim);border:1px solid var(--line)}
  .sig{display:inline-flex;gap:2px;align-items:flex-end;height:12px;vertical-align:middle}
  .sig i{width:3px;background:var(--accent);border-radius:1px;opacity:.28}
  .sig i.on{opacity:1}
  .empty{color:var(--dim);padding:22px 4px;text-align:center;font-size:13px}
  .warnbox{background:#3a2d10;border:1px solid #7d5f16;color:#e8d19a;
           padding:11px 14px;border-radius:9px;margin-bottom:18px;font-size:13px}
  .foot{color:var(--dim);font-size:12px;text-align:center;padding:10px 0 26px}
  .foot a{color:var(--accent);text-decoration:none}
  @media(max-width:620px){
    .hide-sm{display:none}
    .stat .v{font-size:19px}
    h1{font-size:15px}
  }
</style>
</head>
<body>
<header>
  <h1>BLE Presence <span>· /root/.ble-presence/ble.db</span></h1>
  <div class="bar">
    <div class="seg" id="win">
      <button data-h="6">6h</button>
      <button data-h="24" class="on">24h</button>
      <button data-h="168">7d</button>
      <button data-h="720">30d</button>
      <button data-h="0">All</button>
    </div>
    <button class="btn" id="reload">↻ Refresh</button>
    <a class="btn" href="/radar" style="text-decoration:none">◎ Radar</a>
    <span class="vnote" id="upd"></span>
  </div>
</header>

<div class="wrap">
  <div class="verdict" id="verdict">
    <span class="dot info"></span><span class="vtext">Loading…</span>
  </div>

  <div class="stats" id="stats"></div>

  <div class="card">
    <h2>Sightings over time</h2>
    <svg id="chart" viewBox="0 0 1000 190" preserveAspectRatio="none"></svg>
    <div class="gapnote" id="gapnote"></div>
  </div>

  <div class="card">
    <h2>Devices <span id="devcount" style="text-transform:none;letter-spacing:0"></span></h2>
    <div id="devwrap"><div class="empty">Loading…</div></div>
  </div>

  <div class="card">
    <h2>Recent events</h2>
    <div id="evwrap"><div class="empty">Loading…</div></div>
  </div>

  <div class="foot">
    Read-only view. Live status from <span class="mono">health.json</span> ·
    <a href="/api/health">/api/health</a> ·
    <a href="/api/summary">/api/summary</a> ·
    <a href="/api/devices">/api/devices</a> ·
    <a href="/api/events">/api/events</a> ·
    <a href="/api/timeline">/api/timeline</a>
  </div>
</div>

<script>
let hours = 24;
const $ = s => document.querySelector(s);

function esc(s){ return (s??'').toString().replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

function bars(rssi){
  // -100..-40 dBm -> 1..5 bars
  const n = rssi == null ? 0 : Math.max(1, Math.min(5, Math.round((rssi + 100) / 12)));
  return `<span class="sig">${[1,2,3,4,5].map(i=>`<i class="${i<=n?'on':''}" style="height:${3+i*2}px"></i>`).join('')}</span>`;
}

function rel(mins){
  if (mins == null) return '—';
  if (mins < 1) return 'just now';
  if (mins < 60) return Math.round(mins) + 'm ago';
  if (mins < 1440) return (mins/60).toFixed(1) + 'h ago';
  return (mins/1440).toFixed(1) + 'd ago';
}

async function get(url){
  const r = await fetch(url, {cache:'no-store'});
  if (!r.ok) throw new Error(url + ' -> HTTP ' + r.status);
  return r.json();
}

function drawChart(data){
  const el = $('#chart'), W = 1000, H = 190, pad = 24;
  const s = data.series, max = Math.max(1, ...s.map(p=>p.count));
  const bw = (W - pad*2) / s.length;
  let bars = '', grid = '';
  for (let g = 0; g <= 4; g++){
    const y = pad + (H - pad*2) * (g/4);
    grid += `<line x1="${pad}" y1="${y}" x2="${W-pad}" y2="${y}" stroke="#2a3441" stroke-width="1"/>`;
  }
  s.forEach((p,i)=>{
    if (p.count === 0) return;   // honest gap: draw nothing
    const h = Math.max(1.5, (H - pad*2) * (p.count / max));
    bars += `<rect x="${(pad + i*bw + 1).toFixed(1)}" y="${(H-pad-h).toFixed(1)}"
             width="${Math.max(1.5, bw-2).toFixed(1)}" height="${h.toFixed(1)}"
             fill="#4fa3ff" rx="1.5"><title>${esc(p.iso)} · ${p.count} sightings</title></rect>`;
  });
  el.innerHTML = grid + bars +
    `<text x="${pad}" y="${H-6}" fill="#8b98a5" font-size="11">${esc(s[0]?.iso||'')}</text>
     <text x="${W-pad}" y="${H-6}" fill="#8b98a5" font-size="11" text-anchor="end">${esc(s[s.length-1]?.iso||'')}</text>
     <text x="${pad}" y="14" fill="#8b98a5" font-size="11">peak ${max}/bucket</text>`;
}

function renderHealth(h){
  const v = $('#verdict');
  const cls = h.verdict === 'HEALTHY' ? 'ok'
            : (h.verdict === 'WEDGED' ? 'bad'
            : (h.verdict === 'STALLED' ? 'warn' : 'info'));
  const bits = [];
  if (h.available){
    bits.push(`discovering ${h.discovering ? 'yes' : 'no'}`);
    if (h.seconds_since_last_sighting != null)
      bits.push(`last sighting ${rel(h.seconds_since_last_sighting/60)}`);
    bits.push(`${h.currently_visible ?? 0} visible now`);
    bits.push(`uptime ${(h.uptime_seconds/3600).toFixed(1)}h`);
    bits.push(`re-arms ${h.rearm_count}, failed ${h.consecutive_rearm_failures}`);
  }
  v.innerHTML = `<span class="dot ${cls}"></span>
    <span class="vtext">${esc(h.verdict || 'UNKNOWN')}</span>
    <span class="vnote">${esc(h.verdict_note || h.error || '')}</span>
    <span class="vnote" style="margin-left:auto">${esc(bits.join(' · '))}</span>`;
}

function renderStats(s){
  const cells = [
    ['Sightings', s.sightings], ['Devices seen', s.devices_seen],
    ['Arrivals', s.arrivals], ['Departures', s.departures],
    ['Events', s.events], ['Devices (all time)', s.devices_total],
  ];
  $('#stats').innerHTML = cells.map(([k,v]) =>
    `<div class="stat"><div class="k">${k}</div><div class="v">${(v??0).toLocaleString()}</div></div>`
  ).join('');
}

function renderDevices(rows){
  $('#devcount').textContent = `· ${rows.length} in window`;
  if (!rows.length){
    $('#devwrap').innerHTML = '<div class="empty">No sightings in this window.</div>';
    return;
  }
  $('#devwrap').innerHTML = `<table><thead><tr>
    <th>Device</th><th>Address</th><th>Signal</th><th>Best</th><th>Avg</th>
    <th>Sightings</th><th>Last seen</th></tr></thead><tbody>`
    + rows.map(d => `<tr>
      <td>${d.name ? `<span class="nm">${esc(d.name)}</span>` : '<span class="unnamed">unnamed</span>'}</td>
      <td class="mono" style="color:#8b98a5">${esc(d.address)}</td>
      <td>${bars(d.best_rssi)}</td>
      <td>${d.best_rssi ?? '—'}</td>
      <td>${d.avg_rssi ?? '—'}</td>
      <td>${d.sightings.toLocaleString()}</td>
      <td>${rel(d.minutes_since)}</td>
    </tr>`).join('') + '</tbody></table>';
}

function renderEvents(rows){
  if (!rows.length){
    $('#evwrap').innerHTML = '<div class="empty">No events in this window.</div>';
    return;
  }
  $('#evwrap').innerHTML = `<table><thead><tr>
    <th>When</th><th>Event</th><th>Device</th><th class="mono">Address</th></tr></thead><tbody>`
    + rows.map(e => {
      const t = e.event_type || '';
      const cls = t === 'arrived' ? 'arr' : (t === 'disappeared' ? 'dep' : 'other');
      return `<tr>
        <td>${esc(e.occurred_at_iso || '')}</td>
        <td><span class="pill ${cls}">${esc(t)}</span></td>
        <td>${e.name ? `<span class="nm">${esc(e.name)}</span>` : '<span class="unnamed">unnamed</span>'}</td>
        <td class="mono" style="color:#8b98a5">${esc(e.address)}</td>
      </tr>`;
    }).join('') + '</tbody></table>';
}

async function load(){
  $('#upd').textContent = 'refreshing…';
  const q = hours ? `?hours=${hours}` : '';
  try{
    const [h, s, d, e, t] = await Promise.all([
      get('/api/health'),
      get('/api/summary' + q),
      get('/api/devices' + q),
      get('/api/events' + q),
      get('/api/timeline' + q),
    ]);
    renderHealth(h);
    renderStats(s);
    drawChart(t);
    renderDevices(d);
    renderEvents(e);
    const gaps = t.series.filter(p => p.count === 0).length;
    $('#gapnote').textContent =
      `Sparse history is expected — the logger was broken for most of its life. ` +
      `${gaps}/${t.series.length} buckets in this window have no data and are left blank ` +
      `(not interpolated). Coverage: ${s.first_sighting_iso || '—'} → ${s.last_sighting_iso || '—'}`;
    $('#upd').textContent = 'updated ' + new Date().toLocaleTimeString();
  }catch(err){
    $('#upd').textContent = 'error: ' + err.message;
    renderHealth({verdict:'UNKNOWN', verdict_note:'API error: ' + err.message});
  }
}

document.querySelectorAll('#win button').forEach(b => {
  b.onclick = () => {
    document.querySelectorAll('#win button').forEach(x => x.classList.remove('on'));
    b.classList.add('on');
    hours = parseInt(b.dataset.h, 10);
    load();
  };
});
$('#reload').onclick = load;
load();
setInterval(load, 60000);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
