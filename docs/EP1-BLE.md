# EP1 as a BLE detector

For reusable bridge installation, CLI options, offline tests and a separate
service instance for each additional sensor, see
[the ESPHome bridge setup guide](../esphome_bridge/README.md). The commands below
also document the original, still-running G9 deployment.

## Working deployment

The USB-connected Everything Presence One has been converted into a Wi-Fi BLE detector without discarding its mmWave, PIR or environmental sensors.

| Item | Value |
|---|---|
| Sensor ID | `ep1-office` (renamed from `ep1-20f218` on 2026-10-18) |
| ESPHome hostname | `everything-presence-one-20f218.local` |
| Observed DHCP address | `192.168.2.121` — rediscover if it changes |
| Wi-Fi MAC | `A8:42:E3:20:F2:18` |
| Bluetooth MAC | `A8:42:E3:20:F2:1A` |
| Native API | TCP 6053, existing LAN-only device configuration |
| Firmware | ESPHome 2026.9.0 / EP1 project 1.2.17 |
| G9 bridge unit | `ble-esphome-ep1.service` |
| Deployed source | `/opt/ble-presence/esphome_bridge/bridge.py` |
| Collector | `http://127.0.0.1:8093/ingest` |
| Dashboard | `http://192.168.2.144:8092/` |
| Radar | `http://192.168.2.144:8092/radar` |

Two EP1s now feed the collector through independent bridge processes:

| Sensor ID | Wi-Fi MAC | ESPHome hostname | Observed DHCP IP | Bridge unit |
|---|---|---|---|---|
| `ep1-office` (was `ep1-20f218`) | `A8:42:E3:20:F2:18` | `everything-presence-one-20f218.local` | `192.168.2.121` | `ble-esphome-ep1.service` |
| `ep1-d7231c` | `E0:5A:1B:D7:23:1C` | `everything-presence-one-d7231c.local` | `192.168.2.188` | `ble-esphome@d7231c.service` |

Use hostnames rather than assuming these DHCP addresses are permanent. The second
unit uses the reusable template and its own `/etc/ble-presence/d7231c.env`; no
shared bridge-code change was needed. USB supplies power; data travels over Wi-Fi.

**Identity vs location.** A sensor ID names the *unit* until the unit is given a
permanent room, at which point renaming it makes per-room analysis possible. The
rename is a one-line change to the bridge's `--sensor-id` (or `BLE_SENSOR_ID`),
then a restart; observations recorded before the change stay attributed to the old
id in `sightings`, so history is split rather than rewritten. After a rename,
delete the orphaned `sensors` row — the collector registry is contact-based, so a
stale entry would otherwise be reported as a node that stopped checking in.

This unit was renamed to `ep1-office` on 2026-10-18 when it was permanently
placed on top of the Framework Desktop; 564,719 historical observations remain
attributed to `ep1-20f218`.

Current EP1 identities (2026-10-18):

| Sensor ID | Unit (Bluetooth MAC suffix) | Where |
|---|---|---|
| `ep1-office` | `20f218` | office, on the Framework Desktop |
| `ep1-livingroom` | `2076e0` | living room — was `ep1-2076e0` |
| `ep1-laundryroom` | `d7231c` | laundry room — was `ep1-d7231c` |
| `ep1-garage` | `d72434` | garage — was `ep1-d72434` |
| `ep1-shed` | `d72734` | shed, mounted on G9 — converted from stock firmware |

Every EP1 now carries a place name. The unit id (MAC suffix) stays in the table so
a device can always be traced back to its hardware regardless of what the room is
called later.

### Converting a stock unit (worked example: d72734, 2026-10-19)

A unit still on the factory image is useless to us: it reports
`bluetooth_proxy_feature_flags: 0` and the bridge refuses it with
`no BLE proxy support`. Ordered procedure, all of which was needed:

1. **Wi-Fi first, on the device's own portal** — phone joins the open AP
   `everything-presence-one-<suffix>`, browses `http://192.168.4.1`, picks
   `whitebox2.4Ghz`, types the password on that page. Never handle the Wi-Fi
   password in chat; the device's scan shows the SSID, so provisioning works
   wherever it is installed.
2. **Back up the full 4 MB flash** before writing anything. A second read
   differs only inside NVS (`0x9000–0xE000`) — the device rewrites Wi-Fi
   preferences between boots — so compare bootloader/partition/OTA/application
   regions separately rather than expecting whole-image equality.
