#!/usr/bin/env python3
"""Diagnose why the sensor stops capturing after the initial burst.

Hypothesis: _on_props_changed receives only CHANGED properties. BlueZ sends
RSSI updates without Address, so _capture() bails at its
`if not addr: return` guard. Result: the sensor records each device once on
InterfacesAdded and never again — an initial burst then silence.

This probe logs the actual contents of every PropertiesChanged signal so the
claim is verified against what BlueZ really sends, not assumed.
"""
import time

import dbus
import dbus.mainloop.glib
from gi.repository import GLib

dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
bus = dbus.SystemBus()

added_with_addr = 0
added_without_addr = 0
changed_with_addr = 0
changed_without_addr = 0
samples = []


def on_added(path, interfaces):
    global added_with_addr, added_without_addr
    if "org.bluez.Device1" not in interfaces:
        return
    d = interfaces["org.bluez.Device1"]
    if "Address" in d:
        added_with_addr += 1
    else:
        added_without_addr += 1
        if len(samples) < 5:
            samples.append(("InterfacesAdded (no Address)", sorted(d.keys())))


def on_changed(interface, changed, invalidated, path):
    global changed_with_addr, changed_without_addr
    if interface != "org.bluez.Device1":
        return
    if "Address" in changed:
        changed_with_addr += 1
    else:
        changed_without_addr += 1
        if len(samples) < 5:
            samples.append(("PropertiesChanged", sorted(changed.keys()),
                            path.split("/")[-1][:20]))


bus.add_signal_receiver(on_added, signal_name="InterfacesAdded",
                        dbus_interface="org.freedesktop.DBus.ObjectManager")
bus.add_signal_receiver(on_changed, signal_name="PropertiesChanged",
                        dbus_interface="org.freedesktop.DBus.Properties",
                        arg0="org.bluez.Device1", path_keyword="path")

om = dbus.Interface(bus.get_object("org.bluez", "/"),
                    "org.freedesktop.DBus.ObjectManager")
adapter = None
for p, i in om.GetManagedObjects().items():
    if "org.bluez.Adapter1" in i:
        adapter = dbus.Interface(bus.get_object("org.bluez", p), "org.bluez.Adapter1")
        break

DURATION = 30
print(f"listening {DURATION}s for raw signal contents...\n")
try:
    adapter.StopDiscovery()
except Exception:
    pass
time.sleep(1)
try:
    adapter.StartDiscovery()
except Exception as e:
    print("start:", e)

loop = GLib.MainLoop()
GLib.timeout_add_seconds(DURATION, lambda: (loop.quit(), False)[1])
loop.run()

print("InterfacesAdded    with Address: %3d   WITHOUT Address: %3d"
      % (added_with_addr, added_without_addr))
print("PropertiesChanged  with Address: %3d   WITHOUT Address: %3d"
      % (changed_with_addr, changed_without_addr))
print()
if samples:
    print("sample payload keys:")
    for s in samples:
        print("  ", s)
print()
if changed_without_addr > 0 and changed_with_addr == 0:
    print("CONFIRMED: PropertiesChanged never carries Address.")
    print("A _capture() that requires Address silently drops every update,")
    print("so the sensor records each device once and then goes silent.")
elif changed_with_addr > 0:
    print("Address IS present in some changes — the guard is not the sole cause.")
