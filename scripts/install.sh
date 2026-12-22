#!/usr/bin/env bash
# PiellyBox installer — for Raspberry Pi OS Lite (64-bit, bookworm or trixie).
# The one place that knows how to turn a base OS into a PiellyBox; the flashable
# image (scripts/build_image.sh) runs this same script on first boot.
#
# From a checkout:
#     sudo ./scripts/install.sh
# By downloading (no checkout needed):
#     curl -fsSL https://raw.githubusercontent.com/arcturus/piellybox/main/scripts/install.sh \
#       | sudo bash
#
# Environment:
#   PIELLYBOX_REPO      repo URL to download from when not run from a checkout
#                       (default: https://github.com/arcturus/piellybox)
#   PIELLYBOX_REF       branch to download (default: main)
#   PIELLYBOX_TARBALL   full URL of a source tarball (overrides REPO/REF)
#   PIELLYBOX_CONFIG    path of a ready-made config.yaml to install
#
# Safe to re-run: refreshes code/units, keeps an existing config.yaml.
set -euo pipefail

DEFAULT_REPO="https://github.com/arcturus/piellybox"
DEST=/opt/piellybox
CONF=/etc/piellybox

log(){ printf '\033[1;33m[piellybox]\033[0m %s\n' "$*"; }
die(){ printf '\033[1;31m[piellybox] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# ---- locate the source tree (checkout, or download it) ----------------------
SELF="${BASH_SOURCE[0]:-}"
SRC=""
if [ -n "$SELF" ] && [ -f "$SELF" ]; then
  cand="$(cd "$(dirname "$SELF")/.." && pwd)"
  [ -d "$cand/src/control_app" ] && SRC="$cand"
fi
if [ -z "$SRC" ]; then
  REPO="${PIELLYBOX_REPO:-$DEFAULT_REPO}"
  REF="${PIELLYBOX_REF:-main}"
  TARBALL="${PIELLYBOX_TARBALL:-}"
  if [ -z "$TARBALL" ]; then
    [ -n "$REPO" ] || die "not run from a checkout: set PIELLYBOX_REPO=<repo url> (or PIELLYBOX_TARBALL)"
    REPO="${REPO%/}"; REPO="${REPO%.git}"
    TARBALL="$REPO/archive/refs/heads/$REF.tar.gz"
  fi
  command -v curl >/dev/null || die "curl is required to download PiellyBox"
  SRC="$(mktemp -d /tmp/piellybox-src.XXXXXX)"
  trap 'rm -rf "$SRC"' EXIT
  log "Downloading $TARBALL"
  curl -fsSL "$TARBALL" | tar -xz -C "$SRC" --strip-components=1 \
    || die "could not download/unpack $TARBALL"
  [ -d "$SRC/src/control_app" ] || die "$TARBALL does not look like a PiellyBox source tree"
fi
log "Source: $SRC"

[ "$(id -u)" = 0 ] || die "run as root (sudo)"

# ---- packages ---------------------------------------------------------------
log "Installing packages…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends ca-certificates curl

# Tailscale is not in Debian/RPi OS repos — add the official one for this release.
if ! grep -q 'pkgs.tailscale.com' /etc/apt/sources.list.d/tailscale.list 2>/dev/null; then
  . /etc/os-release
  CODENAME="${VERSION_CODENAME:-trixie}"
  curl -fsSL "https://pkgs.tailscale.com/stable/debian/$CODENAME.noarmor.gpg" \
    -o /usr/share/keyrings/tailscale-archive-keyring.gpg
  echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian $CODENAME main" \
    > /etc/apt/sources.list.d/tailscale.list
  apt-get update -qq
fi

# Display stack: bare Xorg + xinit, no desktop / display manager / window
# manager. xserver-xorg-legacy provides the Xorg wrapper that lets the kiosk
# service start the X server. dnsmasq-base = the binary without its own service.
# Sound: PipeWire (+ its PulseAudio server and WirePlumber). Without a sound
# server Chromium on a Pi 4 plays nothing over HDMI — on real hardware it
# opened no ALSA device at all, while speaker-test on the same default worked.
apt-get install -y -qq --no-install-recommends \
  python3 python3-venv sudo \
  network-manager rfkill iw \
  hostapd dnsmasq-base \
  tailscale \
  xserver-xorg xserver-xorg-legacy xinit x11-xserver-utils \
  chromium fonts-dejavu-core fonts-noto-color-emoji \
  cec-utils xdotool \
  pipewire pipewire-pulse wireplumber
# PipeWire runs per user, started with the kiosk's login session; make sure
# its user units are enabled for every user (Debian normally does this).
systemctl --global enable pipewire.socket pipewire-pulse.socket wireplumber.service >/dev/null 2>&1 || true
# WirePlumber starts a new output at 40%, so the box sent a quiet signal and the
# TV had to be turned up to compensate. Full level; the TV remote sets volume.
mkdir -p /etc/wireplumber/wireplumber.conf.d
cat > /etc/wireplumber/wireplumber.conf.d/50-piellybox.conf <<'EOF'
# PiellyBox: outputs start at full level; volume is set on the TV.
wireplumber.settings = {
  device.routes.default-sink-volume = 1.0
}
EOF

# ---- service user -----------------------------------------------------------
log "Creating service user…"
id -u piellybox &>/dev/null || useradd --system --home "$DEST" --shell /usr/sbin/nologin piellybox
# video/render: GPU + /dev/cec0; input/tty: X input devices and the kiosk VT
for g in video render audio input tty; do
  if getent group "$g" >/dev/null; then usermod -aG "$g" piellybox; fi
done

# ---- files ------------------------------------------------------------------
log "Copying files to $DEST…"
mkdir -p "$DEST/src/control_app" "$DEST/scripts" "$DEST/services" "$CONF"
# trailing /. copies *contents*, so a re-run refreshes in place instead of nesting
cp -r "$SRC/src/control_app/." "$DEST/src/control_app/"
cp -r "$SRC/scripts/."         "$DEST/scripts/"
cp "$SRC/services/"*.service   "$DEST/services/"
chmod +x "$DEST/scripts/"*
ln -sf "$DEST/scripts/piellybox-config" /usr/local/bin/piellybox-config

log "Deploying config (kept if it already exists)…"
if [ -f "$CONF/config.yaml" ]; then
  log "  $CONF/config.yaml already present, left untouched"
elif [ -n "${PIELLYBOX_CONFIG:-}" ]; then
  cp "$PIELLYBOX_CONFIG" "$CONF/config.yaml"
  log "  installed $PIELLYBOX_CONFIG as $CONF/config.yaml"
else
  cp "$SRC/config/config.example.yaml" "$CONF/config.yaml"
  log "  created $CONF/config.yaml — EDIT IT: jellyfin_url, tailscale auth_key (wifi_country: the system's is kept unless you set one)"
fi
# hostapd/dnsmasq config is generated from config.yaml now; drop old static copies
rm -f "$CONF/hostapd.conf" "$CONF/dnsmasq.conf"
# the control app runs as `piellybox` and both reads and rewrites the config
chown -R piellybox:piellybox "$CONF"
chmod 700 "$CONF"
chmod 600 "$CONF/config.yaml"

log "Python venv + deps…"
python3 -m venv "$DEST/venv"
"$DEST/venv/bin/pip" install --quiet --upgrade pip
"$DEST/venv/bin/pip" install --quiet -r "$DEST/src/control_app/requirements.txt"
# $DEST is the service user's home (Chromium profile lives there)
chown -R piellybox:piellybox "$DEST"

# ---- setup hotspot passphrase (one per box) ----------------------------------
# Every box gets its own random passphrase, made here (for the flashable image:
# on its first boot, never at build time) and stored as setup_ap.passphrase.
# One the user set is kept, and so is `passphrase: ""` (an open hotspot); a
# config still holding the old shared default gets a new one. The passphrase
# itself is not printed: this output ends up in the journal.
log "Setup hotspot passphrase…"
AP_MSG="$(PIELLYBOX_CONFIG_DIR="$CONF" "$DEST/venv/bin/python" "$DEST/src/control_app/apconf.py" ensure-passphrase)" \
  || die "$CONF/config.yaml: could not set the setup hotspot passphrase (see message above)"
log "  $AP_MSG"
chown piellybox:piellybox "$CONF/config.yaml"
chmod 600 "$CONF/config.yaml"

# fail now, not when the hotspot is first needed, if the config is unusable
PIELLYBOX_CONFIG_DIR="$CONF" "$DEST/venv/bin/python" "$DEST/src/control_app/apconf.py" print >/dev/null \
  || die "$CONF/config.yaml: invalid setup_ap / wifi_country settings (see message above)"

# ---- privileges -------------------------------------------------------------
log "Root-owned wrappers for the app's network changes…"
# Outside $DEST on purpose: $DEST belongs to the piellybox user, and a wrapper
# it could edit would be root for it. The wrappers check their arguments and
# run fixed nmcli / tailscale command lines; secrets reach them on stdin.
WRAPPERS=/usr/local/lib/piellybox
install -d -m 755 -o root -g root "$WRAPPERS"
install -m 755 -o root -g root "$SRC/scripts/lib/piellybox-nm.sh" "$WRAPPERS/piellybox-nm"
install -m 755 -o root -g root "$SRC/scripts/lib/piellybox-ts.sh" "$WRAPPERS/piellybox-ts"

log "Sudoers for piellybox (only the commands the app runs)…"
# Exact command lines and the two wrappers, no nmcli/tailscale wildcards. The
# wrappers take arguments (sudo passes any), and refuse everything but their
# own few operations.
SUDOERS_TMP="$(mktemp)"
cat > "$SUDOERS_TMP" <<'EOF'
piellybox ALL=(root) NOPASSWD: \
  /usr/bin/systemctl start piellybox-hostapd.service, \
  /usr/bin/systemctl stop piellybox-hostapd.service, \
  /usr/bin/systemctl start piellybox-dnsmasq.service, \
  /usr/bin/systemctl stop piellybox-dnsmasq.service, \
  /usr/bin/nmcli radio wifi on, \
  /usr/local/lib/piellybox/piellybox-nm, \
  /usr/local/lib/piellybox/piellybox-ts
EOF
# Defence in depth: don't log the app's allowed commands (no secret is on a
# command line any more). Classic sudo >= 1.8.29 knows these settings; others
# (sudo-rs, e.g. on newer Ubuntu) reject them, and a rejected line must not
# break the install — keep it only if visudo accepts it.
SUDOERS_LOG_DEFAULTS='Defaults:piellybox !log_allowed, !log_input, !log_output'
SUDOERS_TRY="$(mktemp)"
{ printf '%s\n' "$SUDOERS_LOG_DEFAULTS"; cat "$SUDOERS_TMP"; } > "$SUDOERS_TRY"
if visudo -cf "$SUDOERS_TRY" >/dev/null 2>&1; then
  mv "$SUDOERS_TRY" "$SUDOERS_TMP"
else
  rm -f "$SUDOERS_TRY"
  log "  this sudo has no log_allowed setting: its log keeps the app's commands (they carry no secrets)"
fi
visudo -cf "$SUDOERS_TMP" >/dev/null || die "generated sudoers file is invalid"
install -m 440 -o root -g root "$SUDOERS_TMP" /etc/sudoers.d/piellybox
rm -f "$SUDOERS_TMP"

log "Allowing the kiosk service to start the X server…"
cat > /etc/X11/Xwrapper.config <<'EOF'
# PiellyBox: Xorg is started by piellybox-kiosk.service (xinit), not from a
# console login.
allowed_users=anybody
needs_root_rights=yes
EOF

log "Chromium policies for the kiosk (no save-password / autofill / permission prompts)…"
# A kiosk has no way to dismiss browser bubbles. Managed policies are read by
# Chromium at start; Jellyfin keeps its own login token, so no password
# manager is needed for the login to survive reboots.
mkdir -p /etc/chromium/policies/managed
cat > /etc/chromium/policies/managed/piellybox.json <<'EOF'
{
  "PasswordManagerEnabled": false,
  "PasswordLeakDetectionEnabled": false,
  "AutofillAddressEnabled": false,
  "AutofillCreditCardEnabled": false,
  "TranslateEnabled": false,
  "DefaultNotificationsSetting": 2,
  "DefaultGeolocationSetting": 2
}
EOF
chmod 644 /etc/chromium/policies/managed/piellybox.json

# ---- hardware ---------------------------------------------------------------
# Only a country the config names explicitly is applied. Without one, the
# system's stays (e.g. the country chosen in Raspberry Pi Imager) and is
# written back to the config, so the hotspot uses it too.
system_country() {
  local cc=""
  if command -v raspi-config >/dev/null; then
    cc="$(raspi-config nonint get_wifi_country 2>/dev/null || true)"
  fi
  if [ -z "$cc" ] && command -v iw >/dev/null; then
    cc="$(iw reg get 2>/dev/null | sed -n 's/^country \([A-Z][A-Z]\):.*/\1/p' | head -n1)"
  fi
  cc="$(printf '%s' "$cc" | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]')"
  case "$cc" in
    00|"") return 0 ;;                      # world domain / none: nothing to keep
    [A-Z][A-Z]) printf '%s\n' "$cc" ;;
  esac
}
COUNTRY="$(PIELLYBOX_CONFIG_DIR="$CONF" "$DEST/venv/bin/python" "$DEST/src/control_app/apconf.py" get wifi_country || true)"
if [ -n "$COUNTRY" ]; then
  log "WiFi regulatory domain (from $CONF/config.yaml): $COUNTRY"
  if command -v raspi-config >/dev/null; then
    raspi-config nonint do_wifi_country "$COUNTRY" || true   # also lifts the rfkill block
  else
    iw reg set "$COUNTRY" 2>/dev/null || true
  fi