3. **Verify the partition layout matches the tested baseline**: `nvs 0x9000`,
   `otadata 0xe000`, `app0 0x10000 size 0x1c0000`, `app1 0x1d0000`, `eeprom`,
   `spiffs`.
4. **Write app0 only** with the vendor BLE OTA application
   (`everything-presence-one-ble-esp32/everything-presence-one-esp32.ota.bin`,
   1,377,744 bytes, sha256 `7803e911…`). Bootloader, partition table, NVS and
   EEPROM are untouched, so the unit keeps its Wi-Fi credentials and IP.
5. **Verify**: esptool reports "Hash of data verified", then the API must read
   `2026.9.0`, `project 1.2.17`, `bluetooth_proxy_feature_flags: 255`, and the
   occupancy sensors must still report (occupancy/PIR/mmWave/temperature/
   humidity/illuminance). Re-enable the bridge and expect raw observations
   within seconds.

This unit's original stock flash: `/root/ep1-flash-backups/d72734-stock-esphome-2023.10.6.bin`
(4,194,304 bytes, sha256 `c3540d9d…`, root-only — it contains Wi-Fi credentials).

Renaming leaves history under the old id and creates a fresh registry row; delete
the orphaned `sensors` row for the old id so a retired name is not reported as a
node that stopped checking in.

The second unit's original app0 and partition table matched the first unit's
pre-conversion baseline byte-for-byte. Its own full flash was privately backed up
and verified, then only its app0 was updated. After conversion and device/service
restart tests, all six presence/environmental readings remained available and
actual BLE sightings resumed automatically. The first bridge PID stayed unchanged
and its sightings continued increasing throughout. These checks do not establish
a physical PCB revision or guarantee identical hardware in the remaining units.

## Why this works

The vendor BLE firmware exposes a **raw advertisement feed** through ESPHome's native API. On this tested firmware, `subscribe_bluetooth_le_advertisements` returned no parsed observations, but `subscribe_bluetooth_le_raw_advertisements` worked. A silent parsed feed must not be mistaken for a failed radio.

The bridge decodes observed MAC, name, RSSI, manufacturer bytes, 16-bit service UUID lists and advertised transmit power. Timestamps are the G9 receive time of actual callbacks, not ESP uptime. It tags every persisted observation with a unique sensor ID. mmWave/PIR are kept as separate occupancy evidence and never fabricated into BLE sightings.

The bridge reports at most one actual observation per BLE address per 10 seconds by default, while keeping an unsampled raw-frame counter. New addresses are reported immediately and batches flush on 25 selected observations or five seconds. This reduces SQLite growth; it is not a claim that every radio packet is persisted. Modern BLE addresses can rotate, so address counts are not counts of people or physical devices. RSSI is not a reliable metric distance, and the existing radar's angle remains cosmetic rather than a measured bearing.

## Verified results

- Full 4 MB device flash backed up privately and independently verified against device flash.
- Application-only update independently verified; original bootloader, partition table, Wi-Fi NVS, EEPROM and OTA-selection data retained.
- Native capture: 2,868 real raw observations across 35 addresses in 119.78 seconds.
- Bounded live collector test: 1,827 raw observations, 189 selected observations committed across 32 addresses, zero buffer drops. Real named examples included a Hue Lamp. Collector and dashboard APIs both read back the EP1.
- 29 unit/regression tests pass, including malformed data, schema field names, ACK validation, batching, dropped-buffer accounting, custom sampling interval, actual concurrent-arrival retention, heartbeat health and subscription cleanup. Regression tests were exercised against the defective predecessor before the corrected implementation.
- A local-only HTTP integration test ran the actual bridge disconnected from ESPHome for 65 seconds; it still posted an empty heartbeat with `connected=false`, `discovering=false`, `stale=true`. No synthetic sightings were sent to production.
- A local-only receiver returned HTTP 503 initially while the bridge received real EP1 advertisements, then recovered. The bridge retained and drained 80 selected real observations, with zero remaining queued and zero drops. The production collector was not stopped.
- EP1 restart while the installed bridge was running: the **same bridge PID** reconnected automatically, reported scanner-not-running during BLE initialization, then resumed real ingest. New data and healthy scanner status were verified after 35.5 seconds.
- Bridge service restart: PID changed and actual collector totals increased from 400 to 430 within the verification window. The unit is enabled for G9 startup; a full G9 reboot was not performed.
- mmWave, PIR, Occupancy, Temperature, Humidity and Illuminance remained readable after conversion and restart tests.

