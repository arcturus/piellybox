#!/usr/bin/env bash
# Launch the PiellyBox dev VM (Debian 13 trixie cloud image + cloud-init seed).
# Trixie = same base as Raspberry Pi OS 13, so the guest matches the Pi.
#
# Prereqs (one-time, needs your sudo):
#   sudo apt install qemu-system-x86 qemu-utils ovmf
#   sudo usermod -aG kvm $USER     # then log out/in for KVM acceleration
#
# Usage:
#   ./start.sh            start the VM (VNC :0, SSH port 2222)
#   ./start.sh stop       shut it down
#
# First time? Run `bash dev/qemu/build-vm.sh` to fetch the trixie base image.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Golden base: stock Debian 13 trixie nocloud + cloud-init + openssh-server,
# first-boot wizard masked, root partition pre-grown to 8G. Built once from the
# stock image (see build-vm.sh); stock stays as debian-13-nocloud-amd64.qcow2.
BASE="$HERE/trixie-golden.qcow2"
DISK="$HERE/piellybox-dev.qcow2"
SEED="$HERE/seed.iso"
PUBKEY="$HERE/id_ed25519.pub"
VNC=0            # VNC display :0  →  connect to localhost:5900
SSH_PORT=2222    # host port forwarded to guest:22

if [ "${1:-}" = "stop" ]; then
  pkill -f "qemu-system-x86_64.*piellybox-dev.qcow2" && echo "stopped" || echo "not running"
  exit 0
fi

[ -f "$BASE" ] || { echo "missing base image: $BASE — run: bash dev/qemu/build-vm.sh"; exit 1; }
command -v qemu-system-x86_64 >/dev/null || { echo "install qemu-system-x86 + qemu-utils"; exit 1; }

# host keypair for SSH into the guest
[ -f "$PUBKEY" ] || ssh-keygen -t ed25519 -N "" -f "$HERE/id_ed25519" -q

# bake pubkey into cloud-init user-data, then build the seed iso
sed -e "s|__PIELLYBOX_SSH_PUBKEY__|[ $(cat "$PUBKEY") ]|" \
    "$HERE/user-data" > "$HERE/.user-data.built"
python3 - "$HERE" <<'PY'
import sys, pathlib
sys.path.insert(0, sys.argv[1])
from mkseed import build
d = pathlib.Path(sys.argv[1])
build(d / "seed.iso", {
    "user-data": (d / ".user-data.built").read_bytes(),
    "meta-data": (d / "meta-data").read_bytes(),
})
PY

# qcow2 overlay so the base image stays read-only between runs.
# The golden base is already 8G with a grown ext4 root — no resize needed.
if [ ! -f "$DISK" ]; then
  qemu-img create -f qcow2 -b "$BASE" -F qcow2 "$DISK" >/dev/null
fi

# UEFI vs legacy: cloud images are GPT (no MBR 0x55AA signature) and need OVMF.
BASE_FMT=$(qemu-img info --output=json "$BASE" | python3 -c "import json,sys; print(json.load(sys.stdin)['format'])")
UEFI_DRIVES=()
if [ "$BASE_FMT" = "raw" ] && [ "$(dd if="$BASE" bs=1 skip=510 count=2 2>/dev/null | xxd -p)" = "55aa" ]; then
  echo "Boot mode: legacy BIOS (MBR image)"
else
  OVMF_CODE=""
  for c in /usr/share/OVMF/OVMF_CODE.fd /usr/share/ovmf/OVMF_CODE.fd; do
    [ -f "$c" ] && { OVMF_CODE=$c; break; }
  done
  [ -n "$OVMF_CODE" ] || { echo "GPT image needs UEFI but no OVMF found (apt install ovmf)"; exit 1; }
  if [ ! -f "$HERE/OVMF_VARS.fd" ]; then
    cp "$(dirname "$OVMF_CODE")/OVMF_VARS.fd" "$HERE/OVMF_VARS.fd"
  fi
  UEFI_DRIVES=(-drive "if=pflash,format=raw,unit=0,file=$OVMF_CODE,readonly=on" \
               -drive "if=pflash,format=raw,unit=1,file=$HERE/OVMF_VARS.fd")
  echo "Boot mode: UEFI (OVMF)"
fi

EXTRA=()
# Optional: pass through a USB WiFi dongle for real WiFi testing.
# Usage: VENDOR=1d6f PRODUCT=012d ./start.sh   (lsusb to find yours)
if [ -n "${VENDOR:-}" ] && [ -n "${PRODUCT:-}" ]; then
  EXTRA+=(-device "usb-host,vendorid=$VENDOR,productid=$PRODUCT")
  echo "USB passthrough: $VENDOR:$PRODUCT"
fi

# KVM if available (user must be in group kvm), else TCG emulation (slow)
QEMU=(qemu-system-x86_64)
if [ -r /dev/kvm ] && [ -w /dev/kvm ]; then
  ACCEL=kvm; CPU=host; echo "KVM acceleration: on"
elif [ -e /dev/kvm ] && [[ " $(id -nG) " == *" kvm "* ]]; then
  ACCEL=kvm; CPU=host; QEMU=(sg kvm qemu-system-x86_64)
  echo "KVM acceleration: on (via sg kvm)"
else
  ACCEL=tcg; CPU=max; echo "WARNING: /dev/kvm not accessible — falling back to TCG (much slower)"
fi

echo "Starting VM — VNC localhost:5900, SSH port $SSH_PORT"
rm -f "$HERE/serial.sock"
echo "  ssh -i $HERE/id_ed25519 -p $SSH_PORT ubuntu@localhost"
echo "  serial console (if stuck): socat -,raw,echo=0 $HERE/serial.sock"
exec "${QEMU[@]}" \
  -machine "q35,accel=$ACCEL" \
  ${UEFI_DRIVES[@]+"${UEFI_DRIVES[@]}"} \
  -cpu "$CPU" \
  -m 4G \
  -smp 2 \
  -drive file="$DISK",format=qcow2,if=virtio \
  -cdrom "$SEED" \
  -netdev "user,id=n0,hostfwd=tcp:127.0.0.1:$SSH_PORT-:22,hostfwd=tcp:127.0.0.1:8080-:8080" \
  -device virtio-net-pci,netdev=n0 \
  -vnc ":$VNC" \
  -serial "unix:$HERE/serial.sock,server=on,wait=off,mux=on" \
  -qmp "unix:$HERE/qmp.sock,server=on,wait=off" \
  ${EXTRA[@]+"${EXTRA[@]}"}
