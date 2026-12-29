#!/usr/bin/env bash
# PiellyBox: security checks on a real box. Run it on the Pi, from the checkout
# the box was installed from:
#
#     sudo ./hw/check.sh
#
# It changes nothing: `sudo -l` is asked whether a command would be allowed
# (the command does not run), the wrappers are only called with arguments they
# refuse, and the web requests are GETs. It prints PASS / FAIL / WARN / SKIP
# lines without any password, network name or address, so the output can go in
# an issue. Exit status: 0 no FAIL, 1 at least one, 2 could not run.
#
# The log check says something only after a network was set up from the TV or
# the phone since the last boot; otherwise it is a SKIP.
#
# Not checked: what a process list shows while a network is being joined.
set -uo pipefail

DEST=/opt/piellybox
CONF=/etc/piellybox
NM_DIR=/etc/NetworkManager/system-connections
WRAPPERS=/usr/local/lib/piellybox
UNITS=/etc/systemd/system
LOG_DIR=/var/log
PY="$DEST/venv/bin/python"
PORT=8080
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP=""
FAILS=0

pass(){ printf 'PASS  %s\n' "$*"; }
warn(){ printf 'WARN  %s\n' "$*"; }
skip(){ printf 'SKIP  %s\n' "$*"; }
fail(){ printf 'FAIL  %s\n' "$*"; FAILS=$((FAILS + 1)); }

# ---- the installed code is this checkout's ------------------------------------
check_version() {
  local d u stale=""
  for d in src/control_app scripts; do
    diff -rq -x __pycache__ "$HERE/$d" "$DEST/$d" >/dev/null 2>&1 || stale="$stale $d"
  done
  for u in "$HERE"/services/piellybox-*.service; do
    cmp -s "$u" "$UNITS/${u##*/}" || stale="$stale ${u##*/}"
  done
  if [ -z "$stale" ]; then
    pass "the installed code is the same as this checkout"
  else
    fail "the installed code differs from this checkout (run install.sh again):$stale"
  fi
}

# ---- owners and modes ---------------------------------------------------------
check_files() {
  local bad f
  if ! bad="$(find "$DEST" ! -type l \( ! -user root -o -perm /022 \) -print -quit 2>/dev/null)"; then
    fail "could not look through $DEST"
  elif [ -z "$bad" ]; then
    pass "$DEST is root's and nobody else can write to it"
  else
    fail "$DEST has files that are not root's, or that others can write to"
  fi
  for f in "$WRAPPERS/piellybox-nm" "$WRAPPERS/piellybox-ts"; do
    if [ "$(stat -c '%U %a' "$f" 2>/dev/null)" = "root 755" ]; then
      pass "${f##*/} is root's, mode 755"
    else
      fail "${f##*/} is missing, or not root's with mode 755"
    fi
  done
  if [ "$(stat -c '%U %a' "$CONF/config.yaml" 2>/dev/null)" = "piellybox 600" ]; then
    pass "config.yaml is readable by the control app's user only"
  else
    fail "config.yaml is missing, or not piellybox's with mode 600"
  fi
  if [ -n "$(ls -A /run/piellybox/secrets 2>/dev/null)" ]; then
    fail "a password file was left in /run/piellybox/secrets"
  else
    pass "no password file left in /run/piellybox/secrets"
  fi
}

# ---- who runs what --------------------------------------------------------------
check_users() {
  local pid user
  pid="$(systemctl show -p MainPID --value piellybox-control.service 2>/dev/null)"
  user="$(ps -o user:32= -p "${pid:-0}" 2>/dev/null | tr -d ' ')"
  if [ "$user" = piellybox ]; then
    pass "the control app runs as piellybox"
  else
    fail "the control app is not running as piellybox"
  fi
  if ! pgrep -f -- --remote-debugging-port >/dev/null; then
    fail "the kiosk's Chromium is not running"
  elif ps -eo user:32=,args= | grep -- '--remote-debugging-port' | grep -v grep \
       | awk '$1 != "piellybox-kiosk" { n++ } END { exit n ? 1 : 0 }'; then
    pass "Chromium runs as piellybox-kiosk"
  else
    fail "a kiosk process runs as another user than piellybox-kiosk"
  fi
}