These are bounded tests, not a claim of days-long stability or complete packet capture.

## Motion and presence (same bridge, second stream)

These units are Everything Presence Ones: besides the Bluetooth proxy they expose
`mmWave` (24 GHz presence radar), `PIR` (fast motion) and `Occupancy` (the
firmware's latched combination), plus illuminance/temp/humidity and the tuning
numbers (`mmWave on/off latency`, `occupancy off latency`, `mmWave sensitivity`,
`mmWave distance`).

The bridge discovers those three binary entities **by `object_id`**, not by the
numeric key — keys are assigned per firmware build and differ between units — and
subscribes to their states on the same connection it uses for BLE. Each real
transition is POSTed to `/motion` (own queue, own backoff) so a motion outage can
never block BLE capture, and vice versa.

Practical consequences:

- **mmWave ≠ motion.** The radar holds a person sitting still; PIR only fires on
  movement. Room occupancy is the radar's answer.
- **`occupancy` is latched by firmware**: 596 s off-latency on most units, 361 s
  on the garage unit. A room reads "occupied" minutes after you leave, and a room
  that is re-triggered continuously never clears at all. Observed over ~3.5 h:
  laundry cleared 9 times (occasional visits), garage/shed/office/living-room
  never cleared (their radar keeps re-arming the timer). Do not read a constant
  `occupancy=1` as a stuck sensor without first checking whether mmWave is
  re-triggering — that is the common explanation.
- **PIR does fire, but far less than mmWave** (garage 9 raises vs 475 radar edges
  over the same window). It is a fast-motion trigger on top of a radar that
  already holds still people, so it adds little for room occupancy and is not
  worth relying on for anything finer.
- **Latency floor** is `mmWave off latency` (15 s), so this is room-occupancy
  grade, not a lighting trigger.
- 24 GHz radar trips on fans, curtains, pets and can penetrate some partitions.
  Different units are set at sensitivity 7 vs 9, so per-room validation still
  matters before anything acts on these values.

Adding a new unit needs no code change: the entity names are identical across
these firmware builds, so the bridge picks them up on first connect.

## One BLE consumer per EP1

Operate this tested firmware with the installed G9 bridge as its **sole BLE advertisement consumer**. In the lab, starting a second raw-BLE client for an isolated receiver test interrupted the main bridge's feed while the native API stayed connected and scanner status still said RUNNING. The exact firmware/API cause is not established. Restarting only the EP1 bridge restored continuous capture; a subsequent window added 77 observations and all 35 recent EP1 addresses appeared in the radar API.

Do not run parallel raw-advertisement diagnostics or a second Bluetooth-proxy consumer against this same unit while the service is active. For diagnostics, stop the EP1 bridge first and restart it when done. Ordinary sensor-state readback was also tested, but do not assume multiple BLE consumers are safe. Watch `last_sighting_at` and its age, not just TCP connection or RUNNING status. This bridge reports a stale capture after 600 seconds without actual advertisements; it does not automatically take a BLE subscription back from another client.

## Operations

```bash
systemctl status ble-esphome-ep1.service
journalctl -u ble-esphome-ep1.service --since '10 minutes ago'
curl -s http://127.0.0.1:8093/sensors
```

Check both collector freshness and embedded device health. A fresh bridge heartbeat is not proof that the radio is capturing; `connected`, `discovering`, `stale` and `last_sighting_at` describe the EP1 itself.

The vendor firmware deliberately delays BLE initialization on boot while it checks firmware metadata over HTTPS. The observed sequence was `IDLE -> STARTING -> RUNNING`. Do not call the node dead immediately after power-up. Periodic vendor update checks can also pause BLE temporarily.

The collector receives empty heartbeats at 60-second intervals even while the EP1 is disconnected. HTTP failures retain unacknowledged observations and use capped retry backoff. Buffering is **in RAM**, bounded to 2,000 selected observations; oldest observations are dropped on overflow and counted. Buffered data can be lost on a bridge process crash or restart. This is not a durable message queue. An ambiguous HTTP outcome can replay observations; collector ingest is append-only and does not enforce idempotency.

A hardware dry-run still subscribes to the EP1's BLE feed. **Do not run it while
this physical device is already used by the installed bridge or another BLE
consumer.** Arrange that consumer's stop/start separately; omitting `--live`
prevents collector writes, not subscription side effects. Publishing or running
the offline tests does not require a hardware dry-run.

```bash
# Bounded hardware smoke test, only with exclusive access to this EP1.
/opt/ble-presence/esphome_bridge/.venv/bin/python \
  /opt/ble-presence/esphome_bridge/bridge.py \
  --host everything-presence-one-20f218.local --duration 20

# Tests use synthetic fixtures/mocks only, never the production collector.
cd /root/ble-presence/esphome_bridge
/opt/ble-presence/esphome_bridge/.venv/bin/python -m unittest -v test_bridge
```

Dependencies are pinned in `requirements.txt`; the complete tested deployment environment is recorded in `requirements.lock`. The installed runtime uses system Python 3.14 in an isolated `/opt` virtualenv. Source implementation and service configuration were generated with Claude Sonnet 4.6; hardware work, deployment and execution were independently performed by the parent agent.

## Reproduce on another EP1

**Provision Wi-Fi before switching away from the original captive-portal
firmware.** The tested BLE image contains Improv serial/Bluetooth provisioning but
no legacy captive portal/fallback AP; a second-unit trial confirmed that its old
setup hotspot did not appear on that image. If already converted without a usable
secure Improv path, restore only that same unit's verified original app partition,
verify the restore, provision through its original portal, and reapply the BLE
application while preserving its newly saved NVS. Never clone another unit's NVS
or request the Wi-Fi password in chat.

**Two CH340 adapters can share the same `/dev/serial/by-id/` alias.** Identify the
new device using its kernel USB attachment event and `/dev/serial/by-path/`
topology, then confirm its actual chip MAC before a write. Do not assume that a
shared by-id link still refers to the first sensor.

1. Attach **one unit at a time** and identify its chip/MAC, flash geometry, PCB/module variant and existing sensor wiring. CH340 bridges may lack unique USB serial numbers, so do not trust a shared by-id name when several units are attached.
2. Back up that unit's full flash into a private directory and verify it before any erase/write. Its flash contains Wi-Fi credentials; never publish it or clone it onto other units.
3. Provision its intended Wi-Fi while its existing captive portal is available, then verify native API access and presence sensors.
4. Check candidate firmware against that unit's sensor connections. The tested original EP1 project 1.1.7 used I2C SDA26/SCL25, PIR33, mmWave15, and SEN0395 UART TX13/RX14. The physical PCB revision of the test unit was not established, and a firmware metadata tag is not hardware identification. SEN0609/other revisions may require a different image.
5. Validate the actual vendor OTA image and its adjacent manifest, checksum, ESP image integrity and partition fit. The legacy top-level BLE manifest was stale; do not rely only on its version label.
6. Prefer an application-only update that preserves the unit's working provisioning. Inspect its actual partition table and OTA selection: the test unit selected app0 at `0x10000`, size `0x1c0000`, but that is not a universal flashing instruction.
7. Verify that unit's BLE capability, scanner state and **actual raw advertisements**, then separately recheck mmWave/PIR/environmental entities and one restart.
8. Give it a unique `--sensor-id` (e.g. a room label plus MAC suffix), its own host, and its own service instance. The collector auto-registers it. Do not reuse `ep1-20f218` for another physical unit.
9. Place additional units in different rooms or zones rather than beside the existing office scanners. USB supplies power; the BLE data path is over Wi-Fi, so no Linux computer is required at the sensor location.

Do not expose either the ESPHome API or unauthenticated collector to the internet. No Wi-Fi password belongs in this repository.

## Test-unit firmware provenance and rollback

Private working notes, hardware/collector proofs and per-unit backups are under `/root/ep1-lab/`; raw observations and backups are intentionally outside this repo.

The verified pre-change backup is `/root/ep1-lab/20f218/prechange-verified-full.bin`, SHA256:

`45b7a2ee199aa321557dc6b9823060abe321af518abc6e3258c4d6b735650814`

The tested OTA application is 1,377,744 bytes, SHA256:

`7803e91174905a82f8e209a73c4edd0e4b0f69df28a26c6b14f68e9b11033fbf`

Vendor source: `EverythingSmartHome/everything-presence-one`, gh-pages tree `965d9ced0d8b61498124d446e8b21d0fc5081d10`, file `everything-presence-one-ble-esp32/everything-presence-one-esp32.ota.bin`, Git blob `0699dd575bee6ed842e57269953262f2d8f81b4d`.

To disable only this integration, stop/disable `ble-esphome-ep1.service`; the Linux scanners, collector and dashboard are unaffected. For firmware rollback, restore the verified full image through esptool **only to this same physical MAC/unit**, then verify native API and sensors again. Do not use raw-block-device `dd`.
