# PiellyBox

A portable Raspberry Pi that turns any TV/projector + any WiFi into **your home
Jellyfin**, wherever you go. Boots straight into a kiosk UI, auto-connects to a
known network (or lets you pick one with the TV remote), connects to your home
over Tailscale, and launches Jellyfin fullscreen.

No keyboard, no mouse required. The TV's own remote drives the PiellyBox
screens and Jellyfin over HDMI-CEC (tried on two TVs so far, see
[`hw/cec.md`](hw/cec.md)); your phone is a second mouse/keyboard.

PiellyBox is an independent project. It is not affiliated with, endorsed by or
sponsored by the Jellyfin project or Raspberry Pi Ltd; it runs on a Raspberry
Pi and works with a Jellyfin server you already have. Raspberry Pi is a
trademark of Raspberry Pi Ltd.

## Requirements

- **A Raspberry Pi 4** with its power supply (the official 5 V / 3 A USB-C one
  or equivalent) and a microSD card for the OS. A Pi 5 may work but has not
  been tried; if you try one, please tell us how it went.
- **Raspberry Pi OS Lite (64-bit), Debian 13 "trixie"** — no desktop needed.
- **A Jellyfin server you already run**, reachable over Tailscale (PiellyBox
  is only a player for it; it does not include a server).
- **A Tailscale account** with that server on your tailnet, and an auth key
  for the box (from the Tailscale admin console).
- **A TV or projector with HDMI.** HDMI-CEC lets the TV remote drive the box;
  without it, a phone browser on the same network is the remote.
- **A phone with a browser**, for typing WiFi passwords and as a mouse/keyboard.
- **Time:** expect very roughly half an hour to an hour for a first install
  from a checkout, most of it package downloads (an estimate, not measured).

What has been tried, and on what:

| Hardware / OS | Status |
|---|---|
| Raspberry Pi 4 + Raspberry Pi OS Lite 64-bit (trixie) | tested: `install.sh` from a checkout, kiosk, Tailscale → Jellyfin, phone remote, phone pairing with the TV's code, WiFi setup from an Android phone (with an older version), HDMI sound |
| Raspberry Pi 5 | not tried yet; the display may need extra setup |
| Other Raspberry Pi models (Pi 3, Zero 2 W, …) | unknown — never run |
| Raspberry Pi OS bookworm, 32-bit, or with a desktop | unknown — never run |
| TVs over HDMI-CEC | arrows and OK work on a Sony and a Panasonic, Back on the Panasonic; the Panasonic keeps Home for itself, so there the red key opens the menu ([`hw/cec.md`](hw/cec.md)); media keys and other TVs unknown |
| Flashable image (`build_image.sh`) and the piped install | not yet run on real hardware |
| Develop workflow | tests: Python 3.11+ (CI runs them on Linux); `dev/dev.sh run` needs no Pi; the QEMU dev VM needs Linux + KVM |

If you run it on something not listed, an issue saying how it went is welcome
(see [`CONTRIBUTING.md`](CONTRIBUTING.md)).

## Three ways to use this repo

| Workflow | For | Start here |
|---|---|---|
| **Develop** | working on the app/UI on Linux or macOS, no Pi needed | `bash dev/dev.sh run` |
| **Install by downloading** | a Pi already running Raspberry Pi OS Lite (64-bit) | `sudo ./scripts/install.sh` |
| **Flashable image** | an SD card image that installs itself on first boot | `sudo scripts/build_image.sh` |

