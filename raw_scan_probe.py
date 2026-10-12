#!/usr/bin/env python3
"""Raw BlueZ scan probe — bypasses the sensor entirely.

Answers one question: can this host's adapter hear ANY BLE advertisements
right now? If this finds devices but the sensor does not, the bug is in the
sensor. If this finds nothing, the adapter/stack is the problem.
"""
import time

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
bus = dbus.SystemBus()

INTERFACE_DEVICE = "org.bluez.Device1"
INTERFACE_PROPS = "org.freedesktop.DBus.Properties"
INTERFACE_ADAPTER = "org.bluez.Adapter1"

count = {"added": 0, "changed": 0}
seen = []


def on_added(path, interfaces):
    if INTERFACE_DEVICE in interfaces:
        d = interfaces[INTERFACE_DEVICE]
        count["added"] += 1
        seen.append((str(d.get("Address", "?")), int(d.get("RSSI", -127)),
                     str(d.get("Name", ""))))


def on_changed(interface, changed, invalidated, path):
    if interface == INTERFACE_DEVICE:
        count["changed"] += 1


bus.add_signal_receiver(on_added, signal_name="InterfacesAdded",
                        dbus_interface="org.freedesktop.DBus.ObjectManager")
bus.add_signal_receiver(on_changed, signal_name="PropertiesChanged",
                        dbus_interface=INTERFACE_PROPS, arg0=INTERFACE_DEVICE,
                        path_keyword="path")

adapter = None
om = dbus.Interface(bus.get_object("org.bluez", "/"),
                    "org.freedesktop.DBus.ObjectManager")
for p, i in om.GetManagedObjects().items():
    if INTERFACE_ADAPTER in i:
        adapter = dbus.Interface(bus.get_object("org.bluez", p), INTERFACE_ADAPTER)
        print(f"adapter: {p}  {i[INTERFACE_ADAPTER].get('Address')}")
        break

if adapter is None:
    print("no adapter"); raise SystemExit(1)

DURATION = 30
print(f"cycling discovery, listening {DURATION}s...")
try:
    adapter.StopDiscovery()
    time.sleep(1)
except Exception as e:
    print(f"  (stop: {e})")
try:
    adapter.StartDiscovery()
except Exception as e:
    print(f"  StartDiscovery failed: {e}")

loop = GLib.MainLoop()
GLib.timeout_add_seconds(DURATION, lambda: (loop.quit(), False)[1])
loop.run()

try:
    adapter.StopDiscovery()
except Exception:
    pass

print(f"\nresult: {count['added']} InterfacesAdded, {count['changed']} property changes")
for a, r, n in seen[:15]:
    print(f"  {a}  rssi={r}  {n[:30]}")
if count["added"] == 0 and count["changed"] == 0:
    print("\n  NOTHING HEARD — the adapter/stack is the problem, not the sensor.")
else:
    print("\n  Adapter works — the sensor's handling is the problem.")
