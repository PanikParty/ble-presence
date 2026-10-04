# ESP32 Presence Sensor — Implementation Guide

How to add an ESP32 as a BLE presence sensor in this network. The collector
already speaks the protocol; an ESP32 only needs to produce the same JSON.

**This has not been flashed or tested yet.** It is a design + reference sketch,
written so the work is a fill-in-the-blanks exercise rather than a design
project. Treat every unbounded loop below as a starting point.

## Why an ESP32 changes the game

The G9/Framework/Orin1 comparison showed Linux hosts are limited by their
adapters: G9's AX201 captured ~5.8 ads/min while Orin1's Realtek captured
~10.2/min **from the same physical location**. An ESP32 is a dedicated radio
with a single job, draws ~0.5 W, and costs ~$5. Several of them distributed
around the property give you something no single host can: **spatial
resolution**. One sensor tells you a device is nearby; four tell you *where*.

## What the ESP32 must do

1. Scan BLE continuously (passive scan is enough and uses less power).
2. Buffer sightings in RAM.
3. POST JSON batches to the collector.
4. Send a heartbeat every 60s even with nothing to report.
5. Survive collector downtime without losing data (bounded buffer).

## Hardware

| Part | Note |
|------|------|
| ESP32 (classic or S3/C3) | Any variant with BLE. ESP32-C3 is cheapest. |
| USB power | 5 V; a wall wart is fine. No battery needed if mains-powered. |
| (optional) enclosure | Room sensors live in the open. |

## Arduino sketch (reference)

Target: Arduino-ESP32 core 3.x. Uses `NimBLE-Arduino` for the smaller footprint.

```cpp
#include <WiFi.h>
#include <HTTPClient.h>
#include <NimBLEDevice.h>
#include <ArduinoJson.h>

// ---- config: change these per node -----------------------------------------
static const char* WIFI_SSID   = "YOUR_SSID";
static const char* WIFI_PASS   = "YOUR_PASS";
static const char* SENSOR_ID   = "esp32-kitchen";   // lowercase, unique
static const char* COLLECTOR   = "http://192.168.2.144:8093/ingest";

// ---- tuning ----------------------------------------------------------------
static const uint32_t FLUSH_MS      = 5000;   // flush interval
static const size_t   FLUSH_BATCH   = 25;     // flush early at this size
static const size_t   BUFFER_MAX    = 500;    // ~500 * ~120B ~= 60 KB, fits ESP32
static const uint32_t HEARTBEAT_MS  = 60000;

static NimBLEAdvertisedDevice* advDevice = nullptr;
static volatile bool     newDevice = false;
static uint32_t lastFlush = 0, lastHeartbeat = 0;

// ---- JSON-escaped string helper --------------------------------------------
static String jsonEsc(const char* s) {
  String out;
  if (!s) return out;
  for (const char* p = s; *p; ++p) {
    char c = *p;
    if (c == '"' || c == '\\') { out += '\\'; out += c; }
    else if ((unsigned char)c < 0x20) { /* drop control chars */ }
    else out += c;
  }
  return out;
}

// ---- scan callback ---------------------------------------------------------
class ScanCB : public NimBLEAdvertisedDeviceCallbacks {
  void onResult(NimBLEAdvertisedDevice* dev) override {
    if (!advDevice) {                 // keep only the newest, like a queue of 1
      advDevice = new NimBLEAdvertisedDevice(*dev);
      newDevice = true;
    }
  }
};

void startScan() {
  NimBLEScan* scan = NimBLEDevice::getScan();
  scan->setAdvertisedDeviceCallbacks(new ScanCB(), false);  // false = want dupes
  scan->setActiveScan(false);      // passive: cheaper, still gets addr+RSSI
  scan->setInterval(100);
  scan->setWindow(99);             // ~99% duty cycle
  scan->start(0, nullptr, false);  // 0 = scan forever
}
```

### The ingest POST

Build the same shape the protocol requires. Keep the buffer as a small ring so
a long outage cannot exhaust RAM — the ESP32 has ~300 KB usable, so 500 entries
is a comfortable ceiling.

