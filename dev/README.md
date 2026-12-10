# Dev VM (QEMU) — test almost everything without the Pi

An x86_64 Ubuntu 24.04 guest runs the *entire* software stack for real. Only
the physical bits (HDMI-CEC hardware, video decode) stay on the Pi.

## What it tests

| Layer | In VM? | Notes |
|---|---|---|
| Control app + SPA + state machine | ✅ | runs identically to the Pi |
| nmcli / NetworkManager client mode | ✅* | `*` with a USB WiFi dongle passed through, or `mac80211_hwsim` virtual radio for scan/AP logic |
| Tailscale → real home node | ✅ | userspace daemon; VM actually joins your tailnet |
| hostapd AP mode | ⚠️ | needs an AP-capable adapter (hwsim or dongle) |
| Chromium kiosk + xdotool injection | ✅ | X11 on virtual display, watch via VNC |
| CEC pipeline | ✅ (simulated) | `dev/fake-cec.py` emits the exact cec-client lines; parse→inject path runs end-to-end |
| HDMI-CEC hardware, video decode | ❌ | Pi only |

## One-time setup (needs your sudo — I can't run these from here)

```bash
sudo apt install qemu-system-x86 qemu-utils
sudo usermod -aG kvm $USER     # KVM acceleration; log out/in afterwards
```

(The base cloud image is already downloaded to `dev/q/ubuntu-generic-cloud.img`.)

## Run

```bash
cd ~/playground/piellybox
bash dev/dev.sh start      # boots VM: VNC localhost:5900, SSH port 2222
bash dev/dev.sh tunnel     # phone UI on http://127.0.0.1:18080
```

**`dev/dev.sh` is the dev toolbox** — `status`, `deploy` (sync + restart),
`test`, `logs`, `shot`, `clean`, … Full walkthrough of the day-to-day loop,
verification techniques, and gotchas: **[`docs/development.md`](../docs/development.md)**.

cloud-init (built into the seed ISO by `mkseed.py`) installs NetworkManager,
hostapd, dnsmasq, tailscale, xdotool, chromium, openbox + a virtual X session.
The base image stays pristine — all changes go to a qcow2 overlay; delete
`piellybox-dev.qcow2` to reset the guest.

## Install PiellyBox inside the VM

Already done in the existing image: source lives at
`~/jellybox-deploy/piellybox/` with its own `.venv`, and a systemd service
(`piellybox-dev-gui.service`) starts app + kiosk Chrome at boot. To push new
code, use `bash dev/dev.sh deploy` from the host — no manual install needed.

## Test the CEC pipeline without a TV

`CECBackend` takes its command as an argument (default `cec-client`). Point it
at the shim — this exercises the *exact* parse→inject path the TV remote uses:

```bash
# guest, inside ~/piellybox/src/control_app (with venv active):
python3 - <<'EOF'
import time, input_bridge
b = input_bridge.CECBackend(cec_cmd=("python3", "../../dev/fake-cec.py", "--loop"))
b.start(lambda ev: print("KEY:", ev.key, ev.pressed))
time.sleep(10)   # watch keys stream in; Ctrl-C to stop
EOF
```

You should see `KEY: up`, `KEY: down`, … streaming. One-shot variant in another
terminal: `python3 dev/fake-cec.py up down select`.

## Test real WiFi in the VM

Option A — USB dongle passthrough (best, exercises real radio + AP mode):
```bash
lsusb                                   # find your dongle's vendor/product
VENDOR=1d6f PRODUCT=012d ./start.sh     # pass it to the guest
# guest: nmcli device wifi list  → should scan; hostapd on the same adapter works
```

Option B — virtual radio (no hardware, good for scan/AP logic):
```bash
# guest:
sudo modprobe mac80211_hwsim numif=2    # two virtual radios
sudo ifconfig wlan0 up                  # one as client…
sudo /usr/lib/mac80211-hwsim/hostapd.sh -i wlan1   # …one as AP (PiellyBox-Setup)
```

## Tailscale in the VM

```bash
# guest:
sudo tailscale up --auth-key=tskey-auth-...   # your real key, or a throwaway node
tailscale status                              # should show your home nodes
```
This validates the exact `TailscaleManager` code path (status JSON parsing,
home-node detection) against a live tailnet — no Pi needed.

## What still needs the Pi

1. HDMI-CEC: real TV remote → cec-client line format can differ per brand;
   verify codes with `cec-client -s` and extend `CEC_KEY_MAP`.
2. Power-on video decode (Jellyfin playback performance).
3. wlan0 client↔AP mode switching on the specific Pi 4 WiFi chip (RTL8821CU /
   BCM4345) — the VM's adapter may behave differently.
