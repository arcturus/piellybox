#!/bin/sh
# PiellyBox: first step of piellybox-hostapd.service, run as root.
#
# The control app's user (`piellybox`) owns /etc/piellybox and may start the
# hotspot unit, so root must not read or write a file there: any file or
# link in that directory is `piellybox`'s choice. (Earlier versions of
# config.py wrote through a fixed config.yaml.tmp and followed a link put
# there; the writer now uses a fresh temporary file, and this rule stays as
# defence in depth.) So:
#   1. the hotspot passphrase is saved in config.yaml (if it has none) by
#      `apconf.py ensure-passphrase` run as `piellybox`, not as root;
#   2. config.yaml is read as `piellybox` and copied into the unit's own
#      root-only directory ($PIELLYBOX_CONFIG_DIR, the unit's
#      RuntimeDirectory, mode 700);
# and the unit's `apconf.py up|down`, as root, use only that copy.
set -eu

APP_USER="${PIELLYBOX_APP_USER:-piellybox}"
APP_CONF="${PIELLYBOX_APP_CONFIG_DIR:-/etc/piellybox}"
PRIVATE="${PIELLYBOX_CONFIG_DIR:?not set (the private directory of the unit)}"
PY=/opt/piellybox/venv/bin/python
APCONF=/opt/piellybox/src/control_app/apconf.py

if [ "$PRIVATE" = "$APP_CONF" ]; then
  echo "piellybox hotspot: PIELLYBOX_CONFIG_DIR must be root's own copy, not $APP_CONF" >&2
  exit 1
fi

as_app() {
  # `piellybox` and its own groups, no capabilities (setpriv drops them when it
  # leaves uid 0)
  setpriv --reuid="$APP_USER" --regid="$APP_USER" --init-groups -- "$@"
}

# 1. a passphrase in config.yaml, so the TV shows the one hostapd uses; fails
#    (and so does the unit) when config.yaml cannot take one, as `up` did
as_app env PIELLYBOX_CONFIG_DIR="$APP_CONF" PYTHONDONTWRITEBYTECODE=1 \
  "$PY" "$APCONF" ensure-passphrase

# 2. root's copy: written by root in its own directory, from what `piellybox`
#    can read (a link at config.yaml gets root nothing `piellybox` could not
#    read itself)
umask 077
rm -f "$PRIVATE/config.yaml" "$PRIVATE/config.yaml.new"
if ! as_app cat "$APP_CONF/config.yaml" > "$PRIVATE/config.yaml.new"; then
  rm -f "$PRIVATE/config.yaml.new"
  echo "piellybox hotspot: could not read $APP_CONF/config.yaml" >&2
  exit 1
fi
mv -f "$PRIVATE/config.yaml.new" "$PRIVATE/config.yaml"