```cpp
static String buffer;              // newline-delimited JSON objects
static size_t buffered = 0;

void enqueue(NimBLEAdvertisedDevice* dev) {
  String addr = dev->getAddress().toString().c_str();
  addr.toUpperCase();
  String name = jsonEsc(dev->haveName() ? dev->getName().c_str() : "");

  int rssi = dev->getRSSI();
  char ts[24];
  snprintf(ts, sizeof(ts), "%.3f", (double)millis() / 1000.0);  // see note below

  String obj = "{\"address\":\"" + addr + "\",\"name\":\"" + name +
               "\",\"rssi\":" + String(rssi) + ",\"seen_at\":" + String(ts) + "}";

  if (buffered > 0) buffer += ",";
  buffer += obj;
  buffered++;

  if (buffered >= FLUSH_BATCH) flush();
}
```

> **Timestamp note.** `millis()/1000` is *not* a Unix epoch — it is time since
> boot. The collector accepts it but will store a nonsense `seen_at`. Two real
> options: (a) add an NTP client (`configTime()` + `gettimeofday()`) so the
> node sends true epoch seconds, or (b) omit `seen_at` entirely and let the
> collector stamp receive-time. **For a first deployment, omit it** — the
> collector handles a missing `seen_at` correctly, and receive-time ordering is
> adequate for presence. Add NTP later if you need per-node timing precision.

```cpp
void flush() {
  if (buffered == 0) return;
  if (WiFi.status() != WL_CONNECTED) return;   // keep the buffer

  String body = "{\"sensor_id\":\"" + String(SENSOR_ID) +
                "\",\"sensor_kind\":\"esp32\",\"batch\":[" + buffer + "]}";

  HTTPClient http;
  http.begin(COLLECTOR);
  http.addHeader("Content-Type", "application/json");
  int code = http.POST(body);
  http.end();

  if (code == 200) {
    buffer = ""; buffered = 0;                 // only clear on confirmed 200
  } else if (buffered > BUFFER_MAX) {
    buffer = ""; buffered = 0;                 // drop rather than OOM
  }
}

void heartbeat() {
  if (WiFi.status() != WL_CONNECTED) return;
  String body = "{\"sensor_id\":\"" + String(SENSOR_ID) +
                "\",\"sensor_kind\":\"esp32\",\"batch\":[],"
                "\"health\":{\"uptime_seconds\":" + String(millis() / 1000) + "}}";
  HTTPClient http;
  http.begin(COLLECTOR);
  http.addHeader("Content-Type", "application/json");
  http.POST(body);
  http.end();
}
```

### `loop()`

```cpp
void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    delay(5000);
    return;
  }
  if (newDevice && advDevice) {
    enqueue(advDevice);
    delete advDevice; advDevice = nullptr; newDevice = false;
  }
  uint32_t now = millis();
  if (now - lastFlush >= FLUSH_MS)     { flush();     lastFlush = now; }
  if (now - lastHeartbeat >= HEARTBEAT_MS) { heartbeat(); lastHeartbeat = now; }
}
```

## Registering the node

Nothing to register — the collector learns sensors on first contact. After the
node POSTs once, it appears in the registry:

```bash
curl -s http://192.168.2.144:8093/sensors | jq '.sensors[] | {sensor_id, sensor_kind, total_sightings}'
```

and in the dashboard's **Sensors** panel with `kind=esp32`.

## Practical notes

- **MAC randomisation.** Modern phones rotate their BLE address every ~15 min.
  Presence detection via raw MAC is therefore approximate. Either accept it
  (dwell-times still work), or match on a stable advertised name / iBeacon UUID
  for the devices you actually care about.
- **Duty cycle.** Continuous scanning at 99% will hear most advertising devices.
  Lowering the window saves power but drops weaker devices — the same
  sensitivity/duty-cycle tradeoff that made G9 the weakest of the three hosts.
- **Placement.** Height matters more than people expect. A node on the floor or
  inside a metal enclosure loses a large fraction of its range.
- **Collector is a single point of failure.** With one collector, an outage
  means every node buffers. That is by design (nodes are safe), but it means
  the collector's host should be the most reliable machine available — not the
  one with the weakest radio. G9 owns the collector for exactly this reason.
