#!/bin/bash
# Single-host Bluetooth probe. Safe to pipe over ssh.
echo "  hostname: $(hostname)"
echo "  arch: $(uname -m)"

if [ ! -d /sys/class/bluetooth ] || [ -z "$(ls -A /sys/class/bluetooth 2>/dev/null)" ]; then
  echo "  BT: NONE (no /sys/class/bluetooth entries)"
  exit 0
fi

for d in /sys/class/bluetooth/*; do
  [ -e "$d" ] || continue
  echo "  adapter: $(basename "$d")"
done

# Identity via hciconfig if present, else dbus/get from sysfs.
if command -v hciconfig >/dev/null 2>&1; then
  hciconfig -a 2>/dev/null | grep -E 'Bus:|HCI Version|Manufacturer:|Name:' | sed 's/^/    /'
else
  echo "    (hciconfig not installed)"
fi

# USB-level identity: which physical device is the adapter?
if command -v lsusb >/dev/null 2>&1; then
  lsusb 2>/dev/null | grep -iE 'bluetooth|wireless|802\.11' | sed 's/^/    usb: /'
fi

echo "  bluetoothd: $(systemctl is-active bluetooth 2>/dev/null)"
echo "  bluez pkg: $(dpkg-query -W -f='${Version}' bluez 2>/dev/null || rpm -q --qf '%{VERSION}' bluez 2>/dev/null || echo unknown)"

# Python deps the sensor needs.
python3 -c 'import dbus, gi; print("  deps: dbus+gi OK")' 2>/dev/null || echo "  deps: MISSING (need python3-dbus + python3-gi)"

# Soft block
if command -v rfkill >/dev/null 2>&1; then
  echo "  rfkill soft-blocked: $(rfkill list bluetooth 2>/dev/null | grep -c 'Soft blocked: yes')"
fi
