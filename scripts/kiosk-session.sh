#!/bin/sh
# PiellyBox kiosk X session, for piellybox-kiosk.service. The kiosk runs as its
# own user (piellybox-kiosk), not the control app's (piellybox): a compromised
# Chromium gets neither the app's sudo rules nor its config. Three entry points:
#
#   kiosk-session.sh prepare  ExecStartPre, as root: reads the Jellyfin address
#                             pin as the control app's user (only it can read
#                             config.yaml) into /run/piellybox/kiosk-host-rules
#   kiosk-session.sh xinit    ExecStart, as the kiosk user: a new X cookie, then
#                             xinit with this script as the only X client
#   kiosk-session.sh          (run by xinit) the session: Chromium fullscreen
#
# When Chromium exits, X exits and systemd restarts the unit.

APP_DIR=${PIELLYBOX_DIR:-/opt/piellybox}
APP_USER=${PIELLYBOX_APP_USER:-piellybox}
RULES=${PIELLYBOX_KIOSK_RULES:-/run/piellybox/kiosk-host-rules}
RUN=${RUNTIME_DIRECTORY:-/run/piellybox-kiosk}   # the unit's RuntimeDirectory (0700)

# Optional jellyfin_address (config.yaml): Chromium reaches the Jellyfin host
# at that IP instead of resolving its name — the same pin the control app's
# health check uses. Empty when not configured. Root only runs the Python as
# the control app's user and writes a file in its own /run/piellybox; never
# fails (the kiosk starts without a pin).
prepare() {
  dir=${RULES%/*}
  mkdir -p "$dir" || return 0
  rule=$(setpriv --reuid="$APP_USER" --regid="$APP_USER" --init-groups -- \
           "$APP_DIR/venv/bin/python" "$APP_DIR/src/control_app/jellyfin.py" chromium-rule \
           2>/dev/null) || rule=""
  case "$rule" in *"
"*) rule="" ;; esac                                  # one line, or nothing
  tmp=$(mktemp "$dir/.kiosk-host-rules.XXXXXX") || return 0
  printf '%s\n' "$rule" > "$tmp" && chmod 644 "$tmp" && mv -f "$tmp" "$RULES" \
    || rm -f "$tmp"
  return 0
}

# X with a cookie: only holders of $RUN/Xauthority (this user) and the users
# the session lets in by uid (below) can use the display. The cookie never
# goes on a command line: xauth reads it on stdin.
start_x() {
  self=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
  XAUTHORITY="$RUN/Xauthority"
  export XAUTHORITY
  cookie=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
  [ ${#cookie} -eq 32 ] || { echo "kiosk: could not make an X cookie" >&2; exit 1; }
  rm -f "$XAUTHORITY"
  ( umask 077 && printf 'add :0 . %s\n' "$cookie" | xauth -q -f "$XAUTHORITY" source - ) \
    || { echo "kiosk: xauth failed" >&2; exit 1; }
  exec xinit "$self" -- :0 vt7 -nolisten tcp -nocursor -auth "$XAUTHORITY"
}

session() {
  # The control app (another user) injects CEC keys (and pointer moves when
  # DevTools is down) with xdotool on this display: let that one user in.
  xhost "+si:localuser:$APP_USER" >/dev/null \
    || echo "kiosk: xhost failed: TV-remote keys will not reach the screen" >&2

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

  RULE=$(cat "$RULES" 2>/dev/null || true)

  # Persistent profile in the kiosk user's home (not incognito): the Jellyfin
  # login survives reboots. DevTools (CDP) on loopback only: the control app
  # drives pointer/keyboard and navigation through it.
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
    --remote-debugging-address=127.0.0.1 \
    --remote-debugging-port=9222 \
    ${RULE:+"--host-resolver-rules=$RULE"} \
    http://127.0.0.1:8080/
}

case "${1:-}" in
  prepare) prepare ;;
  xinit) start_x ;;
  "") session ;;
  *) echo "usage: kiosk-session.sh [prepare | xinit]" >&2; exit 2 ;;
esac
