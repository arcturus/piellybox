# PiellyBox

A portable Raspberry Pi 4 that turns any TV/projector + any WiFi into **your home
Jellyfin**, wherever you go. Boots straight into a kiosk UI, auto-connects to a
known network (or lets you pick one with the TV remote), connects to your home
over Tailscale, and launches Jellyfin fullscreen.

No keyboard, no mouse required. The TV's own remote drives the PiellyBox
screens over HDMI-CEC (the key mapping is not yet verified on a real TV — see
[`hw/cec.md`](hw/cec.md)); your phone is a second mouse/keyboard.

## What it does (the loop)

```
BOOT → SPLASH
  └─ scan known WiFi (auto-connect strongest)
       ├─ connected → start Tailscale → wait for home link
       │                └─ up → kiosk loads Jellyfin [OK]
       └─ none/failed → WIFI PICKER (TV-remote navigable)
                          └─ pick SSID → known/open: connect directly
                                         new + secured: password via phone
                                         → connect → loop back

STATUS screen while the home link comes up: big WiFi / Tailscale / Jellyfin
indicators, "re-pick network", "edit server", "diagnostics".
```

## The screens

Every state below is a real capture from the running kiosk (QEMU dev VM, 1024×768).

**Splash** — scanning for known networks on boot.
![splash](docs/screenshots/splash.png)

**WiFi picker** — no known network in range; navigate with ↑↓/OK on the TV remote
(or tap a row with the phone remote). Green bars = signal, padlock = secured,
`known` = saved before.
![wifi picker](docs/screenshots/wifi.png)

**Status screen** — shown while WiFi is up and the Tailscale/Jellyfin link is
still coming up. Once PiellyBox holds a tailnet IP, the top banner shows the
configured Jellyfin URL + this device's tailnet IP until the handoff to Jellyfin.
(There is no way back to this screen from inside Jellyfin yet.)
![status with banner](docs/screenshots/status.png)

**Error screen** — shown after 60 s stuck, with the failing step named; OK retries.
It stays until the failing step recovers or you retry. The banner stays up as
long as the box holds a tailnet IP.
![error](docs/screenshots/error.png)

**Phone pairing** — a new secured network needs a passphrase: PiellyBox flips into
its own `PiellyBox-Setup` hotspot (WPA2; its password is shown on the TV) and shows
a QR on the TV; the phone joins it and types the target network's password on its
real keyboard (no assumptions about the phone's own network).
![pairing](docs/screenshots/pairing.png)

**Ready handoff** — WiFi + Tailscale + home node all green: one beat of this, then
the kiosk navigates to Jellyfin.
![ready](docs/screenshots/ready.png)

**Diagnostics** — status screen → Diagnostics: SSID, Tailscale up, device tailnet
IP, home-node and Jellyfin reachability in five lines.
![diagnostics](docs/screenshots/diag.png)

**Phone-as-mouse remote** — open `http://<pi-ip>:8080/remote` on any device on the
same network: drag = move (orange dot on the TV shows exactly where you point),
tap/click, scroll, plus a virtual keyboard for typing. The control app listens on
`0.0.0.0:8080` and its API has **no authentication** — anyone on the same network
can drive the box.
![remote](docs/screenshots/remote.png)

**Kiosk** — where you end up: Jellyfin fullscreen in Chromium.
![kiosk](docs/screenshots/kiosk.png)

## Password entry (no keyboard) — hotspot pairing

When a new secured network needs a passphrase, the Pi flips into its own WPA2
access point (`PiellyBox-Setup`, passphrase `piellyboxsetup` by default, shown on
the TV). You join it with your phone, open the setup page (QR shown on the TV, or
`http://192.168.4.1:8080/pair`), pick the target SSID from the scan taken just
before the hotspot came up, and type the password on the phone's real keyboard.
The box then drops the hotspot and the result appears on the TV. No assumptions
about the phone's own network. (An unknown *open* network picked on the TV
connects directly, no pairing.)

