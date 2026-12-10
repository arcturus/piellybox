# PiellyBox

A portable Raspberry Pi 4 that turns any TV/projector + any WiFi into **your home
Jellyfin**, wherever you go. Boots straight into a kiosk UI, auto-connects to a
known network (or lets you pick one with the TV remote), connects to your home
over Tailscale, and launches Jellyfin fullscreen.

No keyboard, no mouse required. The TV's own remote drives everything over
HDMI-CEC; your phone is an optional second mouse/keyboard.

## What it does (the loop)

```
BOOT → SPLASH
  └─ scan known WiFi (auto-connect strongest)
       ├─ connected → start Tailscale → wait for home link
       │                └─ up → kiosk loads Jellyfin [OK]
       └─ none/failed → WIFI PICKER (TV-remote navigable)
                          └─ pick SSID → get password → connect → loop back

HOME/STATUS screen always reachable: big WiFi / Tailscale / Jellyfin indicators,
"re-pick network", "edit server", "diagnostics".
```

## The screens

Every state below is a real capture from the running kiosk (QEMU dev VM, 1024×768).

**Splash** — scanning for known networks on boot.
![splash](docs/screenshots/splash.png)

**WiFi picker** — no known network in range; navigate with ↑↓/OK on the TV remote
(or a paired phone). Green bars = signal, padlock = secured, `known` = saved before.
![wifi picker](docs/screenshots/wifi.png)

**Status screen** — the always-available escape hatch (Back/Home from anywhere).
Once PiellyBox holds a tailnet IP but can't reach the home node by name, the top
banner advertises the working direct URL + this device's IP as a fallback.
![status with banner](docs/screenshots/status.png)

**Error screen** — plain-language failure with the failing step named; OK retries.
Banner still up, so you can always fall back to the direct URL.
![error](docs/screenshots/error.png)

**Phone pairing** — a new network needs a passphrase: PiellyBox flips into its own
`PiellyBox-Setup` hotspot, shows a QR on the TV; the phone joins it and types the
password on its real keyboard (no assumptions about the phone's own network).
![pairing](docs/screenshots/pairing.png)

**Ready handoff** — WiFi + Tailscale + home node all green: one beat of this, then
the kiosk navigates to Jellyfin.
![ready](docs/screenshots/ready.png)

**Diagnostics** — status screen → Diagnostics: SSID, device tailnet IP, home-node
and Jellyfin reachability in four lines.
![diagnostics](docs/screenshots/diag.png)

**Phone-as-mouse remote** — open `http://<pi>:8080/remote` on any device on the
same network: drag = move (orange dot on the TV shows exactly where you point),
tap/click, scroll, plus a virtual keyboard for typing.
![remote](docs/screenshots/remote.png)

**Kiosk** — where you end up: Jellyfin fullscreen in Chromium.
![kiosk](docs/screenshots/kiosk.png)

## Password entry (no keyboard) — hotspot pairing

When a new network needs a passphrase, the Pi flips into its own access point
(`PiellyBox-Setup`). You join it with your phone, open the setup page (QR shown on
the TV), pick the target SSID from a live scan, and type the password on the
phone's real keyboard. No assumptions about the phone's own network.

## Layout

```
config/            config.example.yaml  → copied to /etc/piellybox/config.yaml
src/control_app/   FastAPI app: state machine, WiFi/Tailscale wrappers,
                   TV kiosk SPA (static/), phone-pairing endpoint, CEC bridge
services/          systemd units (control, kiosk, hostapd, dnsmasq, watchdog)
scripts/           install.sh (canonical: flash base OS, run one command),
                   build_image.sh (experimental full-SD-image builder),
                   piellybox-config (host CLI), watchdog.sh
hw/                hardware notes: power, case, HDMI-CEC enablement
docs/              usage.md — end-user guide (setup, TV remote, phone mouse,
                   troubleshooting) · architecture.md — state machine + input
                   backends · development.md — dev VM workflow
tests/             unit tests with mocked nmcli/tailscale/cecctl
```

## Quick start (dev on any Linux box)

The control app is platform-agnostic; run it here to develop the UI/state:

```bash
cd src/control_app
python3 -m venv .venv && source .venv/bin/activate
pip install fastapi uvicorn websockets pyyaml
uvicorn app:app --host 127.0.0.1 --port 8080
# open http://127.0.0.1:8080
```

On the Pi, `nmcli`/`tailscale`/`cecctl` are real; here they're mocked by the
tests and a dev shim so the UI is fully navigable.

**Day-to-day development happens against the QEMU dev VM** — it runs the full
stack (app, kiosk Chrome, phone remote, CDP) for real. The whole loop is one
command: `bash dev/dev.sh deploy`. See
[`docs/development.md`](docs/development.md) and [`dev/README.md`](dev/README.md).

## Flashing (on the Pi)

Canonical path: flash official Raspberry Pi OS 64-bit, boot once, run one command:

```bash
curl -fsSL <your-repo>/install.sh | bash
```

That's it — packages, files, venv, systemd units and HDMI-CEC are all wired by
the installer. `scripts/build_image.sh` (prebuilt full SD image) is an
**experimental convenience**, not the supported path: it needs root + `losetup`
on a real Linux build box, tracks the official image's partition layout (which
changes upstream), and saves no first-boot steps — you still set hosts + pair a
network on first boot either way. Revisit it only if we ever deploy multiple
Pis or want a zero-setup demo image.

## First-run setup

1. Boot with no known network → WiFi picker appears.
2. Pair phone via the `PiellyBox-Setup` hotspot, enter the target password.
3. On first Tailscale connect, paste your one-time **auth key** (from
   tailscale.com) on the pairing page or in `/etc/piellybox/config.yaml`.
4. Set your hosts once, over SSH:

```bash
sudo /opt/piellybox/scripts/piellybox-config set jellyfin_url http://jellyfin.<tailnet>.ts.net:8096
sudo /opt/piellybox/scripts/piellybox-config set home_node <jellyfin-node-name>
```

Done — every reboot after that is one-touch: power on, wait for Jellyfin.

**Day-to-day use** (TV remote keys, status screen, phone-as-mouse, the URL
banner, troubleshooting) → [`docs/usage.md`](docs/usage.md).
