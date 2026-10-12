#!/bin/bash
# Deploy the sensor to every configured host and VERIFY IDENTICAL BYTES.
#
# The checksum check is the whole point. An earlier deploy appeared to succeed
# while the hosts kept running old code, because verification read the repo copy
# instead of the deployed file. Never trust "the scp worked".
set -euo pipefail

SRC=/opt/ble-presence/sensor/ble-presence-sensor.py
HOSTS=(framework orin1)   # g9 is this machine, handled locally

if [ ! -f "$SRC" ]; then echo "missing $SRC"; exit 1; fi
# Refuse to ship a file that does not import-check.
/usr/bin/python3 -m py_compile "$SRC" || { echo "SYNTAX ERROR - not deploying"; exit 1; }

# The fixes that must be present, or we are shipping the buggy build again.
for pat in _addr_from_path device_cache DEVICE_CACHE_MAX; do
  if ! grep -q "$pat" "$SRC"; then
    echo "REFUSING TO DEPLOY: $SRC lacks '$pat'"; exit 1
  fi
done

EXPECT=$(sha256sum "$SRC" | cut -c1-16)
echo "source sha256:$EXPECT"

# --- all hosts copy to their own /opt ---
TARGETS=("local:g9")
for h in "${HOSTS[@]}"; do TARGETS+=("$h:$h"); done

for entry in "${TARGETS[@]}"; do
  remote="${entry%%:*}"
  name="${entry##*:}"
  if [ "$remote" = "local" ]; then
    # Source IS the deployed path on this host, so install would refuse
    # ("same file"). Just restart the service to pick up the current build.
    systemctl restart ble-sensor.service
  else
    scp -q "$SRC" "$remote:/tmp/ble-presence-sensor.py"
    ssh "$remote" 'sudo install -m 755 /tmp/ble-presence-sensor.py /opt/ble-presence/sensor/ble-presence-sensor.py && sudo systemctl restart ble-sensor.service'
  fi
  echo "  deployed -> $name"
done

sleep 8

# --- verify every host runs the SAME bytes ---
echo
echo "verifying deployed checksums:"
fail=0
for entry in "${TARGETS[@]}"; do
  remote="${entry%%:*}"; name="${entry##*:}"
  if [ "$remote" = "local" ]; then
    got=$(sha256sum /opt/ble-presence/sensor/ble-presence-sensor.py | cut -c1-16)
  else
    got=$(ssh "$remote" 'sha256sum /opt/ble-presence/sensor/ble-presence-sensor.py' | cut -c1-16)
  fi
  if [ "$got" = "$EXPECT" ]; then
    printf "  OK      %-10s %s\n" "$name" "$got"
  else
    printf "  MISMATCH %-10s %s (expected %s)\n" "$name" "$got" "$EXPECT"; fail=1
  fi
done

if [ "$fail" -ne 0 ]; then
  echo; echo "DEPLOY FAILED - hosts are running different code"; exit 1
fi

echo
echo "all hosts running identical bytes. service state:"
for entry in "${TARGETS[@]}"; do
  remote="${entry%%:*}"; name="${entry##*:}"
  if [ "$remote" = "local" ]; then
    printf "  %-10s %s\n" "$name" "$(systemctl is-active ble-sensor.service)"
  else
    printf "  %-10s %s\n" "$name" "$(ssh "$remote" 'systemctl is-active ble-sensor.service')"
  fi
done
