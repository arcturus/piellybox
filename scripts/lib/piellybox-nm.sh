#!/bin/bash
# piellybox-nm — the only NetworkManager changes the control app may make as
# root. install.sh installs it root-owned as /usr/local/lib/piellybox/piellybox-nm
# and the sudoers file lets the `piellybox` user run it (and not nmcli itself).
#
#   piellybox-nm up NAME                  bring up the saved WiFi profile NAME
#   piellybox-nm delete NAME              delete the WiFi profile(s) called NAME
#   piellybox-nm connect save|nosave open|wpa-psk|sae SSID
#       create a WiFi profile named after SSID (on disk, or in memory only with
#       `nosave`) and bring it up; on failure the new profile is removed.
#       For wpa-psk/sae the password is read from standard input (one line) and
#       handed to nmcli in a mode-600 file (`connection up … passwd-file`) that
#       is removed afterwards: it never appears in a command line, so neither
#       sudo's log nor a process list shows it.
#
# Every argument is checked: exact argument counts, fixed keywords, names that
# cannot be read as options (no leading '-', no control characters). Only
# 802-11-wireless profiles can be brought up or deleted. Exit status 2 means
# the request was refused; anything else is nmcli's.
set -euo pipefail
umask 077

if [ "$(id -u)" = 0 ]; then
  # as root (through sudo): fixed PATH, fixed secrets directory
  PATH=/usr/sbin:/usr/bin:/sbin:/bin
  SECRET_DIR=/run/piellybox/secrets
else
  # not root (tests, a dev box): nothing privileged can happen, so the PATH
  # (a fake nmcli) and the secrets directory may come from the caller
  SECRET_DIR="${PIELLYBOX_SECRET_DIR:-${TMPDIR:-/tmp}/piellybox-secrets-$(id -u)}"
fi
export PATH

refuse(){ printf 'piellybox-nm: %s\n' "$*" >&2; exit 2; }

has_ctrl(){ case "$1" in *[[:cntrl:]]*) return 0 ;; esac; return 1; }

# a NetworkManager profile name: 1-255 bytes, no control characters, not
# something nmcli could take for an option
check_name(){
  local n="$1"
  [ -n "$n" ] || refuse "empty name"
  [ "${#n}" -le 255 ] || refuse "name too long"
  case "$n" in -*) refuse "name must not start with '-'" ;; esac
  if has_ctrl "$n"; then refuse "name contains control characters"; fi
}

# an SSID: as a name, and at most 32 bytes
check_ssid(){
  check_name "$1"
  local bytes
  bytes="$(printf '%s' "$1" | wc -c)"
  [ "$((bytes))" -le 32 ] || refuse "SSID longer than 32 bytes"
}

# all profiles called NAME are WiFi profiles (and there is at least one)
is_wifi_profile(){
  local types t
  types="$(nmcli -g connection.type connection show id "$1" 2>/dev/null)" || return 1
  [ -n "$types" ] || return 1
  while IFS= read -r t; do
    [ "$t" = 802-11-wireless ] || return 1
  done <<<"$types"
}

cmd_up(){
  [ "$#" -eq 1 ] || refuse "usage: up NAME"
  check_name "$1"
  is_wifi_profile "$1" || refuse "no WiFi profile called that"
  nmcli connection up id "$1" </dev/null
}

cmd_delete(){
  [ "$#" -eq 1 ] || refuse "usage: delete NAME"
  check_name "$1"
  is_wifi_profile "$1" || refuse "no WiFi profile called that"
  nmcli connection delete id "$1" </dev/null
}

SECRET_FILE=""
cleanup(){ if [ -n "$SECRET_FILE" ]; then rm -f "$SECRET_FILE"; fi; }
trap cleanup EXIT

cmd_connect(){
  [ "$#" -eq 3 ] || refuse "usage: connect save|nosave open|wpa-psk|sae SSID"
  local save="$1" sec="$2" ssid="$3" pw="" out uuid
  case "$save" in save) save=yes ;; nosave) save=no ;; *) refuse "bad save mode" ;; esac
  case "$sec" in open|wpa-psk|sae) ;; *) refuse "bad security" ;; esac
  check_ssid "$ssid"
  local -a secargs=()
  if [ "$sec" != open ]; then
    IFS= read -r pw || [ -n "$pw" ] || refuse "no password on standard input"
    pw="${pw%$'\r'}"
    if [ "$sec" = wpa-psk ]; then
      # WPA-PSK: an 8-63 character passphrase or 64 hex digits
      [ "${#pw}" -ge 8 ] && [ "${#pw}" -le 64 ] || refuse "password must be 8-64 characters"
    else
      [ "${#pw}" -ge 1 ] && [ "${#pw}" -le 256 ] || refuse "password must be 1-256 characters"
    fi
    if has_ctrl "$pw"; then refuse "password contains control characters"; fi
    local parent
    parent="$(dirname "$SECRET_DIR")"
    [ -d "$parent" ] || mkdir -m 755 "$parent"
    [ -d "$SECRET_DIR" ] || mkdir -m 700 "$SECRET_DIR"
    chmod 700 "$SECRET_DIR"
    SECRET_FILE="$(mktemp "$SECRET_DIR/psk.XXXXXX")"
    chmod 600 "$SECRET_FILE"
    # printf is a shell builtin: the password is not in any process's argv
    printf '802-11-wireless-security.psk:%s\n' "$pw" >"$SECRET_FILE"
    pw=""
    secargs=(wifi-sec.key-mgmt "$sec")
  fi
  # C locale: the "Connection '…' (<uuid>) successfully added." line is parsed
  out="$(LC_ALL=C nmcli connection add save "$save" type wifi con-name "$ssid" ssid "$ssid" \
           ${secargs[@]+"${secargs[@]}"} </dev/null)" || exit $?
  # the last "(<uuid>) successfully added" (an SSID may itself look like one)
  uuid="$(printf '%s\n' "$out" \
    | sed -n 's/.*(\([0-9a-fA-F-]\{36\}\)) successfully added.*/\1/p' | tail -n1)"
  [ -n "$uuid" ] || { printf 'piellybox-nm: could not read the new profile id\n' >&2; exit 1; }
  local rc=0
  if [ -n "$SECRET_FILE" ]; then
    nmcli -w 50 connection up uuid "$uuid" passwd-file "$SECRET_FILE" </dev/null || rc=$?
  else
    nmcli -w 50 connection up uuid "$uuid" </dev/null || rc=$?
  fi
  if [ "$rc" -ne 0 ]; then
    # leave nothing behind (like `nmcli device wifi connect` does)
    nmcli connection delete uuid "$uuid" </dev/null >/dev/null 2>&1 || true
    exit "$rc"
  fi
}

[ "$#" -ge 1 ] || refuse "usage: up NAME | delete NAME | connect save|nosave open|wpa-psk|sae SSID"
op="$1"; shift
case "$op" in
  up) cmd_up "$@" ;;
  delete) cmd_delete "$@" ;;
  connect) cmd_connect "$@" ;;
  *) refuse "unknown operation" ;;
esac
