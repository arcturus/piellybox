#!/usr/bin/env bash
# PiellyBox health watchdog — runs forever, every 10s:
#   * wifi down but a known net is in range -> reconnect best known
#   * tailscaled not running               -> systemctl restart tailscaled
# The control app's state machine surfaces the result on TV; this just heals.
set -u
CFG=/etc/piellybox/config.yaml

best_known_ssid() {
  # strongest-scoring known network currently in range
  nmcli -t -f SSID,SIGNAL device wifi list 2>/dev/null \
    | while IFS=: read -r ssid signal; do
        [ -z "$ssid" ] && continue
        if grep -q "^  $ssid:" "$CFG" 2>/dev/null || grep -q "^\s*$ssid:" "$CFG"; then
          echo "$signal $ssid"
        fi
      done | sort -rn | head -1 | cut -d' ' -f2
}

while true; do
  # tailscaled alive?
  if ! systemctl is-active --quiet tailscaled; then
    systemctl restart tailscaled
  fi

  # wifi: connected?
  active=$(nmcli -t -f ACTIVE,SSID device wifi 2>/dev/null | awk -F: '$1=="yes"{print $2}')
  if [ -z "${active:-}" ]; then
    ssid=$(best_known_ssid)
    if [ -n "$ssid" ]; then
      # password comes from config (control app owns it); nmcli remembers the
      # profile too, so a plain connect usually works.
      nmcli device wifi connect "$ssid" 2>/dev/null || true
    fi
  fi

  sleep 10
done
