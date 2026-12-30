#!/usr/bin/env bash
# dev.sh — PiellyBox dev-VM toolbox. One command surface for the whole loop:
#   edit on host -> ./dev.sh deploy -> verify via VNC / phone UI / CDP.
#
# Subcommands:
#   run             run the app on THIS machine with fake WiFi/Tailscale (no VM)
#   image           fetch + verify the trixie base image (first step, one-time)
#   provision       set up a fresh guest: Chrome, venv, autostart, dev config
#   start|stop      boot / stop the QEMU guest (KVM handled automatically)
#   status          VM, app, Chrome, tunnel, disk — one screen
#   sync            push host source into the guest (no restart)
#   deploy          sync + restart the guest service (app + kiosk Chrome)
#   test            pytest on host, and in the guest when the VM is up
#   pdf             regenerate docs/PiellyBox-README.pdf from README.md
#   portal-shots    recapture the captive-portal screenshots (simulated portal)
#   return-shots    recapture the back-from-Jellyfin screenshots (menu, auto-return)
#   screens-shots   recapture the main TV screens and the phone's D-pad
#   phones-shots    recapture the phone remote and paired-phones screenshots
#   tunnel [off]    manage the host 18080 -> guest 8080 phone-UI tunnel
#   logs [-n N]     tail the control-app log in the guest
#   clean           free guest disk (journal, apt/pip caches)
#   shell           open an SSH shell in the guest
#   vnc             print the VNC target (no password)
#   shot [out.png]  scrot in guest, pull to host path
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
Q="$ROOT/dev/qemu"
SSH=(ssh -i "$Q/id_ed25519" -p 2222 -o StrictHostKeyChecking=no -o ConnectTimeout=4 ubuntu@localhost)
TUN_PIDF="$ROOT/dev/.tunnel.pid"

# KVM: use the group directly, or wrap in `sg kvm` when we're not a member.
if [ "$(id -u)" = "0" ]; then RUN=(sudo);
elif [[ " $(id -nG) " == *" kvm "* ]]; then RUN=();
else RUN=(sg kvm -c); fi

run_guest() { "${SSH[@]}" "$1"; }

vm_up() { pgrep -f "qemu-system-x86_64.*piellybox" >/dev/null 2>&1; }

cmd="${1:-status}"; shift || true
case "$cmd" in
run)
  PY=python3; [ -x "$ROOT/.venv-dev/bin/python" ] && PY="$ROOT/.venv-dev/bin/python"
  echo ">> http://127.0.0.1:8080/  (TV)   http://127.0.0.1:8080/remote  (phone)"
  exec "$PY" "$ROOT/dev/run_dev.py" ;;
image)
  bash "$Q/build-vm.sh" ;;
provision)
  vm_up || { echo "VM is down — ./dev.sh start first"; exit 1; }
  bash "$0" sync   # make sure the source tree exists in the guest before venv setup
  bash "$Q/provision-vm.sh" ;;
start)
  echo ">> booting VM (VNC :0 = localhost:5900, SSH 2222)"
  cd "$Q" && "${RUN[@]}" "./start.sh" ;;
stop)
  cd "$Q" && ./start.sh stop
  pkill -f "ssh .*-p 2222 .*-L 18080" 2>/dev/null || true
  echo ">> VM stopped (tunnel killed)" ;;
status)
  printf '%-14s' "VM:";   vm_up && echo up || echo down
  if vm_up; then
    sleep 1
    st=$(run_guest 'curl -s --max-time 3 http://127.0.0.1:8080/api/state | python3 -c "import sys,json;print(json.load(sys.stdin).get(\"state\",\"?\"))" 2>/dev/null' || true)
    printf '%-14s' "app state:"; echo "${st:-not responding}"
    ch=$(run_guest 'pgrep -f "chrome-linux64/chrome --no-sandbox" | head -1' || true)
    printf '%-14s' "kiosk chrome:"; [ -n "$ch" ] && echo "up (pid $ch)" || echo down
    if curl -s --max-time 2 http://127.0.0.1:18080/api/state >/dev/null 2>&1; then
      printf '%-14s' "tunnel :18080:"; echo up
    else
      printf '%-14s' "tunnel :18080:"; echo down "   (./dev.sh tunnel)"
    fi
    run_guest 'df -h / | tail -1' | awk '{printf "%-14s %s used of %s\n","guest disk:",$5,$2}'
  fi ;;
sync)
  vm_up || { echo "VM is down — ./dev.sh start first"; exit 1; }
  echo ">> pushing source to guest ~/jellybox-deploy/piellybox"
  tar czf - --exclude='./dev/qemu' --exclude='./.venv-dev' --exclude='./shots-guest' \
      --exclude='./dist' --exclude='./.git' \
      --exclude='.pytest_cache' --exclude='__pycache__' \
      -C "$ROOT" . | "${SSH[@]}" 'mkdir -p ~/jellybox-deploy && cd ~/jellybox-deploy/piellybox 2>/dev/null || { mkdir -p ~/jellybox-deploy/piellybox; cd ~/jellybox-deploy/piellybox; } && tar xzf -'
  echo ">> synced" ;;
