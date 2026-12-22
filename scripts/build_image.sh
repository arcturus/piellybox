#!/usr/bin/env bash
# Build a flashable Raspberry Pi SD image with PiellyBox preinstalled.
#
# Strategy: take the official Raspberry Pi OS *Lite* 64-bit image (no desktop:
# the kiosk brings its own bare X session), mount its partitions on this Linux
# build box, drop in the PiellyBox source + a first-boot unit, done. On the
# Pi's first boot that unit runs scripts/install.sh — the same installer used
# for a manual install — so there is exactly one install procedure.
#
# Requires: Linux build box with root (losetup/mount), ~8GB free, network.
# Usage:    sudo [VAR=value …] scripts/build_image.sh [output.img]
# Output:   dist/piellybox-rpi-<date>.img  →  dd if=… of=/dev/sdX bs=4M
#
# Optional settings baked into the image's config (all of them can also be
# edited after flashing: the file is piellybox.yaml on the SD card's boot
# partition, readable from any PC):
#   JELLYFIN_URL   HOME_NODE   TS_AUTHKEY   WIFI_COUNTRY (2 letters)
#   JELLYFIN_ADDRESS            IP for JELLYFIN_URL's host instead of DNS
#   WIFI_SSID / WIFI_PASSWORD   a network to join on first boot (otherwise the
#                               first boot needs Ethernet: it runs apt/pip)
#   PI_USER / PI_PASSWORD       create a login user and enable SSH
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d /tmp/piellybox-build.XXXX)"
OUT="${1:-$SRC/dist/piellybox-rpi-$(date +%Y%m%d).img}"
IMAGE_NAME="Raspberry Pi OS Lite (64-bit)"
L1=""
L2=""
cleanup(){ umount "$WORK"/p2 "$WORK"/p1 2>/dev/null || true; \
           [ -n "$L1" ] && losetup -d "$L1" 2>/dev/null || true; \
           [ -n "$L2" ] && losetup -d "$L2" 2>/dev/null || true; rm -rf "$WORK"; }
trap cleanup EXIT

log(){ printf '\033[1;33m[build]\033[0m %s\n' "$*"; }
need(){ command -v "$1" >/dev/null || { echo "missing: $1"; exit 1; }; }
for c in curl xz losetup python3 openssl sha256sum; do need "$c"; done
[ "$(id -u)" = 0 ] || { echo "run as root (losetup)"; exit 1; }
if [ -n "${PI_USER:-}" ] && [ -z "${PI_PASSWORD:-}" ]; then echo "PI_USER needs PI_PASSWORD"; exit 1; fi
mkdir -p "$(dirname "$OUT")"

cd "$WORK"
log "Resolving latest official $IMAGE_NAME image…"
# The imager's v4 JSON lists the current release with URL + extracted-image
# sha256. Prints "<url> <sha256>".
curl -fsSL https://downloads.raspberrypi.com/os_list_imagingutility_v4.json -o os_list.json
read -r LATEST_URL SHA256_EXPECT < <(python3 "$SRC/scripts/lib/pick_os_image.py" os_list.json "$IMAGE_NAME") || true
[ -n "${LATEST_URL:-}" ] || { echo "could not resolve latest image"; exit 1; }
log "  $LATEST_URL"
curl -fL --progress-bar -o base.img.xz "$LATEST_URL"
xz -d -f base.img.xz && mv base.img piellybox-base.img
if [ -n "${SHA256_EXPECT:-}" ]; then
  log "Verifying sha256…"
  echo "$SHA256_EXPECT  piellybox-base.img" | sha256sum -c - || { echo "sha256 MISMATCH"; exit 1; }
fi

log "Attaching partitions (MBR offsets — new trixie images have no GPT at LBA1)…"
read -r P1OFF P1SZ P2OFF P2SZ < <(python3 "$SRC/scripts/lib/mbr_parts.py" "$WORK/piellybox-base.img")
L1=$(losetup --find --show --offset "$P1OFF" --sizelimit "$P1SZ" "$WORK/piellybox-base.img")
L2=$(losetup --find --show --offset "$P2OFF" --sizelimit "$P2SZ" "$WORK/piellybox-base.img")