else
  SYS_COUNTRY="$(system_country)"
  if [ -n "$SYS_COUNTRY" ]; then
    log "WiFi regulatory domain: keeping the system's ($SYS_COUNTRY), recorded in $CONF/config.yaml"
    PIELLYBOX_CONFIG_DIR="$CONF" PIELLYBOX_NO_APPLY=1 \
      "$DEST/scripts/piellybox-config" set wifi_country "$SYS_COUNTRY" >/dev/null \
      || log "  (could not write it to $CONF/config.yaml)"
  else
    log "WiFi regulatory domain: none set — set one with: sudo piellybox-config set wifi_country <XX>"
  fi
fi
rfkill unblock wifi 2>/dev/null || true

log "Enabling HDMI-CEC…"
CFG_BOOT="/boot/firmware/config.txt"
[ -f "$CFG_BOOT" ] || CFG_BOOT="/boot/config.txt"
if [ -f "$CFG_BOOT" ]; then
  grep -q '^cec_enable=1' "$CFG_BOOT" || printf '\n# PiellyBox: HDMI-CEC\ncec_enable=1\nhdmi_hotplug_bounce=200\n' >> "$CFG_BOOT"
else
  log "  (no config.txt found; enable CEC per hw/cec.md)"
fi

log "Sound over HDMI only (onboard headphone jack off)…"
# With the jack's sound device present it is card 0, and the default output
# goes to it instead of the TV. An appliance on a TV has no use for it.
if [ -f "$CFG_BOOT" ]; then
  if grep -q '^dtparam=audio=' "$CFG_BOOT"; then
    sed -i 's/^dtparam=audio=.*/dtparam=audio=off/' "$CFG_BOOT"
  else
    printf '\n# PiellyBox: sound over HDMI only\ndtparam=audio=off\n' >> "$CFG_BOOT"
  fi
fi

# ---- services ---------------------------------------------------------------
log "Installing systemd units…"
cp "$DEST/services/"piellybox-*.service /etc/systemd/system/
systemctl daemon-reload
# The distro hostapd unit would grab the radio at boot; ours is on-demand.
systemctl disable --now hostapd.service 2>/dev/null || true
systemctl unmask hostapd.service 2>/dev/null || true
systemctl enable tailscaled.service
systemctl --no-block start tailscaled.service
for u in piellybox-control piellybox-kiosk piellybox-watchdog; do
  systemctl enable "$u".service
  # --no-block: also runs inside the first-boot oneshot of the flashable image
  systemctl --no-block restart "$u".service
done

log "Done. Next steps:"
echo "  1) Point it at your server (or edit $CONF/config.yaml):"
echo "       sudo piellybox-config set jellyfin_url http://<jellyfin-node>:8096"
echo "       sudo piellybox-config set home_node <tailscale-hostname>"
echo "       sudo piellybox-config set ts_auth_key <tskey-auth-…>"
echo "       sudo piellybox-config set wifi_country <XX>"
echo "  2) On the TV: pick a network; pair your phone if it needs a password."
log "Verify:  systemctl status piellybox-control piellybox-kiosk tailscaled"