# ---- sudo rules -------------------------------------------------------------------
# would sudo let <user> run this as root? (asks only: -l runs nothing)
sudo_allows(){ local u="$1"; shift; sudo -n -l -U "$u" "$@" >/dev/null 2>&1; }

expect_allowed() {   # <what> <command…>
  local what="$1"; shift
  if sudo_allows piellybox "$@"; then pass "sudo allows piellybox: $what"
  else fail "sudo refuses piellybox: $what (the app needs it)"; fi
}
expect_refused() {   # <what> <command…>
  local what="$1"; shift
  if sudo_allows piellybox "$@"; then fail "sudo allows piellybox: $what"
  else pass "sudo refuses piellybox: $what"; fi
}

check_sudo() {
  # these first: if sudo refused everything, the refusals would prove nothing
  local before="$FAILS"
  expect_allowed "start the hotspot" /usr/bin/systemctl start piellybox-hostapd.service
  expect_allowed "the WiFi wrapper" "$WRAPPERS/piellybox-nm"
  expect_allowed "the Tailscale wrapper" "$WRAPPERS/piellybox-ts"
  if [ "$FAILS" -ne "$before" ]; then
    skip "commands sudo must refuse: not meaningful until the lines above pass"
  else
    expect_refused "tailscale up --ssh" /usr/bin/tailscale up --ssh
    expect_refused "nmcli with a file of its choice" \
      /usr/bin/nmcli connection up id x passwd-file /etc/shadow
    expect_refused "other services" /usr/bin/systemctl restart ssh.service
    expect_refused "a root shell" /bin/bash
  fi
  if LC_ALL=C sudo -n -l -U piellybox-kiosk 2>&1 | grep -c 'is not allowed to run sudo' >/dev/null; then
    pass "the kiosk's user has no sudo rules"
  else
    fail "the kiosk's user may have sudo rules (sudo -l -U piellybox-kiosk)"
  fi
}

refuses() {   # <what> <wrapper> <args…>: must exit 2 without doing anything
  local what="$1" rc=0; shift
  "$@" </dev/null >/dev/null 2>&1 || rc=$?
  if [ "$rc" -eq 2 ]; then pass "$what"; else fail "$what (exit status $rc, not 2)"; fi
}
check_wrappers() {
  refuses "the Tailscale wrapper refuses extra options" "$WRAPPERS/piellybox-ts" up box --ssh
  refuses "the WiFi wrapper refuses names that look like options" "$WRAPPERS/piellybox-nm" up --help
}

# ---- secrets in the logs --------------------------------------------------------------
# One secret per line: WiFi passwords (config.yaml, NetworkManager), the
# hotspot's passphrase, and the start of any Tailscale key. Kept in a file only
# root can read; never on a command line. Under 8 characters: left out, they
# would match by chance.
write_secrets() {   # <file>
  "$PY" -I - "$CONF/config.yaml" "$NM_DIR" >"$1" <<'PY'
import glob, os, sys
import yaml

raw = yaml.safe_load(open(sys.argv[1])) or {}
found = {"tskey-"}
nets = raw.get("known_networks")
for v in (nets.values() if isinstance(nets, dict) else []):
    found.add(str((v.get("password") if isinstance(v, dict) else v) or ""))
found.add(str((raw.get("setup_ap") or {}).get("passphrase") or ""))
for f in glob.glob(os.path.join(sys.argv[2], "*.nmconnection")):
    for line in open(f, errors="replace"):
        if line.startswith("psk="):
            found.add(line[4:].rstrip("\n"))
for s in sorted(found):
    if s == "tskey-" or (len(s) >= 8 and "\n" not in s):
        print(s)
PY
}

# lines of standard input holding a secret, then all lines: "<hits> <lines>"
count_hits() {   # <secrets file>
  "$PY" -I -c '
import sys
secrets = [s for s in open(sys.argv[1], "rb").read().splitlines() if s]
hits = lines = 0
for line in sys.stdin.buffer:
    lines += 1
    hits += any(s in line for s in secrets)
print(hits, lines)' "$1"
}