> On a real Pi the installer has run from a checkout only; the piped install
> and the image are **not yet verified on real hardware**. The dev VM does not
> exercise any of them. See
> [Future work](#future-work--not-implemented).

### 1. Develop

The control app is platform-agnostic; run it locally to work on the UI/state:

```bash
python3 -m venv .venv-dev && source .venv-dev/bin/activate
pip install -r src/control_app/requirements-dev.txt   # pinned app deps + pytest
bash dev/dev.sh run              # = python dev/run_dev.py: fake WiFi + Tailscale, listens on 0.0.0.0:8080
# open http://127.0.0.1:8080 (TV) and http://127.0.0.1:8080/remote (phone)
python -m pytest tests -q        # unit tests, run from the repo root
```

On the Pi, `nmcli`/`tailscale`/`cec-client` are real; here they're mocked by the
tests and by the dev shim (`dev/run_dev.py`) so the UI is fully navigable.

**Day-to-day development happens against the QEMU dev VM** — it runs the app
(via `dev/run_dev.py`, with fake WiFi/Tailscale), kiosk Chrome, the phone remote
and CDP. It does not exercise `install.sh` or the production systemd units. The
whole loop is one command: `bash dev/dev.sh deploy`. See
[`docs/development.md`](docs/development.md) and [`dev/README.md`](dev/README.md).

### 2. Install by downloading

On a Pi running **Raspberry Pi OS Lite (64-bit)** with network access (no
desktop needed — the kiosk brings its own bare X session):

```bash
# from a checkout
git clone https://github.com/arcturus/piellybox && cd piellybox && sudo ./scripts/install.sh

# or without a checkout: download, read, run (same tag or commit for the script
# and the source it fetches); no release is tagged yet, so this takes main
REF=main
curl -fsSLo install.sh "https://raw.githubusercontent.com/arcturus/piellybox/$REF/scripts/install.sh"
less install.sh && sudo PIELLYBOX_REF="$REF" bash install.sh
```

| Variable | Meaning |
|---|---|
| `PIELLYBOX_REPO` | repo URL to download from when not run from a checkout (default `https://github.com/arcturus/piellybox`) |
| `PIELLYBOX_REF` | branch, tag or commit to download (default `main`; `refs/heads/…` / `refs/tags/…` when a name is both) |
| `PIELLYBOX_TARBALL` | full URL of a source tarball (overrides `PIELLYBOX_REPO`/`PIELLYBOX_REF`) |
| `PIELLYBOX_CONFIG` | path of a ready-made `config.yaml` to install (only used when none exists yet) |

The installer adds the packages (Xorg + xinit, Chromium, NetworkManager,
hostapd, dnsmasq, Tailscale, cec-utils, xdotool, PipeWire for sound); the code
and its venv in `/opt/piellybox`, owned by root and read-only to everyone
else; two system users with no login shell — `piellybox` (the control app:
home `/var/lib/piellybox`, owns `/etc/piellybox`, the only user with sudo
rules) and `piellybox-kiosk` (Xorg + Chromium: home `/var/lib/piellybox-kiosk`
with the Chromium profile, no sudo rules, cannot read the config); a sudoers
file that lets `piellybox` run only the hotspot units, `nmcli radio wifi on`
and two root-owned wrappers for its WiFi and Tailscale changes; Chromium
policies that keep save-password and permission prompts off the TV; sound
over HDMI only (`dtparam=audio=off`: the headphone jack is turned off); the
systemd units (`piellybox-control`, `piellybox-kiosk`, `piellybox-watchdog`);
the WiFi country and HDMI-CEC. Re-running it is safe: it refreshes code and
units and keeps an existing `/etc/piellybox/config.yaml`; on a box installed
before this layout (home and code in `/opt/piellybox`, kiosk run as
`piellybox`) it moves the Chromium profile to the kiosk user and rebuilds the
venv as root's. That upgrade has run on one real Pi: the Jellyfin
login and the sound survived it. Then do
the [first-run setup](#first-run-setup). Details:
[`docs/usage.md`](docs/usage.md).

### 3. Flashable image

On a Linux build box (root, `losetup`, ~8 GB free, network):

```bash
sudo [VAR=value …] scripts/build_image.sh [output.img]
# e.g.
sudo JELLYFIN_URL=http://jellyfin.<tailnet>.ts.net:8096 HOME_NODE=jellyfin \
     TS_AUTHKEY=tskey-auth-… WIFI_COUNTRY=ES \
     WIFI_SSID=MyWifi WIFI_PASSWORD=secret \
     PI_USER=pi PI_PASSWORD=changeme \
     scripts/build_image.sh
# → dist/piellybox-rpi-<date>.img (+ dist/SHA256SUMS); flash it:
sudo dd if=dist/piellybox-rpi-<date>.img of=/dev/sdX bs=4M status=progress && sync
```

The script downloads the current official **Raspberry Pi OS Lite (64-bit)**
image, adds the PiellyBox source and a first-boot unit, and writes the result
to `dist/`. All variables are optional:

| Variable | Effect |
|---|---|
| `JELLYFIN_URL`, `JELLYFIN_ADDRESS`, `HOME_NODE`, `TS_AUTHKEY`, `WIFI_COUNTRY` | written into the image's config (`jellyfin_url`, `jellyfin_address`, `tailscale.home_node`, `tailscale.auth_key`, `wifi_country`) |
| `WIFI_SSID` / `WIFI_PASSWORD` | a WiFi network to join on first boot (also saved under `known_networks`) |
| `PI_USER` / `PI_PASSWORD` | create a login user and enable SSH (`PI_USER` needs `PI_PASSWORD`) |

The config is the file `piellybox.yaml` on the SD card's **boot partition**
(FAT), so it can still be edited on any PC after flashing and before the first
boot. **The first boot needs internet** (Ethernet, or the preseeded WiFi)
because it runs the same `scripts/install.sh` as workflow 2
(`piellybox-firstboot.service` → `/opt/piellybox-src/firstboot.sh`); if there
is no network or the install fails, it is retried on every boot until it
succeeds. After that `piellybox.yaml` is removed from the boot partition and
the config lives in `/etc/piellybox/config.yaml`.

## What it does (the loop)

```
BOOT → SPLASH
  └─ scan known WiFi (auto-connect strongest)
       ├─ connected → captive portal in the way? (hotel/café sign-in page)
       │     │            └─ yes → PORTAL screen → sign-in page on the TV,
       │     │                     filled in from the phone → carries on below
       │     └─ start Tailscale → wait for home link
       │                └─ up → kiosk loads Jellyfin [OK]
       └─ none/failed → WIFI PICKER (TV-remote navigable)
                          └─ pick SSID → known/open: connect directly
                                         new + secured: password via phone
                                         → connect → loop back

STATUS screen while the home link comes up: WiFi / Tailscale / home node /
Jellyfin indicators, "re-pick network", "edit server", "diagnostics", "pair a
phone", "paired phones". The same screen is the menu over Jellyfin.
```

## The screens

These are captures of the real app in the development environment (simulated WiFi
and Tailscale, 1024×768), not photos of a TV.

**Splash** — scanning for known networks on boot.
![splash](docs/screenshots/splash.png)

**WiFi picker** — no known network in range; navigate with ↑↓/OK on the TV remote
(or tap a row with the phone remote). Green bars = signal, padlock = secured,
`known` = saved before.
![wifi picker](docs/screenshots/wifi.png)

**Status screen** — shown while WiFi is up and the Tailscale/Jellyfin link is
still coming up. Once PiellyBox holds a tailnet IP, the top banner shows the
configured Jellyfin URL + this device's tailnet IP until the handoff to Jellyfin.
From Jellyfin, Home on the TV remote (or the key set as `return_key`, or the
phone remote's *PiellyBox menu* button) brings this screen back as a menu with
*Back to Jellyfin*.
![status with banner](docs/screenshots/status.png)

**Error screen** — shown after 60 s stuck, with the failing step named; OK retries.
It stays until the failing step recovers or you retry. The banner stays up as
long as the box holds a tailnet IP.
![error](docs/screenshots/error.png)

**Phone pairing** — a new secured network needs a passphrase: PiellyBox flips into
its own `PiellyBox-Setup` hotspot (WPA2 with a password of its own, shown on the TV)
and shows two QR codes on the TV: one to join the hotspot, one for the setup page (with a
6-digit code for a phone that opens the page by hand); the
phone types the target network's password on its real keyboard (no assumptions about
the phone's own network). With no network and nothing pressed for 60 s, the box
starts this by itself. (The passphrase in the capture is made up.)
![pairing](docs/screenshots/pairing.png)

**Captive portal** — the WiFi is up but the network wants its sign-in page
completed first (hotels, cafés): the box says so instead of timing out, and
offers *Open sign-in page*, *Pick another network* and *Check again*, plus a QR
for the phone remote. This capture and the next three use a simulated portal,
not a real hotel network.
![portal detected](docs/screenshots/portal-detected.png)

**Sign-in page on the TV** — *Open sign-in page* sends the kiosk to the
network's own page (here the simulated "Grand Hotel" one); fill it in with the
phone remote's touchpad and keyboard.
![portal sign-in page](docs/screenshots/portal-page.png)

**Phone remote during sign-in** — while the sign-in page is open the remote
shows a *Back to PiellyBox* bar, which leaves the page without signing in (Home
on the TV remote does the same).
![phone remote with the Back to PiellyBox bar](docs/screenshots/portal-remote.png)

**After sign-in** — the box notices the network has opened up, brings its own
UI back and carries on to Tailscale and Jellyfin with no further action.
![status screen after sign-in](docs/screenshots/portal-cleared.png)

**Ready handoff** — WiFi + Tailscale + home node all green: one beat of this, then
the kiosk navigates to Jellyfin.
![ready](docs/screenshots/ready.png)

**Diagnostics** — status screen → Diagnostics: a pop-up with the WiFi name, Tailscale
up, this device's tailnet IP, home-node and Jellyfin reachability, and any
setting in `config.yaml` that was ignored.

**Phone-as-mouse remote** — open `http://<pi-ip>:8080/remote` on any device on the
same network: drag = move (orange dot on the TV shows exactly where you point),
tap/click, scroll, plus typing with the phone's own keyboard. A phone pairs once with a
6-digit code the TV shows (scanning a QR from the TV does it without typing);
only the TV's own screen and paired phones can use the control app. *Phones*
on the remote page, or *Paired phones* on the TV's status screen, lists the
paired phones; from there you can forget a lost one, or all of them. Pairing
can be turned off on a trusted network
(`sudo piellybox-config pairing off`).
![remote](docs/screenshots/remote.png)

**Phone D-pad** — *✚ Pad* on the remote swaps the touchpad for arrows, OK, Back
and Home (the TV remote's keys; hold an arrow to repeat). It is the quick way
around Jellyfin, best with Jellyfin's *Display mode* set to **TV**.

<img src="docs/screenshots/remote-dpad.png" alt="phone remote D-pad" width="300">

**Kiosk** — where you end up: Jellyfin fullscreen in Chromium. The kiosk uses a
persistent Chromium profile (not incognito), so the Jellyfin login survives
reboots.
![kiosk](docs/screenshots/kiosk.png)

## Password entry (no keyboard) — hotspot pairing

When a new secured network needs a passphrase, or the box has no network and
nobody has pressed anything for 60 s, the Pi flips into its own WPA2 access point
(`PiellyBox-Setup`). Its passphrase is random and different on every box (made at
install, or on the flashable image's first boot) and shown on the TV in large
letters, next to a QR code that joins the phone to it without typing. You join it
with your phone, open the setup page (second QR on the TV, or
`http://192.168.4.1:8080/pair` and the 6-digit code on the TV), pick the target SSID from the scan taken just
before the hotspot came up, and type the password on the phone's real keyboard.
The box then drops the hotspot and the result appears on the TV. No assumptions
about the phone's own network. (An unknown *open* network picked on the TV
connects directly, no pairing.)

The hotspot's name, passphrase and address come from `setup_ap.*` in
`/etc/piellybox/config.yaml` — the same values the TV shows; an empty
passphrase makes it an open hotspot, and `sudo piellybox-config
new-ap-passphrase` makes a new one. See
[`docs/usage.md`](docs/usage.md#changing-settings).

## Layout

```
config/            config.example.yaml  → copied to /etc/piellybox/config.yaml
                   (the single source of truth, hotspot settings included)
src/control_app/   FastAPI app: state machine, WiFi/Tailscale wrappers,
                   TV kiosk SPA (static/), phone-pairing endpoint, CEC bridge,
                   connectivity.py (captive-portal probe),
                   apconf.py (renders the hotspot's hostapd/dnsmasq config),
                   auth.py (phone pairing codes and tokens)
services/          systemd units (control, kiosk, hostapd, dnsmasq, watchdog)
scripts/           install.sh (the one installer: from a checkout or piped),
                   build_image.sh (flashable image; runs install.sh on first
                   boot) + lib/ (its helpers and the first-boot unit),
                   kiosk-session.sh (the kiosk's X session: Chromium only),
                   piellybox-config (host CLI), watchdog.sh
hw/                hardware notes: cec.md (HDMI-CEC enablement and what has
                   been checked on a real TV)
                   check.sh - read-only security check, run on the Pi
docs/              usage.md — end-user guide (setup, TV remote, phone mouse,
                   troubleshooting) · architecture.md — state machine + input
                   backends · development.md — dev VM workflow
dev/               dev shim (run_dev.py), QEMU dev VM harness (qemu/), fake
                   CEC, simulated captive portal, screenshot/PDF tooling
tests/             unit tests with mocked nmcli/tailscale/cec-client
.github/           CI (pytest + shellcheck), issue/PR templates, Dependabot
```

## First-run setup

Everything is configured in one file, `/etc/piellybox/config.yaml` (edit it, or
use `piellybox-config`, which also restarts the control app). With a flashable
image you can preseed steps 1–2 at build time or in `piellybox.yaml` instead.

1. Set your hosts, the one-time Tailscale **auth key** (from tailscale.com) and
   your WiFi country, over SSH:

```bash
# asks for each value in turn (Enter keeps the current one):
sudo piellybox-config setup

# or set them one by one:
sudo piellybox-config set jellyfin_url http://jellyfin.<tailnet>.ts.net:8096
sudo piellybox-config set home_node <jellyfin-node-name>
sudo piellybox-config set ts_auth_key <tskey-auth-…>
sudo piellybox-config set wifi_country <XX>
```

2. The auth key is used automatically once WiFi is up and Tailscale is down,
   then cleared from the file. (The pairing page has no auth-key field.)

3. Boot with no known network → WiFi picker appears.
4. Pick a network. A new secured one: pair your phone via the `PiellyBox-Setup`
   hotspot and enter the target password there.

Done — every reboot after that is one-touch: power on, wait for Jellyfin.

**Day-to-day use** (TV remote keys, status screen, phone-as-mouse, the URL
banner, troubleshooting) → [`docs/usage.md`](docs/usage.md).

## Future work / not implemented

Current behaviour, and what would change it:

- **Phone pairing, but no encryption.** Phones pair once with a code shown on
  the TV and then hold a token; everything else on the network (and on the
  tailnet) is refused, as are requests from other websites. The control app
  speaks plain HTTP, so the token crosses the network in clear: someone who
  can watch the WiFi traffic (an open hotel network) could copy it. A paired
  phone can do everything the TV can. Pairing with the code works on
  a real Pi, and the phone stays paired after a reboot; the limit on wrong
  codes and forgetting a phone have only run in tests. *Future:* TLS.
- **Back from Jellyfin: the default key does not work on every TV.** Home
  (CEC *Root Menu*) on the TV remote, or a button on the phone remote, brings
  up the PiellyBox menu over Jellyfin and goes back again; Back stays
  Jellyfin's. Some TVs keep Home for themselves: on a Panasonic,
  `sudo piellybox-config set return_key red` makes the red key do it. Whether
  a Sony BRAVIA passes Home on is unknown. When the connection drops for 15 s
  while Jellyfin is on screen, the TV shows the PiellyBox screen that explains
  it, and Jellyfin comes back with the connection
  ([`docs/usage.md`](docs/usage.md#getting-back-to-the-piellybox-menu-from-jellyfin)).
  All of this has worked on a real Pi. Playback is not paused first (leaving
  Jellyfin stops it). *Future:* more TVs.
- **Captive-portal WiFi: handled for plain web sign-in pages, not yet
  verified on a real one.** The box detects a network that needs a
  click-through page (hotels, cafés), shows that page on the TV and continues
  on its own once it has been completed with the phone remote
  ([`docs/usage.md`](docs/usage.md#wifi-with-a-sign-in-page-captive-portals)). So
  far this has only run against the dev environment's simulated portal — not
  on a real captive-portal network, and not on a real Pi. Not supported:
  WPA-Enterprise / 802.1X networks; portals that need an app; networks that
  block VPNs (sign-in works, Tailscale still fails, and the box shows the
  normal "Can't reach home" error); accepting terms automatically; MAC
  cloning. The sign-in page is shown through Chromium's DevTools connection;
  without it the page cannot be opened. *Future:* verification on real
  networks.
- **Per-box hotspot passphrase, automatic hotspot: not yet verified on real
  hardware.** Each box makes its own random hotspot passphrase at install
  (a box upgraded from the old shared default gets a new one); the TV shows it
  with a WiFi-join QR code, and only the TV's own page can read it from the
  API. With no network and no input for 60 s the hotspot starts by itself, and
  an unused one stops after 10 minutes (after 2 when it started by itself on a
  box that knows a network, e.g. after a power cut, so the box gets back on
  the router soon). These, the pairing retry and the
  *wrong password* / *network not found* messages have run in tests and the
  dev environment only — not yet on a Pi, with an iOS phone, or a phone
  camera scanning the join code. (An Android phone has set up the WiFi over
  the hotspot on a Pi twice, with versions older than these changes.)
- **Partly verified on real hardware.** The [table above](#requirements)
  lists what has run on a real Pi. Not yet run on one: a fresh install's sound
  (on the test box it was first set up by hand), the media keys, the flashable
  image and its first boot, the piped install, real captive portals, and
  [`hw/check.sh`](hw/check.sh), the security check meant for it. The dev VM
  does not exercise `install.sh` or the production units.

## License

PiellyBox is free software, licensed under the GNU General Public License,
version 3 or (at your option) any later version (`GPL-3.0-or-later`). The full
text is in [`LICENSE`](LICENSE). Copyright © 2026 Francisco Jordano and
contributors.

Contributions are welcome — see [`CONTRIBUTING.md`](CONTRIBUTING.md). To report
a security problem, see [`SECURITY.md`](SECURITY.md) rather than opening a
public issue.
