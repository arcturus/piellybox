#!/usr/bin/env bash
# PiellyBox health watchdog — runs forever, every 10s:
#   * tailscaled not running                    -> systemctl restart tailscaled
#   * wifi down but a saved network is in range -> bring its NM profile up
# The control app's state machine surfaces the result on TV; this just heals.
#
# Network switches belong to the control app: while it is changing networks
# (a connect running, the TV waiting for a picked network, the setup hotspot
# up) its /api/state says "wifi_busy": true, and the reconnect branch is
# skipped — otherwise the radio, briefly down mid-switch, would be put back on
# the *old* network. If the app does not answer, the watchdog heals as before.
#
# Captive portals (hotel/café WiFi waiting for its sign-in page): nothing here
# acts on them. Behind a portal the WiFi link is active, so the reconnect
# branch is skipped, and tailscaled is running (it just cannot reach its
# servers yet), so it is not restarted. Both checks look at "is it running /
# is it associated", never at "is the internet reachable" — keep it that way,
# or the watchdog will fight the control app's portal state.
set -u

APP_STATE_URL="${PIELLYBOX_STATE_URL:-http://127.0.0.1:${PIELLYBOX_PORT:-8080}/api/state}"
INTERVAL="${PIELLYBOX_WATCHDOG_INTERVAL:-10}"

# One value per line, unescaped: SSIDs may contain spaces, ':' or regex chars,
# so never split them on a delimiter or feed them to grep as a pattern.
saved_wifi_profiles() {   # profile names
  nmcli -t --escape no -f NAME,TYPE connection show 2>/dev/null \
    | sed -n 's/:802-11-wireless$//p'
}
profile_ssid() {          # the SSID a profile is for (not its name)
  nmcli --escape no -g 802-11-wireless.ssid connection show id "$1" 2>/dev/null
}
ssids_in_range() {   # nmcli lists strongest first; a scan is wanted here
  nmcli -t --escape no -f SSID device wifi list 2>/dev/null
}

# Is the radio on a network? From NetworkManager's cached list: `--rescan no`,
# so this 10 s check never takes the radio off-channel (the default rescans
# whenever the list is older than 30 s — during playback too).
wifi_active() {
  nmcli -t -f ACTIVE device wifi list --rescan no 2>/dev/null | grep -qx yes
}

# The control app is switching networks right now?
app_busy() {
  curl -fsS --max-time 3 "$APP_STATE_URL" 2>/dev/null | grep -q '"wifi_busy":true'
}

best_known_profile() {
  # Saved profile of the strongest network in range. Matched by the profile's
  # SSID, not its name: Raspberry Pi Imager names its profile "preconfigured",
  # the control app names its own after the SSID.
  local name ssid names=() ssids=() i
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    ssid=$(profile_ssid "$name")
    [ -n "$ssid" ] || continue
    names+=("$name"); ssids+=("$ssid")
  done < <(saved_wifi_profiles)
  [ ${#names[@]} -gt 0 ] || return 0
  while IFS= read -r ssid; do
    [ -n "$ssid" ] || continue
    for i in "${!ssids[@]}"; do
      if [ "${ssids[$i]}" = "$ssid" ]; then
        printf '%s\n' "${names[$i]}"
        return 0
      fi
    done
  done < <(ssids_in_range)
}

check_once() {
  # tailscaled alive?
  if ! systemctl is-active --quiet tailscaled; then
    systemctl restart tailscaled
  fi

  # While the setup hotspot owns wlan0 (phone pairing in flight) leave it alone.
  systemctl is-active --quiet piellybox-hostapd.service && return 0
  wifi_active && return 0
  app_busy && return 0
  local name
  name=$(best_known_profile)
  if [ -n "$name" ]; then
    # credentials live in the saved profile; never create a new one here
    nmcli connection up id "$name" >/dev/null 2>&1 || true
  fi
}

# PIELLYBOX_WATCHDOG_ONCE=1: one round and exit (tests)
if [ -n "${PIELLYBOX_WATCHDOG_ONCE:-}" ]; then
  check_once
  exit 0
fi
while true; do
  check_once
  sleep "$INTERVAL"
done