check_logs() {
  local s="$TMP/secrets" hits lines old
  if ! write_secrets "$s"; then
    fail "could not read the passwords to look for in the logs"
    return
  fi
  read -r hits lines < <(journalctl -b -a -o cat --no-pager 2>/dev/null | count_hits "$s")
  if [ "${lines:-0}" -eq 0 ]; then
    fail "could not read the system journal"
  elif [ "${hits:-1}" -ne 0 ]; then
    fail "a WiFi password, the hotspot's or a Tailscale key is in the log since the last boot ($hits lines)"
  elif [ "$(journalctl -b -a -o cat --no-pager -u NetworkManager 2>/dev/null \
            | grep -c 'op="connection-add')" -eq 0 ]; then
    skip "passwords in the log: none found, but no network was set up since the last boot; set one up, then run this again before rebooting"
  else
    pass "no password or Tailscale key in the log since the last boot, with a network set up in it"
  fi
  # older versions did log them (#17); those logs go away by themselves
  read -r old lines < <({ journalctl -a -o cat --no-pager 2>/dev/null
                          cat "$LOG_DIR"/auth.log* "$LOG_DIR"/syslog* 2>/dev/null; } | count_hits "$s")
  if [ "${old:-0}" -gt "${hits:-0}" ]; then
    warn "older logs hold a password or a Tailscale key, as versions before #26 wrote them; to drop them: sudo journalctl --rotate && sudo journalctl --vacuum-time=1s"
  fi
  if grep -qx piellyboxsetup "$s"; then
    fail "the hotspot still has the old shared passphrase (run install.sh again)"
  else
    pass "the hotspot does not use the old shared passphrase"
  fi
}

# ---- network ----------------------------------------------------------------------
check_debug_port() {
  local addrs
  addrs="$(ss -ltnH 'sport = :9222' 2>/dev/null | awk '{ print $4 }')"
  if [ -z "$addrs" ]; then
    skip "Chromium's debugging port: nothing listens on 9222 (is the kiosk running?)"
  elif printf '%s\n' "$addrs" | grep -vcE '^(127\.0\.0\.1|\[::1\]):9222$' >/dev/null; then
    fail "Chromium's debugging port 9222 can be reached from other machines"
  else
    pass "Chromium's debugging port 9222 listens on this box only"
  fi
}

http_code(){ curl -s -o /dev/null -m 5 -w '%{http_code}' "$@" 2>/dev/null; }

check_api() {
  local ip path code
  if [ "$(http_code "http://127.0.0.1:$PORT/health")" != 200 ]; then
    fail "the control app does not answer on port $PORT"
    return
  fi
  case "$("$DEST/scripts/piellybox-config" pairing 2>/dev/null)" in
    *": on") pass "phone pairing is on" ;;
    *": off") warn "phone pairing is off: anyone on the network can control the box"; return ;;
    *) fail "could not tell whether phone pairing is on"; return ;;
  esac
  # to its own network address the box is a stranger like any other machine
  ip="$(ip -4 -o addr show scope global 2>/dev/null | awk '{ sub("/.*", "", $4); print $4; exit }')"
  if [ -z "$ip" ]; then
    skip "requests without pairing: the box has no network address"
  else
    for path in /api/config /api/state /api/auth/devices; do
      code="$(http_code "http://$ip:$PORT$path")"
      if [ "$code" = 401 ]; then pass "$path is refused without pairing"
      else fail "$path without pairing: HTTP $code, not 401"; fi
    done
  fi
  code="$(http_code -H 'Host: other-site.example' "http://127.0.0.1:$PORT/api/config")"
  case "$code" in
    401|403) pass "a page under another site's name does not count as the TV" ;;
    *) fail "a request under another site's name: HTTP $code, not 401 or 403" ;;
  esac
}

main() {
  [ "$(id -u)" = 0 ] || { echo "run as root: sudo $0" >&2; exit 2; }
  [ -d "$DEST/src/control_app" ] || { echo "PiellyBox is not installed here ($DEST)" >&2; exit 2; }
  umask 077
  TMP="$(mktemp -d)" || exit 2
  trap 'rm -rf "$TMP"' EXIT
  check_version
  check_files
  check_users
  check_sudo
  check_wrappers
  check_logs
  check_debug_port
  check_api
  echo
  if [ "$FAILS" -eq 0 ]; then echo "No check failed."; else echo "$FAILS check(s) failed."; exit 1; fi
}

# sourced by the tests: functions only
if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
