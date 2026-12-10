#!/usr/bin/env bash
# One-shot first-boot setup of the flashable image: wait for a network, then
# run the same installer a manual install uses. Retried on every boot until it
# succeeds (piellybox-firstboot.service).
set -euo pipefail
[ -f /opt/piellybox/.installed ] && exit 0

BOOTCFG=/boot/firmware/piellybox.yaml
[ -f "$BOOTCFG" ] || BOOTCFG=/boot/piellybox.yaml

echo "piellybox-firstboot: waiting for network (Ethernet, or the preseeded WiFi)…"
online(){ getent hosts deb.debian.org >/dev/null 2>&1; }
for _ in $(seq 1 120); do
  if online; then break; fi
  sleep 5
done
online || { echo "piellybox-firstboot: no network; will retry on next boot"; exit 1; }

if [ -f "$BOOTCFG" ]; then export PIELLYBOX_CONFIG="$BOOTCFG"; fi
/opt/piellybox-src/scripts/install.sh

# the app owns the WiFi profile from here on (the network is in known_networks)
rm -f /etc/NetworkManager/system-connections/piellybox-preseed.nmconnection
# the config now lives in /etc/piellybox; don't leave secrets on the FAT partition
rm -f "$BOOTCFG"
touch /opt/piellybox/.installed