mkdir -p "$WORK/p1" "$WORK/p2"
mount "$L1" "$WORK/p1"
mount "$L2" "$WORK/p2"
log "  boot=$L1 root=$L2 mounted"

BOOT="$WORK/p1"
ROOT="$WORK/p2"

log "Injecting PiellyBox source + first-boot installer…"
PAYLOAD="$ROOT/opt/piellybox-src"
mkdir -p "$PAYLOAD" "$ROOT/etc/systemd/system/multi-user.target.wants"
for d in src scripts services config; do cp -R "$SRC/$d" "$PAYLOAD/"; done
find "$PAYLOAD" -name __pycache__ -prune -exec rm -rf {} +
chmod +x "$PAYLOAD/scripts/"*.sh "$PAYLOAD/scripts/piellybox-config"

# config: the example + the settings given in the environment. It lives on the
# FAT boot partition so it can be edited on any PC after flashing; the first
# boot installs it as /etc/piellybox/config.yaml.
python3 "$SRC/scripts/lib/preseed.py" config "$SRC/config/config.example.yaml" "$BOOT/piellybox.yaml"

# optional: WiFi for the first boot (apt/pip need a network)
if [ -n "${WIFI_SSID:-}" ]; then
  log "Preseeding WiFi network '$WIFI_SSID' for first boot…"
  NMDIR="$ROOT/etc/NetworkManager/system-connections"
  mkdir -p "$NMDIR"
  python3 "$SRC/scripts/lib/preseed.py" wifi "$NMDIR/piellybox-preseed.nmconnection"
  chmod 600 "$NMDIR/piellybox-preseed.nmconnection"
  # Raspberry Pi OS keeps WiFi rfkill-blocked until a country is set: with
  # WIFI_COUNTRY, set the kernel's regulatory domain too. Without it no
  # country is guessed (install.sh keeps whatever the system has).
  CC="$(printf '%s' "${WIFI_COUNTRY:-}" | tr '[:lower:]' '[:upper:]')"
  if [ -n "$CC" ] && [ -f "$BOOT/cmdline.txt" ] \
     && ! grep -q 'cfg80211.ieee80211_regdom' "$BOOT/cmdline.txt"; then
    sed -i "1 s/\$/ cfg80211.ieee80211_regdom=$CC/" "$BOOT/cmdline.txt"
  fi
  for f in "$ROOT"/var/lib/systemd/rfkill/*:wlan; do
    if [ -e "$f" ]; then echo 0 > "$f"; fi
  done
fi

# optional: login user + SSH
if [ -n "${PI_USER:-}" ]; then
  log "Preseeding login user '$PI_USER' + SSH…"
  printf '%s:%s\n' "$PI_USER" "$(printf '%s' "$PI_PASSWORD" | openssl passwd -6 -stdin)" > "$BOOT/userconf.txt"
  : > "$BOOT/ssh"
fi

# first boot: run the normal installer
install -m 755 "$SRC/scripts/lib/firstboot.sh" "$PAYLOAD/firstboot.sh"
install -m 644 "$SRC/scripts/lib/piellybox-firstboot.service" \
        "$ROOT/etc/systemd/system/piellybox-firstboot.service"
ln -sf /etc/systemd/system/piellybox-firstboot.service \
       "$ROOT/etc/systemd/system/multi-user.target.wants/piellybox-firstboot.service"

log "Syncing + unmounting…"
sync
umount "$WORK/p2" "$WORK/p1"

log "Final image → $OUT"
mv "$WORK/piellybox-base.img" "$OUT"
( cd "$(dirname "$OUT")" && sha256sum "$(basename "$OUT")" > SHA256SUMS )

echo
log "Flash it:"
echo "  sudo dd if=$OUT of=/dev/sdX bs=4M status=progress && sync"
echo "Before first boot you can still edit piellybox.yaml on the SD card's boot"
echo "partition (jellyfin_url, tailscale auth_key, wifi_country)."
echo "First boot needs internet (Ethernet, or the WiFi given as WIFI_SSID): it"
echo "installs packages (~5-10 min), then the PiellyBox UI appears on the TV."
