#!/usr/bin/env bash
# Build a flashable Raspberry Pi SD image with PiellyBox preinstalled.
#
# Strategy: take the official Raspberry Pi OS *desktop* 64-bit image (we need
# X11 for xdotool input injection + Chromium), mount its partitions on this
# Linux build box, inject our files/units/config, then dd the result to SD.
# The Python venv is built at first boot by a one-shot unit (arch-correct).
#
# Requires: Linux build box with root, ~12GB free, network access.
# Output:   piellybox-rpi4-<date>.img  →  dd if=piellybox-*.img of=/dev/sdX bs=4M
#
# NOTE: this is the "nice" path. If it fights you (image layout changes), fall
# back to scripts/install.sh on a freshly flashed base image — same end state,
# one extra boot.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d /tmp/piellybox-build.XXXX)"
OUT="${1:-$PWD/piellybox-rpi4-$(date +%Y%m%d).img}"
L1=""
L2=""
cleanup(){ umount "$WORK"/p2 "$WORK"/p1 2>/dev/null || true; \
           [ -n "$L1" ] && losetup -d "$L1" 2>/dev/null || true; \
           [ -n "$L2" ] && losetup -d "$L2" 2>/dev/null || true; rm -rf "$WORK"; }
trap cleanup EXIT

log(){ printf '\033[1;33m[build]\033[0m %s\n' "$*"; }
need(){ command -v "$1" >/dev/null || { echo "missing: $1"; exit 1; }; }
for c in curl xz losetup mkfs.vfat python3; do need "$c"; done
[ "$(id -u)" = 0 ] || { echo "run as root (losetup)"; exit 1; }

