#!/usr/bin/env bash
# PiellyBox health watchdog — runs forever, every 10s:
#   * tailscaled not running                    -> systemctl restart tailscaled
#   * wifi down but a saved network is in range -> bring its NM profile up
# The control app's state machine surfaces the result on TV; this just heals.
#
# Captive portals (hotel/café WiFi waiting for its sign-in page): nothing here
# acts on them. Behind a portal the WiFi link is active, so the reconnect
# branch is skipped, and tailscaled is running (it just cannot reach its
# servers yet), so it is not restarted. Both checks look at "is it running /
# is it associated", never at "is the internet reachable" — keep it that way,
# or the watchdog will fight the control app's portal state.
set -u

# One value per line, unescaped: SSIDs may contain spaces, ':' or regex chars,
# so never split them on a delimiter or feed them to grep as a pattern.
saved_wifi_profiles() {
  nmcli -t --escape no -f NAME,TYPE connection show 2>/dev/null \
    | sed -n 's/:802-11-wireless$//p'
}
ssids_in_range() {   # nmcli lists strongest first
  nmcli -t --escape no -f SSID device wifi list 2>/dev/null
}

best_known_ssid() {
  # Strongest network in range that has a saved NetworkManager profile. The
  # control app creates those profiles (named after the SSID) when it pairs,
  # so only networks the user actually joined can match.
  local saved ssid
  saved=$(saved_wifi_profiles)
  [ -n "$saved" ] || return 0
  while IFS= read -r ssid; do
    [ -n "$ssid" ] || continue
    if printf '%s\n' "$saved" | grep -qxF -- "$ssid"; then
      printf '%s\n' "$ssid"
      return 0
    fi
  done < <(ssids_in_range)
}

while true; do
  # tailscaled alive?
  if ! systemctl is-active --quiet tailscaled; then
    systemctl restart tailscaled
  fi

  # While the setup hotspot owns wlan0 (phone pairing in flight) leave it alone.
  if ! systemctl is-active --quiet piellybox-hostapd.service; then
    active=$(nmcli -t -f ACTIVE,SSID device wifi 2>/dev/null | awk -F: '$1=="yes"{print "yes"; exit}')
    if [ -z "${active:-}" ]; then
      ssid=$(best_known_ssid)
      if [ -n "$ssid" ]; then
        # credentials live in the saved profile; never create a new one here
        nmcli connection up id "$ssid" >/dev/null 2>&1 || true
      fi
    fi
  fi

  sleep 10
done
