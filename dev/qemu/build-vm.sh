#!/usr/bin/env bash
# Build the dev VM base image: Debian 13 (trixie) cloud qcow2 → "golden" base.
#
# Why trixie: Raspberry Pi OS 13 is a port of Debian trixie — same apt repos,
# package versions, Python 3.13. A plain trixie x86_64 guest is the closest
# possible match to what runs on the Pi, minus the ARM kernel/firmware.
#
# WHY THE GOLDEN BAKE (the big pitfall): Debian's cloud images ship WITHOUT
# cloud-init (unlike Ubuntu's). Without it the CIDATA seed has nothing to
# consume it and the guest drops into the interactive first-boot wizard —
# hostname stays "localhost", no ubuntu user, no SSH. So we bake a one-time
# golden base from stock: install cloud-init + openssh-server, mask the
# first-boot wizard, clean instance state → every fresh overlay boot is then
# fully automatic (hostname, user, SSH key, packages — all from the seed).
#
# Idempotent: re-runs are fast (fetch verified, golden reused if present).
# Usage: bash dev/qemu/build-vm.sh
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

URL="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-nocloud-amd64.qcow2"
STOCK="$HERE/debian-13-nocloud-amd64.qcow2"
GOLDEN="$HERE/trixie-golden.qcow2"
SUMS_URL="https://cloud.debian.org/images/cloud/trixie/latest/SHA512SUMS"

command -v qemu-img >/dev/null || { echo "install qemu-utils (apt install qemu-utils)"; exit 1; }

# --- 1. fetch + verify the stock image -------------------------------------
if [ ! -f "$STOCK" ]; then
  echo "Downloading trixie cloud image…"
  curl -fL --retry 5 --retry-delay 3 --retry-all-errors --progress-bar -o "$STOCK.part" "$URL"
  mv "$STOCK.part" "$STOCK"
fi

if command -v sha512sum >/dev/null; then
  EXPECTED=$(curl -fsSL "$SUMS_URL" | awk '/debian-13-nocloud-amd64\.qcow2/{print $1}')
  ACTUAL=$(sha512sum "$STOCK" | awk '{print $1}')
  if [ -z "$EXPECTED" ]; then
    echo "WARNING: could not fetch upstream SHA512SUMS — skipping verification"
  elif [ "$EXPECTED" != "$ACTUAL" ]; then
    echo "Checksum mismatch — re-downloading…"
    rm -f "$STOCK"
    curl -fL --retry 3 --progress-bar -o "$STOCK.part" "$URL" && mv "$STOCK.part" "$STOCK"
    ACTUAL=$(sha512sum "$STOCK" | awk '{print $1}')
    [ "$EXPECTED" = "$ACTUAL" ] || { echo "still mismatching; aborting"; exit 1; }
  fi
fi

# --- 2. bake the golden base (one-time) ------------------------------------
if [ -f "$GOLDEN" ]; then
  echo "Golden base already present: $GOLDEN"
else
  echo "Baking golden base (installs cloud-init + openssh-server, masks first-boot wizard)…"
  GB="$HERE/.golden-build"
  rm -rf "$GB"; mkdir -p "$GB"

  # OVMF (cloud images are GPT → UEFI), same detection as start.sh
  OVMF_CODE=""
  for c in /usr/share/OVMF/OVMF_CODE.fd /usr/share/ovmf/OVMF_CODE.fd; do
    [ -f "$c" ] && { OVMF_CODE=$c; break; }
  done
  [ -n "$OVMF_CODE" ] || { echo "GPT image needs UEFI but no OVMF found (apt install ovmf)"; exit 1; }
  # fresh NVRAM vars for this throwaway build
  cp "$(dirname "$OVMF_CODE")/OVMF_VARS.fd" "$GB/OVMF_VARS.fd"

  if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then QEMU=(qemu-system-x86_64); CPU=host
  elif [ -e /dev/kvm ] && [[ " $(id -nG) " == *" kvm "* ]]; then QEMU=(sg kvm qemu-system-x86_64); CPU=host
  else QEMU=(qemu-system-x86_64); CPU=max; fi

  qemu-img create -f qcow2 -b "$STOCK" -F qcow2 "$GB/disk.qcow2" >/dev/null
  # NOTE: no seed attached — stock has no cloud-init, so the Debian first-boot
  # wizard appears on the serial console and we drive it below.
  "${QEMU[@]}" -machine q35 -cpu "$CPU" -m 4G -smp 2 \
    -drive if=pflash,format=raw,unit=0,file="$OVMF_CODE",readonly=on \
    -drive if=pflash,format=raw,unit=1,file="$GB/OVMF_VARS.fd" \
    -drive file="$GB/disk.qcow2",format=qcow2,if=virtio \
    -netdev user,id=n0 -device virtio-net-pci,netdev=n0 \
    -serial unix:"$GB/serial.sock",server=on,wait=off,mux=on \
    >"$GB/qemu.log" 2>&1 &
  QPID=$!

  python3 - "$GB" "$QPID" <<'PYEOF'
