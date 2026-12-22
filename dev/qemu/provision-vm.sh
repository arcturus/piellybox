#!/usr/bin/env bash
# Provision a freshly booted trixie guest into a working PiellyBox dev env:
# Chrome-for-testing, project venv (pinned deps), autostart service, dev config.
#
# Run from the HOST once the VM is up and SSH answers:
#   bash dev/qemu/provision-vm.sh
# Idempotent — safe to re-run after an image rebuild.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SSH=(ssh -i "$HERE/id_ed25519" -p 2222 -o StrictHostKeyChecking=no ubuntu@localhost)

CHROME_VER=159.0.8141.0
CHROME_URL="https://storage.googleapis.com/chrome-for-testing-public/$CHROME_VER/linux64/chrome-linux64.zip"

echo "=== 1. wait for cloud-init ==="
# NB: `cloud-init status --wait` exits 2 even on success in 25.x — poll the text instead.
for _ in $(seq 1 60); do
  if "${SSH[@]}" 'cloud-init status 2>/dev/null | grep -q "^status: done"'; then break; fi
  echo "  cloud-init still running…"; sleep 10
done
"${SSH[@]}" 'cloud-init status' || true   # rc is nonzero even on success in 25.x

echo "=== 2. Chrome-for-testing $CHROME_VER (guest) ==="
"${SSH[@]}" bash -s <<EOF
set -e
export DEBIAN_FRONTEND=noninteractive
# Chrome-for-testing isn't in Debian repos — install its shared-lib deps explicitly
sudo apt-get update -qq
sudo apt-get install -y -qq \\
  libnss3 libnspr4 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64 \\
  libdrm2 libgbm1 libasound2t64 libxcomposite1 libxdamage1 libxrandr2 \\
  libxkbcommon0 libpango-1.0-0 libcairo2 libatspi2.0-0t64 libxshmfence1
[ -x \$HOME/chrome-linux64/chrome ] || {
  cd \$HOME
  curl -fsSL --progress-bar -o chrome.zip "$CHROME_URL"
  unzip -q -o chrome.zip && rm chrome.zip
}
\$HOME/chrome-linux64/chrome --version
EOF

echo "=== 2b. tailscale (Tailscale apt repo — not in Debian proper) ==="
"${SSH[@]}" bash -s <<'EOF'
set -e
export DEBIAN_FRONTEND=noninteractive
if command -v tailscale >/dev/null; then
  tailscale version | head -1
else
  curl -fsSL https://pkgs.tailscale.com/stable/debian/trixie.noarmor.gpg \
    | sudo tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null
  echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/debian trixie main" \
    | sudo tee /etc/apt/sources.list.d/tailscale.list >/dev/null
  sudo apt-get update -qq
  sudo apt-get install -y -qq tailscale
  tailscale version | head -1
fi
EOF

echo "=== 3. project venv (pinned deps, guest) ==="
"${SSH[@]}" bash -s <<'EOF'
set -e
cd $HOME/jellybox-deploy/piellybox || { echo "source not deployed — run: bash dev/dev.sh sync"; exit 1; }
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install --quiet --upgrade pip
# the same pins as CI (requirements.txt + constraints.txt + pytest)
.venv/bin/pip install --quiet -r src/control_app/requirements-dev.txt
.venv/bin/python -m pytest tests/ -q | tail -1
EOF

echo "=== 4. autostart service (guest) ==="
"${SSH[@]}" bash -s <<'EOF'
set -e
cat > $HOME/jb-start-all.sh <<'SCRIPT'
#!/bin/bash
# PiellyBox dev guest: start control app + kiosk Chrome in the right order.
set -u
export LD_LIBRARY_PATH=$HOME/local-libs/usr/lib/x86_64-linux-gnu
export DISPLAY=:0
cd $HOME/jellybox-deploy/piellybox

pkill -9 -f "chrome-linux64" 2>/dev/null
pkill -9 -f "run_dev" 2>/dev/null
sleep 1

# app first — Chrome needs it listening before the kiosk URL loads
(setsid nohup .venv/bin/python dev/run_dev.py > /tmp/jb-app.log 2>&1 &)
for i in $(seq 1 30); do
  curl -sf http://127.0.0.1:8080/api/state >/dev/null 2>&1 && break
  sleep 0.5
done

rm -f ~/.config/google-chrome-for-testing/Singleton* 2>/dev/null
(setsid nohup $HOME/chrome-linux64/chrome --no-sandbox --kiosk \
  --app=http://127.0.0.1:8080 --remote-debugging-port=9222 \
  --window-position=0,0 > /tmp/jb-chrome.log 2>&1 &)
sleep 3
echo "app: $(curl -s http://127.0.0.1:8080/api/state | head -c 40)"
pgrep -f "chrome-linux64/chrome --no-sandbox" >/dev/null && echo "chrome: UP" || echo "chrome: DOWN"
SCRIPT
chmod +x $HOME/jb-start-all.sh

cat > /tmp/piellybox-dev-gui.service <<'UNIT'
[Unit]
Description=PiellyBox dev GUI (control app + kiosk Chrome)
After=network.target piellybox-x.service piellybox-wm.service
Wants=piellybox-x.service piellybox-wm.service
[Service]
Type=oneshot
RemainAfterExit=yes
Environment=HOME=/home/ubuntu USER=ubuntu LOGNAME=ubuntu
ExecStart=/home/ubuntu/jb-start-all.sh
Restart=on-failure
[Install]
WantedBy=multi-user.target
UNIT
sudo cp /tmp/piellybox-dev-gui.service /etc/systemd/system/piellybox-dev-gui.service
rm -f /tmp/piellybox-dev-gui.service
sudo systemctl daemon-reload
sudo systemctl enable piellybox-dev-gui.service
EOF

echo "=== 5. dev config (host → guest) ==="
if [ -f "$HERE/.provision-config.yaml" ]; then
  "${SSH[@]}" 'mkdir -p ~/.piellybox-dev'
  scp -i "$HERE/id_ed25519" -P 2222 -o StrictHostKeyChecking=no \
    "$HERE/.provision-config.yaml" ubuntu@localhost:~/.piellybox-dev/config.yaml
  "${SSH[@]}" 'chmod 600 ~/.piellybox-dev/config.yaml && echo "config restored"'
else
  echo "  (no $HERE/.provision-config.yaml — fresh install; edit config on the guest)"
fi

echo "=== 6. start GUI stack ==="
"${SSH[@]}" 'sudo systemctl restart piellybox-dev-gui.service'
sleep 5
"${SSH[@]}" 'curl -s http://127.0.0.1:8080/api/state | head -c 60; echo
pgrep -f "chrome-linux64/chrome --no-sandbox" >/dev/null && echo "chrome: UP" || echo "chrome: DOWN"'

echo "PROVISION DONE — verify with: bash dev/dev.sh status"