cd "$WORK"
log "Resolving latest official Raspberry Pi OS (64-bit) image…"
# The old raspios_image_index.txt is gone; the imager's v4 JSON lists the
# current release with URL + extracted-image sha256.
OSJSON=$(curl -fsSL https://downloads.raspberrypi.com/os_list_imagingutility_v4.json)
LATEST_URL=$(printf '%s' "$OSJSON" | python3 -c '
import json,sys
d=json.load(sys.stdin)
items=d if isinstance(d,list) else d.get("os_list",[])
for o in items:
    if o.get("name")=="Raspberry Pi OS (64-bit)":
        print(o["url"]); break')
[ -n "$LATEST_URL" ] || { echo "could not resolve latest image"; exit 1; }
SHA256_EXPECT=$(printf '%s' "$OSJSON" | python3 -c '
import json,sys
d=json.load(sys.stdin)
items=d if isinstance(d,list) else d.get("os_list",[])
for o in items:
    if o.get("name")=="Raspberry Pi OS (64-bit)":
        print(o.get("extract_sha256","")); break')
log "  $LATEST_URL"
curl -fL --progress-bar -o base.img.xz "$LATEST_URL"
xz -d -f base.img.xz && mv base.img piellybox-base.img
if [ -n "$SHA256_EXPECT" ]; then
  log "Verifying sha256…"
  echo "$SHA256_EXPECT  piellybox-base.img" | sha256sum -c - || { echo "sha256 MISMATCH"; exit 1; }
fi

log "Attaching partitions (MBR offsets — new trixie images have no GPT at LBA1)…"
read P1OFF P1SZ P2OFF P2SZ < <(python3 - "$WORK/piellybox-base.img" <<'PY'
import struct, sys
d = open(sys.argv[1], "rb").read(512)
assert d[510:512] == b"\x55\xaa", "no MBR signature"
parts = []
for i in range(4):
    e = d[446 + i*16 : 446 + (i+1)*16]
    ptype, first, nsect = e[4], struct.unpack("<I", e[8:12])[0], struct.unpack("<I", e[12:16])[0]
    if ptype == 0 and nsect == 0:
        continue
    parts.append((ptype, first * 512, nsect * 512))
boot = [p for p in parts if p[0] in (0x0C, 0x0E, 0x14, 0xEF)]   # FAT
root = [p for p in parts if p[0] in (0x83, 0x82, 0x81)]          # Linux
if not boot or not root:
    sys.exit("could not identify boot/root partitions: %r" % parts)
print(boot[0][1], boot[0][2], root[0][1], root[0][2])
PY
)
L1=$(losetup --find --show --offset "$P1OFF" --sizelimit "$P1SZ" "$WORK/piellybox-base.img")
L2=$(losetup --find --show --offset "$P2OFF" --sizelimit "$P2SZ" "$WORK/piellybox-base.img")

mkdir -p "$WORK/p1" "$WORK/p2"
mount "$L1" "$WORK/p1"
mount "$L2" "$WORK/p2"
log "  boot=$L1 root=$L2 mounted"

ROOT="$WORK/p2"
log "Injecting PiellyBox…"
mkdir -p "$ROOT/opt/piellybox/src/control_app" "$ROOT/opt/piellybox/scripts" \
         "$ROOT/opt/piellybox/services" "$ROOT/etc/piellybox" \
         "$ROOT/etc/systemd/system/multi-user.target.wants" "$ROOT/etc/sudoers.d"
cp -r "$SRC/src/control_app/." "$ROOT/opt/piellybox/src/control_app/"
cp -r "$SRC/scripts/."        "$ROOT/opt/piellybox/scripts/"
chmod +x "$ROOT/opt/piellybox/scripts/piellybox-config" "$ROOT/opt/piellybox/scripts/watchdog.sh"
cp "$SRC/services/"*.service   "$ROOT/opt/piellybox/services/"
cp "$SRC/services/"*.service   "$ROOT/etc/systemd/system/"
cp "$SRC/config/config.example.yaml" "$ROOT/etc/piellybox/config.yaml"
cp "$SRC/config/hostapd.conf"   "$ROOT/etc/piellybox/hostapd.conf"
cp "$SRC/config/dnsmasq.conf"   "$ROOT/etc/piellybox/dnsmasq.conf"
chmod 600 "$ROOT/etc/piellybox/config.yaml"

cat > "$ROOT/opt/piellybox/firstboot.sh" <<'EOF'
#!/usr/bin/env bash
# one-shot first-boot setup: packages (incl. Tailscale repo), venv, CEC, units.
# Runs as root via piellybox-firstboot.service; idempotent via /opt/piellybox/.done
set -e
[ -f /opt/piellybox/.done ] && exit 0

export DEBIAN_FRONTEND=noninteractive

# Tailscale is not in Debian/RPi OS repos — add the official one.
if ! grep -q 'pkgs.tailscale.com' /etc/apt/sources.list.d/tailscale.list 2>/dev/null; then
  curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.gpg \
    | gpg --dearmor -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] \
https://pkgs.tailscale.com/stable/debian trixie main" \
    > /etc/apt/sources.list.d/tailscale.list
fi

apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  python3 python3-venv python3-pip ca-certificates curl gnupg \
  chromium \
  network-manager \
  hostapd dnsmasq \
  tailscale \
  cec-utils xdotool

useradd --system --home /opt/piellybox --shell /usr/sbin/nologin piellybox 2>/dev/null || true
for g in video render audio; do
  if getent group "$g" >/dev/null; then usermod -aG "$g" piellybox; fi
done

# --- Python venv (arch-correct) ---
python3 -m venv /opt/piellybox/venv
/opt/piellybox/venv/bin/pip install --quiet --upgrade pip
/opt/piellybox/venv/bin/pip install --quiet -r /opt/piellybox/src/control_app/requirements.txt

# the control app runs as `piellybox`: it owns its home and its config
chown -R piellybox:piellybox /opt/piellybox /etc/piellybox
chmod 700 /etc/piellybox
chmod 600 /etc/piellybox/config.yaml

CFG=/boot/firmware/config.txt
[ -f "$CFG" ] || CFG=/boot/config.txt
grep -q '^cec_enable=1' "$CFG" 2>/dev/null || \
  printf '\n# PiellyBox: HDMI-CEC\ncec_enable=1\nhdmi_hotplug_bounce=200\n' >> "$CFG"

systemctl daemon-reload
# distro hostapd/dnsmasq units must not grab wlan0 / :53 at boot; our AP units
# stay disabled and are started on demand by the app
systemctl disable --now hostapd.service dnsmasq.service 2>/dev/null || true
systemctl unmask hostapd.service 2>/dev/null || true
# --no-block: this script runs inside a oneshot unit; don't wait on the jobs
for u in tailscaled piellybox-control piellybox-kiosk piellybox-watchdog; do
  systemctl enable "$u".service
  systemctl --no-block start "$u".service
done

touch /opt/piellybox/.done
EOF
chmod +x "$ROOT/opt/piellybox/firstboot.sh"

cat > "$ROOT/etc/systemd/system/piellybox-firstboot.service" <<'EOF'
[Unit]
Description=PiellyBox first-boot setup (venv, CEC, user)
# needs apt + pip: plug in Ethernet for the first boot (no WiFi is known yet)
Wants=network-online.target
After=network-online.target
ConditionPathExists=!/opt/piellybox/.done
[Service]
Type=oneshot
TimeoutStartSec=0
ExecStart=/opt/piellybox/firstboot.sh
[Install]
WantedBy=multi-user.target
EOF

cat > "$ROOT/etc/sudoers.d/piellybox" <<'EOF'
piellybox ALL=(root) NOPASSWD: \
  /usr/bin/nmcli, \
  /usr/sbin/hostapd /etc/piellybox/hostapd.conf, \
  /usr/sbin/dnsmasq -C /etc/piellybox/dnsmasq.conf, \
  /usr/bin/systemctl start piellybox-hostapd.service, \
  /usr/bin/systemctl stop piellybox-hostapd.service, \
  /usr/bin/systemctl start piellybox-dnsmasq.service, \
  /usr/bin/systemctl stop piellybox-dnsmasq.service, \
  /usr/bin/tailscale, \
  /usr/bin/cec-client, \
  /usr/bin/xdotool
EOF
chmod 440 "$ROOT/etc/sudoers.d/piellybox"

# Only the firstboot unit is enabled at build time; it installs + enables the
# rest (control, kiosk, watchdog, tailscaled) on the Pi's first boot.
ln -sf /etc/systemd/system/piellybox-firstboot.service \
       "$ROOT/etc/systemd/system/multi-user.target.wants/piellybox-firstboot.service"

log "Syncing + unmounting…"
sync
umount "$WORK/p2" "$WORK/p1"

log "Final image → $OUT"
mv "$WORK/piellybox-base.img" "$OUT"

echo
log "Flash it:"
echo "  sudo dd if=$OUT of=/dev/sdX bs=4M status=progress && sync"
echo "First boot needs wired internet (Ethernet): it installs packages and builds"
echo "the venv (~5 min), then starts the PiellyBox services."
echo "Don't forget: edit /etc/piellybox/config.yaml (jellyfin_url + tailscale auth_key)."