import os, socket, sys, time
gb, qpid = sys.argv[1], int(sys.argv[2])
sock = gb + "/serial.sock"

def connect():
    for _ in range(60):
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.connect(sock); s.settimeout(3); return s
        except OSError: time.sleep(1)
    raise SystemExit("serial socket never appeared")

s = connect()
def rd(t=2.5):
    b = b""; end = time.time() + t
    while time.time() < end:
        try:
            d = s.recv(65536)
            if not d: break
            b += d
        except socket.timeout: pass
    return b.decode("utf-8", "replace")

def wait_for(needle, timeout):
    end = time.time() + timeout; seen = ""
    while time.time() < end:
        c = rd(3)
        if c: seen += c
        if needle in seen: return True
    return False

# 1. Debian first-boot wizard: timezone → root password (throwaway, dev only)
wait_for("Please enter the new timezone", 420) or sys.exit("wizard: no timezone prompt")
s.sendall(b"Europe/London\r"); time.sleep(2); rd(2)
if not wait_for("root password", 60):
    # already asked for confirmation, or skipped (no tty1 wizard variant)
    pass
s.sendall(b"devvm\r"); time.sleep(1.5); rd(2)
s.sendall(b"devvm\r"); time.sleep(3); rd(3)

# 2. login as root
wait_for("login:", 90) or sys.exit("wizard: no login prompt")
s.sendall(b"root\r"); time.sleep(1); rd(1)
if not wait_for("password", 30):
    s.sendall(b"devvm\r"); time.sleep(2); rd(2)
s.sendall(b"devvm\r"); time.sleep(2); rd(2)

def run(cmd, timeout=600, marker="JB-BASE-END"):
    """Run a command; it must print JB-BASE-END when done."""
    s.sendall((cmd + " 2>&1 | tail -4; echo " + marker + "\r").encode())
    end = time.time() + timeout; seen = ""
    while time.time() < end:
        c = rd(3)
        if c: seen += c
        if marker in seen: return seen
    raise SystemExit("timeout running: " + cmd[:80])

# 3. install cloud-init + openssh-server, mask the wizard, clean state
run("DEBIAN_FRONTEND=noninteractive apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y cloud-init openssh-server && systemctl mask systemd-firstboot.service && systemctl enable ssh", timeout=900)
out = run("dpkg-query -W -f'${Package} ${Version}\\n' cloud-init openssh-server")
if "cloud-init" not in out or "openssh-server" not in out:
    raise SystemExit("install verification failed:\n" + out[-500:])

# 4. clean instance state so the golden base is pristine for fresh overlays
run("cloud-init clean --logs --seed; apt-get clean; rm -rf /tmp/* /var/tmp/*; journalctl --rotate --vacuum-size=50M 2>/dev/null; > /var/log/cloud-init.log; history -c; rm -f /root/.bash_history", timeout=120)
run("poweroff", timeout=300)

# wait for QEMU to exit (poweroff) — up to 90s
for _ in range(90):
    try:
        os.kill(qpid, 0)
    except ProcessLookupError:
        break
    time.sleep(1)
else:
    try: os.kill(qpid, 15)
    except Exception: pass
PYEOF
  # the python block above ends; wait for QEMU process to die
  wait $QPID || true

  [ -f "$GB/disk.qcow2" ] || { echo "golden build: disk missing"; exit 1; }
  qemu-img convert -O qcow2 "$GB/disk.qcow2" "$GOLDEN"
  rm -rf "$GB"
fi

echo "Base image ready:"
qemu-img info "$GOLDEN" | sed 's/^/  /'