deploy)
  bash "$0" sync
  run_guest 'sudo systemctl restart piellybox-dev-gui.service'
  for _ in $(seq 1 20); do
    st=$(run_guest 'curl -s --max-time 2 http://127.0.0.1:8080/api/state | python3 -c "import sys,json;print(json.load(sys.stdin).get(\"state\",\"?\"))" 2>/dev/null' || true)
    [ -n "$st" ] && { echo ">> deployed, state=$st"; exit 0; }
    sleep 1
  done
  echo "!! app did not come up — ./dev.sh logs"; exit 1 ;;
test)
  echo ">> host tests"
  PY=python3; [ -x "$ROOT/.venv-dev/bin/python" ] && PY="$ROOT/.venv-dev/bin/python"
  "$PY" -c "import pytest" 2>/dev/null || {
    echo "pytest missing: $PY -m pip install -r src/control_app/requirements-dev.txt"; exit 1; }
  (cd "$ROOT" && "$PY" -m pytest tests/ -q)
  vm_up || { echo "(VM down — skipping guest tests)"; exit 0; }
  echo ">> guest tests"
  run_guest 'cd ~/jellybox-deploy/piellybox && .venv/bin/python -m pytest tests/ -q' ;;
pdf)
  PY=python3; [ -x "$ROOT/.venv-dev/bin/python" ] && PY="$ROOT/.venv-dev/bin/python"
  "$PY" "$ROOT/dev/build_pdf.py" "$@" ;;
portal-shots)
  PY=python3; [ -x "$ROOT/.venv-dev/bin/python" ] && PY="$ROOT/.venv-dev/bin/python"
  "$PY" "$ROOT/dev/portal_shots.py" "$@" ;;
return-shots)
  PY=python3; [ -x "$ROOT/.venv-dev/bin/python" ] && PY="$ROOT/.venv-dev/bin/python"
  "$PY" "$ROOT/dev/return_shots.py" "$@" ;;
screens-shots)
  PY=python3; [ -x "$ROOT/.venv-dev/bin/python" ] && PY="$ROOT/.venv-dev/bin/python"
  "$PY" "$ROOT/dev/screens_shots.py" "$@" ;;
phones-shots)
  PY=python3; [ -x "$ROOT/.venv-dev/bin/python" ] && PY="$ROOT/.venv-dev/bin/python"
  "$PY" "$ROOT/dev/phones_shots.py" "$@" ;;
tunnel)
  if [ "${1:-on}" = "off" ]; then
    pkill -f "ssh .*-p 2222 .*-L 18080" 2>/dev/null && echo ">> tunnel stopped" || echo "(no tunnel running)"
    rm -f "$TUN_PIDF"; exit 0
  fi
  if curl -s --max-time 2 http://127.0.0.1:18080/api/state >/dev/null 2>&1; then
    echo ">> tunnel already up (http://127.0.0.1:18080/remote?base=http://127.0.0.1:18080)"; exit 0
  fi
  vm_up || { echo "VM is down — ./dev.sh start first"; exit 1; }
  nohup ssh -i "$Q/id_ed25519" -p 2222 -o StrictHostKeyChecking=no \
      -o ExitOnForwardFailure=yes -N -L 18080:127.0.0.1:8080 ubuntu@localhost \
      >/dev/null 2>&1 &
  echo $! > "$TUN_PIDF"
  for _ in $(seq 1 10); do
    curl -s --max-time 2 http://127.0.0.1:18080/api/state >/dev/null 2>&1 && {
      echo ">> tunnel up: http://127.0.0.1:18080/remote?base=http://127.0.0.1:18080"; exit 0; }
    sleep 1
  done
  echo "!! tunnel failed to come up (check VM is booted)"; exit 1 ;;
logs)
  n=40; [ "${1:-}" = "-n" ] && n="${2:-40}"
  run_guest "tail -n $n /tmp/jb-app.log" ;;
clean)
  echo ">> freeing guest disk"
  run_guest 'sudo journalctl --vacuum-size=50M >/dev/null 2>&1; sudo apt-get clean; pip cache purge >/dev/null 2>&1 || true; rm -rf ~/.cache/pip'
  run_guest 'df -h / | tail -1' | awk '{printf ">> guest disk: %s used of %s\n",$5,$2}' ;;
shell)
  exec "${SSH[@]}" ;;
vnc)
  echo ">> VNC :0 -> connect to localhost:5900 (no password)"
  command -v vncviewer >/dev/null && vncviewer localhost:5900 & ;;
shot)
  out="${1:-$ROOT/shots-guest/last.png}"
  run_guest 'DISPLAY=:0 scrot -o /tmp/jb-shot.png'
  scp -i "$Q/id_ed25519" -P 2222 -o StrictHostKeyChecking=no \
      ubuntu@localhost:/tmp/jb-shot.png "$out" >/dev/null
  echo ">> shot saved: $out" ;;
*)
  grep '^#   ' "$0" | sed 's/^#   /  /'
  exit 1 ;;
esac
