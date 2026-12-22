#!/bin/bash
# piellybox-ts — the only Tailscale changes the control app may make as root.
# install.sh installs it root-owned as /usr/local/lib/piellybox/piellybox-ts and
# the sudoers file lets the `piellybox` user run it (and not tailscale itself).
#
#   piellybox-ts up HOSTNAME   join the tailnet with the auth key read from
#                              standard input (one line), as
#                              `tailscale up --auth-key=file:<f> --hostname=HOSTNAME
#                               --accept-routes=false` — nothing else (no --ssh,
#                              no exit node, no other login server)
#   piellybox-ts down          `tailscale down`
#
# The key goes to tailscale in a mode-600 file under /run/piellybox/secrets
# that is removed afterwards: it never appears in a command line, so neither
# sudo's log nor a process list shows it. Exit status 2 means the request was
# refused; anything else is tailscale's.
set -euo pipefail
umask 077
# byte-wise character classes and ranges in the checks below
export LC_ALL=C

if [ "$(id -u)" = 0 ]; then
  PATH=/usr/sbin:/usr/bin:/sbin:/bin
  SECRET_DIR=/run/piellybox/secrets
else
  # not root (tests, a dev box): nothing privileged can happen, so the PATH
  # (a fake tailscale) and the secrets directory may come from the caller
  SECRET_DIR="${PIELLYBOX_SECRET_DIR:-${TMPDIR:-/tmp}/piellybox-secrets-$(id -u)}"
fi
export PATH

refuse(){ printf 'piellybox-ts: %s\n' "$*" >&2; exit 2; }

SECRET_FILE=""
cleanup(){ if [ -n "$SECRET_FILE" ]; then rm -f "$SECRET_FILE"; fi; }
trap cleanup EXIT

cmd_up(){
  [ "$#" -eq 1 ] || refuse "usage: up HOSTNAME"
  local host="$1" key=""
  # a host name: letters, digits, '-', '_' and '.', starting with a letter or digit
  case "$host" in
    ""|[!A-Za-z0-9]*|*[!A-Za-z0-9._-]*) refuse "bad hostname" ;;
  esac
  [ "${#host}" -le 63 ] || refuse "hostname too long"
  IFS= read -r key || [ -n "$key" ] || refuse "no auth key on standard input"
  key="${key%$'\r'}"
  [ -n "$key" ] || refuse "empty auth key"
  [ "${#key}" -le 512 ] || refuse "auth key too long"
  # printable ASCII, no spaces; and not itself a file: reference
  case "$key" in
    *[![:graph:]]*) refuse "auth key must be printable ASCII without spaces" ;;
    file:*) refuse "auth key must be the key itself" ;;
  esac
  local parent
  parent="$(dirname "$SECRET_DIR")"
  [ -d "$parent" ] || mkdir -m 755 "$parent"
  [ -d "$SECRET_DIR" ] || mkdir -m 700 "$SECRET_DIR"
  chmod 700 "$SECRET_DIR"
  SECRET_FILE="$(mktemp "$SECRET_DIR/tskey.XXXXXX")"
  chmod 600 "$SECRET_FILE"
  # printf is a shell builtin: the key is not in any process's argv
  printf '%s\n' "$key" >"$SECRET_FILE"
  key=""
  tailscale up "--auth-key=file:$SECRET_FILE" "--hostname=$host" \
    --accept-routes=false </dev/null
}

cmd_down(){
  [ "$#" -eq 0 ] || refuse "usage: down"
  tailscale down </dev/null
}

[ "$#" -ge 1 ] || refuse "usage: up HOSTNAME | down"
op="$1"; shift
case "$op" in
  up) cmd_up "$@" ;;
  down) cmd_down "$@" ;;
  *) refuse "unknown operation" ;;
esac
