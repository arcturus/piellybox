# Dev VM (QEMU) — test the control app and UI without the Pi

An x86_64 Debian 13 (trixie) guest runs the control app (`dev/run_dev.py`, with
fake WiFi/Tailscale by default), the SPA, kiosk Chrome and the phone remote.
The physical bits (HDMI-CEC hardware, video decode) and the Pi install itself
(`scripts/install.sh`, the production `piellybox-*` units) stay on the Pi.

No VM needed for quick UI work: `bash dev/dev.sh run` (or
`python dev/run_dev.py`) runs the app on this machine with fake WiFi/Tailscale
on `http://127.0.0.1:8080/`.

## What it tests

| Layer | In VM? | Notes |
|---|---|---|
| Control app + SPA + state machine | ✅ | same code as the Pi, started by `dev/run_dev.py` (not the production units) |
| nmcli / NetworkManager client mode | ⚠️ | faked by default (`PIELLYBOX_FAKE_WIFI=1`); real only with the fake off and a USB WiFi dongle passed through or a `mac80211_hwsim` virtual radio |
| Tailscale → real home node | ⚠️ | faked by default (`PIELLYBOX_FAKE_TAILSCALE=1`); tailscale is installed by provisioning, so the guest can join your tailnet with the fake off |
| hostapd AP mode | ⚠️ | faked by default; needs an AP-capable adapter (hwsim or dongle). The Pi's hotspot units and their generated config (`apconf.py up`) are not run here |
| Captive portal | ✅ (simulated) | `PIELLYBOX_FAKE_PORTAL` (default `Hotel_Guest`) puts a fake open network behind a sign-in page served at `/dev/portal`; the real HTTP probe and real portal pages are not exercised |
| Chrome kiosk + CDP / xdotool injection | ✅ | Chrome-for-testing, X11 on virtual display, watch via VNC |
| CEC pipeline | ✅ (simulated) | `dev/fake-cec.py` emits legacy `0x46`-style key lines (not the real cec-client format); pump→parse→inject path runs end-to-end |
| `install.sh`, production systemd units, bare-X kiosk session (`kiosk-session.sh`), flashable image / first boot | ❌ | Pi only — and not yet verified on hardware |
| HDMI-CEC hardware, video decode | ❌ | Pi only |

## One-time setup (needs your sudo — I can't run these from here)

```bash
sudo apt install qemu-system-x86 qemu-utils ovmf
sudo usermod -aG kvm $USER     # KVM acceleration; log out/in afterwards
```

(`bash dev/dev.sh image` downloads the Debian trixie cloud image to
`dev/qemu/debian-13-nocloud-amd64.qcow2` and bakes `dev/qemu/trixie-golden.qcow2`
from it. The seed ISO builder `dev/qemu/mkseed.py` needs `pip install pycdlib`.)

## Run

```bash
cd ~/playground/piellybox
bash dev/dev.sh image      # first time only: fetch + bake the base image
bash dev/dev.sh start      # boots VM in the foreground: VNC localhost:5900, SSH port 2222
bash dev/dev.sh provision  # other terminal, first time only: Chrome, tailscale, venv, autostart
bash dev/dev.sh tunnel     # phone UI on http://127.0.0.1:18080
```

**`dev/dev.sh` is the dev toolbox** — `status`, `deploy` (sync + restart),
`test`, `logs`, `shot`, `clean`, … Full walkthrough of the day-to-day loop,
verification techniques, and gotchas: **[`docs/development.md`](../docs/development.md)**.

cloud-init (seed ISO built by `mkseed.py`) installs NetworkManager, hostapd,
dnsmasq-base, xdotool, cec-utils, openbox + a virtual X session. Provisioning
(`dev/qemu/provision-vm.sh`), not cloud-init, installs Chrome-for-testing,
tailscale, the venv and the autostart service.
The base image stays pristine — all changes go to a qcow2 overlay; delete
`dev/qemu/piellybox-dev.qcow2` to reset the guest.

## Install PiellyBox inside the VM

Done by `bash dev/dev.sh provision`: source lives at
`~/jellybox-deploy/piellybox/` with its own `.venv`, and a systemd service
(`piellybox-dev-gui.service`) starts `dev/run_dev.py` + kiosk Chrome at boot. To
push new code, use `bash dev/dev.sh deploy` from the host — no manual install
needed. This is a dev setup: it does not run `scripts/install.sh` or the
production units, so it says nothing about the Pi install.

