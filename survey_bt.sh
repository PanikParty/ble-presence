#!/bin/bash
# Enumerate Bluetooth capability across the homelab.
# Run from g9. Prints one block per host.
for h in g9 framework orin1 proxmox1; do
  echo "===== $h ====="
  if [ "$h" = "g9" ]; then
    bash /root/ble-presence/host_bt_probe.sh
  else
    timeout 15 ssh -o ConnectTimeout=8 -o BatchMode=yes "$h" \
      'bash -s' < /root/ble-presence/host_bt_probe.sh 2>&1
  fi
  echo
done
