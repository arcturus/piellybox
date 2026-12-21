#!/bin/sh
# PiellyBox kiosk X session — the only X client, started by xinit from
# piellybox-kiosk.service. When Chromium exits, X exits and systemd restarts us.

# never blank the TV
xset s off
xset -dpms
xset s noblank

# No window manager: tell Chromium the exact screen size so it fills it.
SIZE=$(xrandr --current 2>/dev/null | awk '/\*/ {print $1; exit}')
W=${SIZE%x*}; H=${SIZE#*x}
case "$W$H" in ''|*[!0-9]*) W=1920; H=1080 ;; esac

# Wait for the control app (up to 60s) so the first paint isn't an error page.
i=0
while [ "$i" -lt 60 ]; do
  curl -sf -o /dev/null http://127.0.0.1:8080/api/state && break
  i=$((i + 1)); sleep 1
done

BROWSER=$(command -v chromium || command -v chromium-browser) || {
  echo "kiosk: chromium not installed" >&2; exit 1; }

# Optional jellyfin_address (config.yaml): reach the Jellyfin host at that IP
# instead of resolving its name — the same pin the control app's health check
# uses. Empty when not configured (or outside an installed box).
RULE=$(/opt/piellybox/venv/bin/python /opt/piellybox/src/control_app/jellyfin.py chromium-rule 2>/dev/null || true)

# Persistent profile (not incognito): the Jellyfin login survives reboots.
# CDP on loopback: the control app drives pointer/keyboard through it.
exec "$BROWSER" \
  --kiosk \
  --window-position=0,0 --window-size="$W,$H" \
  --user-data-dir="$HOME/.chromium-kiosk" \
  --no-first-run \
  --noerrdialogs \
  --disable-infobars \
  --disable-session-crashed-bubble \
  --disable-features=Translate \
  --check-for-update-interval=31536000 \
  --password-store=basic \
  --autoplay-policy=no-user-gesture-required \
  --remote-debugging-port=9222 \
  ${RULE:+"--host-resolver-rules=$RULE"} \
  http://127.0.0.1:8080/