## Layout

```
config/            config.example.yaml  → copied to /etc/piellybox/config.yaml
src/control_app/   FastAPI app: state machine, WiFi/Tailscale wrappers,
                   TV kiosk SPA (static/), phone-pairing endpoint, CEC bridge
services/          systemd units (control, kiosk, hostapd, dnsmasq, watchdog)
scripts/           install.sh (canonical: flash base OS, run it from a checkout),
                   build_image.sh (experimental full-SD-image builder),
                   piellybox-config (host CLI), watchdog.sh
hw/                hardware notes: power, case, HDMI-CEC enablement
docs/              usage.md — end-user guide (setup, TV remote, phone mouse,
                   troubleshooting) · architecture.md — state machine + input
                   backends · development.md — dev VM workflow
tests/             unit tests with mocked nmcli/tailscale/cec-client
```

## Quick start (dev on any Linux box)

The control app is platform-agnostic; run it here to develop the UI/state:

```bash
python3 -m venv .venv-dev && source .venv-dev/bin/activate
pip install -r src/control_app/requirements.txt pytest
python dev/run_dev.py            # fake WiFi + Tailscale, listens on 0.0.0.0:8080
# open http://127.0.0.1:8080
python -m pytest tests -q        # 52 unit tests, run from the repo root
```

On the Pi, `nmcli`/`tailscale`/`cec-client` are real; here they're mocked by the
tests and by the dev shim (`dev/run_dev.py`) so the UI is fully navigable.

**Day-to-day development happens against the QEMU dev VM** — it runs the app
(via `dev/run_dev.py`, with fake WiFi/Tailscale), kiosk Chrome, the phone remote
and CDP. It does not exercise `install.sh` or the production systemd units. The
whole loop is one command: `bash dev/dev.sh deploy`. See
[`docs/development.md`](docs/development.md) and [`dev/README.md`](dev/README.md).

## Flashing (on the Pi)

Canonical path: flash official Raspberry Pi OS 64-bit **with desktop** (not Lite —
the kiosk needs X11 for `xdotool`), boot once with network access, then run the
installer from a checkout (there is no `curl … | bash` path):

```bash
git clone <your-repo> piellybox && cd piellybox && sudo ./scripts/install.sh
```

That's it — packages, files, venv, systemd units (`piellybox-control`,
`piellybox-kiosk`, `piellybox-watchdog`) and HDMI-CEC are all wired by
the installer. `scripts/build_image.sh` (prebuilt full SD image) is an
**experimental convenience**, not the supported path: it needs root + `losetup`
on a real Linux build box, tracks the official image's partition layout (which
changes upstream), and saves no first-boot steps — its first boot needs wired
Ethernet (apt + pip run before any WiFi is known), and you still set hosts +
pair a network either way. Revisit it only if we ever deploy multiple
Pis or want a zero-setup demo image.

## First-run setup

1. Put your one-time Tailscale **auth key** (from tailscale.com) in
   `/etc/piellybox/config.yaml` (`tailscale.auth_key`). It is used automatically
   once WiFi is up and Tailscale is down, then cleared from the file. (The
   pairing page has no auth-key field.)
2. Set your hosts once, over SSH (this also restarts the control app, so the
   edited config is picked up):

```bash
sudo /opt/piellybox/scripts/piellybox-config set jellyfin_url http://jellyfin.<tailnet>.ts.net:8096
sudo /opt/piellybox/scripts/piellybox-config set home_node <jellyfin-node-name>
```

3. Boot with no known network → WiFi picker appears.
4. Pick a network. A new secured one: pair your phone via the `PiellyBox-Setup`
   hotspot and enter the target password there.

Done — every reboot after that is one-touch: power on, wait for Jellyfin.

**Day-to-day use** (TV remote keys, status screen, phone-as-mouse, the URL
banner, troubleshooting) → [`docs/usage.md`](docs/usage.md).
