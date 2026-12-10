#!/usr/bin/env bash
# PiellyBox installer — run ONCE on a Raspberry Pi OS (bookworm, desktop) box.
# Idempotent-ish; safe to re-run. Installs deps, drops files, wires systemd +
# sudoers so the unprivileged `piellybox` user can do the privileged bits.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST=/opt/piellybox
CONF=/etc/piellybox
SVC_DIR="$DEST/services"

log(){ printf '\033[1;33m[piellybox]\033[0m %s\n' "$*"; }
die(){ printf '\033[1;31m[piellybox] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root (sudo $0)"

log "Installing packages…"
export DEBIAN_FRONTEND=noninteractive
# Tailscale is not in Debian/RPi OS repos — add the official one (trixie).
if ! grep -q 'pkgs.tailscale.com' /etc/apt/sources.list.d/tailscale.list 2>/dev/null; then
  curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.gpg \
    | gpg --dearmor -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] \
https://pkgs.tailscale.com/stable/debian trixie main" \
    > /etc/apt/sources.list.d/tailscale.list
fi
apt-get update -qq
# NOTE: the package is `chromium` (binary /usr/bin/chromium) on RPi OS —
# there is no `chromium-browser` package.
apt-get install -y -qq \
  python3 python3-venv python3-pip \
  chromium \
  network-manager nmcli \
  hostapd dnsmasq \
  tailscale \
  libcec6 cec-utils xdotool \
  curl

log "Creating service user…"
id -u piellybox &>/dev/null || useradd --system --home "$DEST" --shell /usr/sbin/nologin piellybox

log "Copying files to $DEST…"
mkdir -p "$DEST" "$CONF"
cp -r "$SRC/src/control_app" "$DEST/src/"
cp -r "$SRC/scripts" "$DEST/scripts"
cp -r "$SVC_DIR/." "$DEST/services/" 2>/dev/null || true
chmod +x "$DEST/scripts/piellybox-config"

log "Deploying config (kept if it already exists)…"
if [ ! -f "$CONF/config.yaml" ]; then
  cp "$SRC/config/config.example.yaml" "$CONF/config.yaml"
  log "  created $CONF/config.yaml — EDIT IT: jellyfin_url + tailscale auth_key"
else
  log "  $CONF/config.yaml already present, left untouched"
fi
cp "$SRC/config/hostapd.conf" "$CONF/hostapd.conf"
cp "$SRC/config/dnsmasq.conf" "$CONF/dnsmasq.conf"
chmod 600 "$CONF/config.yaml"

log "Python venv + deps…"
python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install --quiet --upgrade pip
"$DEST/venv/bin/pip" install --quiet fastapi "uvicorn[standard]" websockets pyyaml

log "AP address for pairing hotspot is baked into piellybox-hostapd.service."

log "Sudoers for piellybox (privileged ops without full root)…"
cat > /etc/sudoers.d/piellybox <<'EOF'
piellybox ALL=(root) NOPASSWD: \
  /usr/bin/nmcli, \
  /usr/sbin/hostapd /etc/piellybox/hostapd.conf, \
  /usr/sbin/dnsmasq -C /etc/piellybox/dnsmasq.conf, \
  /usr/bin/systemctl start piellybox-hostapd.service, \
  /usr/bin/systemctl stop piellybox-hostapd.service, \
  /usr/bin/systemctl start piellybox-dnsmasq.service, \
  /usr/bin/systemctl stop piellybox-dnsmasq.service, \
  /usr/bin/tailscale, \
  /usr/bin/xdotool
EOF
chmod 440 /etc/sudoers.d/piellybox

log "Enabling HDMI-CEC…"
CFG_BOOT="/boot/firmware/config.txt"
[ -f "$CFG_BOOT" ] || CFG_BOOT="/boot/config.txt"
if [ -f "$CFG_BOOT" ]; then
  grep -q '^cec_enable=1' "$CFG_BOOT" || printf '\n# PiellyBox: HDMI-CEC\ncec_enable=1\nhdmi_hotplug_bounce=200\n' >> "$CFG_BOOT"
else
  log "  (no config.txt found; enable CEC per hw/cec.md)"
fi

log "Installing systemd units…"
for u in piellybox-control piellybox-kiosk piellybox-watchdog; do
  cp "$DEST/services/$u.service" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now "$u".service
done
# AP units: installed but NOT enabled (on-demand)
cp "$DEST/services/piellybox-hostapd.service" /etc/systemd/system/
cp "$DEST/services/piellybox-dnsmasq.service" /etc/systemd/system/
systemctl daemon-reload

log "Done. Next steps:"
echo "  1) Set hosts (rarely change):"
echo "       sudo $DEST/scripts/piellybox-config set jellyfin_url http://<jellyfin-node>:8096"
echo "       sudo $DEST/scripts/piellybox-config set home_node <tailscale-hostname>"
echo "     (or edit $CONF/config.yaml directly)"
echo "  2) Also in config: tailscale auth_key"
echo "  3) Reboot:  sudo reboot"
echo "  4) On the TV: pick a network, pair your phone if it needs a password."
log "Verify later:  systemctl status piellybox-control piellybox-kiosk tailscaled"