## Test the CEC pipeline without a TV

`CECBackend` takes its command as an argument (default `cec-client`). Point it
at the shim — this exercises the pump and parser the TV remote uses (the shim
emits legacy `0x46`-style lines, not the real cec-client `key pressed: up (1)`
format, which is covered by the unit tests):

```bash
# guest, inside ~/jellybox-deploy/piellybox/src/control_app (with venv active):
python3 - <<'EOF'
import time, input_bridge
b = input_bridge.CECBackend(cec_cmd=("python3", "../../dev/fake-cec.py", "--loop"))
b.start(lambda ev: print("KEY:", ev.key, ev.pressed))
time.sleep(10)   # watch keys stream in; Ctrl-C to stop
EOF
```

You should see `KEY: up True`, `KEY: down True`, … streaming. One-shot variant in another
terminal: `python3 dev/fake-cec.py up down select`.

## Test the captive-portal flow

`dev/run_dev.py` simulates a hotel-style network (in the VM and with
`bash dev/dev.sh run`):

- `PIELLYBOX_FAKE_PORTAL` — SSIDs behind the portal (default `Hotel_Guest`,
  `""` = none).
- `GET /dev/portal` — the sign-in page; its form posts `room` and `terms=yes`
  to `POST /dev/portal/accept`.
- `POST /dev/portal/expire` — the session runs out.

In short, in the VM (TV on VNC `localhost:5900`, tunnel up): pick
**Hotel_Guest** in the WiFi picker → the TV shows "This WiFi needs sign-in" →
open `http://127.0.0.1:18080/remote?base=http://127.0.0.1:18080`, tap *Show
sign-in page on TV*, fill the form in with the touchpad and keyboard → the TV
returns to the status screen by itself. Then
`curl -X POST http://127.0.0.1:18080/dev/portal/expire` brings the portal
back. Opening the page on the TV needs a Chromium with
`--remote-debugging-port=9222` (the VM's kiosk Chrome has it; on a bare host
start one yourself).

Step-by-step, the bare-host variant, a curl-only variant and the timings:
[`docs/development.md`](../docs/development.md#captive-portal-simulated).

## Test real WiFi in the VM

The dev app fakes WiFi by default; run it with `PIELLYBOX_FAKE_WIFI=0` to use
the real `nmcli` path.

Option A — USB dongle passthrough (best, exercises real radio + AP mode):
```bash
lsusb                                   # find your dongle's vendor/product
VENDOR=1d6f PRODUCT=012d dev/qemu/start.sh   # pass it to the guest
# guest: nmcli device wifi list  → should scan; hostapd on the same adapter works
```

Option B — virtual radio (no hardware, good for scan/AP logic):
```bash
# guest:
sudo modprobe mac80211_hwsim numif=2    # two virtual radios
sudo ip link set wlan0 up               # one as client…
# …and run hostapd on wlan1 as the AP. There is no static hostapd.conf any
# more: the config is generated from config.yaml. With `setup_ap.interface:
# wlan1` in the config dir's config.yaml, print it with
#   PIELLYBOX_CONFIG_DIR=<dir> .venv/bin/python src/control_app/apconf.py print
# (prints the hostapd config, then the dnsmasq config).
```

## Tailscale in the VM

```bash
# guest:
sudo tailscale up --auth-key=tskey-auth-...   # your real key, or a throwaway node
tailscale status                              # should show your home nodes
```
With the dev app started with `PIELLYBOX_FAKE_TAILSCALE=0`, this exercises the
real `TailscaleManager` code path (status JSON parsing, home-node detection)
against a live tailnet — no Pi needed. With the default fake it is not used.

## What still needs the Pi

1. HDMI-CEC: real TV remote → key names can differ per brand and the mapping
   is not yet verified on hardware; watch `cec-client -d 8` and extend
   `CEC_NAME_MAP`.
2. Power-on video decode (Jellyfin playback performance).
3. wlan0 client↔AP mode switching on the Pi 4's WiFi chip — the VM's adapter
   may behave differently.
4. `scripts/install.sh`, the production systemd units (including the bare
   Xorg + Chromium kiosk session), the flashable image's first boot and the
   real pairing hotspot — none of them run in the dev VM, and none has been
   verified on real hardware yet.
