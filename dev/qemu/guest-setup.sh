#!/usr/bin/env bash
# Run INSIDE the dev VM (after `scp -r ~/playground/piellybox ubuntu@localhost:~/`).
# Installs PiellyBox exactly like the Pi installer, then runs the full test battery.
set -uo pipefail
cd ~

echo "=== 1. wait for cloud-init to finish ==="
for i in $(seq 1 60); do
  if sudo cloud-init status --wait >/dev/null 2>&1; then break; fi
  echo "  cloud-init still running…"; sleep 10
done
sudo cloud-init status

echo "=== 2. base state ==="
systemctl is-active NetworkManager piellybox-x piellybox-wm tailscaled 2>&1
nmcli -t -f DEVICE,TYPE,STATE device 2>/dev/null || echo "(nmcli: no devices yet)"

echo "=== 3. install PiellyBox (same installer as the Pi) ==="
[ -d ~/piellybox ] || { echo "ERROR: copy the project first:"; echo "  scp -r -i id_ed25519 -P 2222 ~/playground/piellybox ubuntu@localhost:~/"; exit 1; }
( cd ~/piellybox && sudo scripts/install.sh )

echo "=== 4. unit tests inside the guest ==="
cd ~/piellybox/src/control_app
sudo /opt/piellybox/venv/bin/python -m pytest ~/piellybox/tests -q 2>&1 | tail -3 || \
  python3 -m pytest ~/piellybox/tests -q 2>&1 | tail -3

echo "=== 5. control app smoke test (guest) ==="
export PIELLYBOX_CONFIG_DIR=/tmp/jbtest; mkdir -p $PIELLYBOX_CONFIG_DIR
sudo /opt/piellybox/venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8099 >/tmp/jb.log 2>&1 &
APP_PID=$!
sleep 5
echo "GET /api/config:"; curl -s http://127.0.0.1:8099/api/config | head -c 300; echo
echo "GET / :"; curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8099/
kill $APP_PID 2>/dev/null

echo "=== 6. fake-CEC end-to-end (guest) ==="
cd ~/piellybox
sudo -u ubuntu DISPLAY=:0 PYTHONPATH=src/control_app /opt/piellybox/venv/bin/python - <<'EOF'
import time, input_bridge
events = []
b = input_bridge.CECBackend(cec_cmd=("python3", "dev/fake-cec.py", "up", "down", "select"))
b.start(lambda ev: events.append(ev))
for _ in range(50):
    if len(events) >= 3: break
    time.sleep(0.2)
b.stop()
print("events:", [(e.key, e.pressed) for e in events])
assert [e.key for e in events] == ["up","down","select"]
print("FAKE-CEC E2E OK")
EOF

echo "=== 7. Tailscale (needs your auth key — interactive) ==="
sudo tailscale status 2>&1 | head -3 || echo "(tailscaled not up yet)"
echo
echo "ALL DONE. Next: set your Tailscale auth key + jellyfin_url in /etc/piellybox/config.yaml,"
echo "then test the kiosk UI via VNC (localhost:5900)."
