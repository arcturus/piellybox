# Architecture

## Design goals

1. **Zero peripheral assumptions.** Only inputs are: the TV remote (HDMI-CEC),
   a phone browser (pairing, remote), and power. No keyboard/mouse needed.
2. **One status screen.** Shown while WiFi is up and the home link is coming
   up, showing which of {WiFi, Tailscale, Jellyfin} is up and offering re-pick /
   edit-server / diagnostics. (Returning to it from inside Jellyfin is not
   implemented — see "Future work / not implemented" in the
   [README](../README.md#future-work--not-implemented).)
3. **Grow without rewriting.** The input layer and the connectivity layer are
   both interfaces with swappable backends (see below).
4. **One config file, one installer.** `/etc/piellybox/config.yaml` is the
   single source of truth (hotspot included), and `scripts/install.sh` is the
   only install procedure — the flashable image runs it on first boot.

## Layers

```
┌─────────────────────────────────────────────────────────────┐
│  Kiosk SPA (Chromium --kiosk)                               │
│   splash · wifi picker · setup-QR · home/status · jellyfin  │
└───────────────▲───────────────────────────────▲─────────────┘
                │ WebSocket (live status)       │ location.href = jellyfin_url
┌───────────────┴───────────────────────────────┴─────────────┐
│  Control App (FastAPI, 0.0.0.0:8080, no authentication)     │
│   · StateMachine (state.py)                                 │
│   · WifiManager (wifi.py)      → nmcli / hostapd units      │
│   · TailscaleManager (tailscale.py) → tailscale CLI         │
│   · InputBridge  (input_bridge.py) ← CECBackend             │
│   · PointerRouter (pointer.py) ← /ws-remote (phone remote)  │
│   · Phone-pairing page (/pair) + /api/pair                  │
└───────────────▲───────────────────────────────▲─────────────┘
                │ inject key events             │ start/stop, read status
        ┌───────┴────────┐            ┌─────────┴─────────┐
        │ CECBackend     │            │ systemd units     │
        │ (thread in the │            │ piellybox-control │
        │ app: cec-client│            │ -kiosk, -watchdog │
        │ -d 8 → xdotool)│            │ -hostapd, -dnsmasq│
        └────────────────┘            └───────────────────┘
```

The control app has no authentication on its API, the phone remote or the
pairing page — deliberate for now so a phone connects easily; anyone on the
same network can drive the box (README → "Future work / not implemented").

## Kiosk session (no desktop)

The base OS is Raspberry Pi OS **Lite**: there is no desktop, display manager
or window manager. `piellybox-kiosk.service` runs as the `piellybox` user with
a login session on tty7 and starts a bare Xorg with `xinit` (`:0 vt7 -nolisten
tcp -nocursor`); `scripts/kiosk-session.sh` is the only X client. That script
turns off screen blanking, reads the screen size with `xrandr` (falling back to
1920×1080) so Chromium can fill the screen without a window manager, waits up
to 60 s for the control app, then `exec`s Chromium with `--kiosk`, a
**persistent profile** (`--user-data-dir=$HOME/.chromium-kiosk`, not incognito,
so the Jellyfin login survives reboots) and CDP on
`--remote-debugging-port=9222`. When Chromium exits, X exits and systemd
restarts the unit. The kiosk unit `Wants=` (not `Requires=`) the control unit,
so restarting the control app does not kill the kiosk. `install.sh` writes
`/etc/X11/Xwrapper.config` so the service may start the X server. Not yet
verified on hardware.

## State machine (`state.py`)

States (exactly these): `splash`, `wifi_scan`, `wifi_needed`,
`wifi_connecting`, `ts_connecting`, `ready`, `error`. Happy path:
`splash → ts_connecting → ready`; `wifi_needed` is the picker (and pairing).

Transitions are driven by a background poller (every 3s):
- WiFi up? read from `nmcli -t -f ACTIVE,SSID device wifi`. While connected
  the poller reuses the last scan instead of scanning again.
- Tailscale online? `tailscale status --json` → `Self.Online`, then the home
  node is matched against each online peer's HostName / DNSName.
- Jellyfin reachable? HTTP GET of `<jellyfin_url>/health` (only checked once
  the home node is online).

Stuck timeout is 60 s: `wifi_connecting` / `ts_connecting` go to `error`, and
the splash falls through to the picker if a known network never connects.
`error` stays until the failing step recovers or the user retries.

The SPA subscribes via WebSocket and re-renders on state change. When state ==
`ready`, the SPA does `location.href = jellyfin_url` (single tab, no juggling).
There is no path back from Jellyfin to the PiellyBox UI yet (README → "Future
work / not implemented").

## Input backend abstraction (the growth seam)

`InputBridge` is the single funnel for all remote input:

```python
class InputBackend(Protocol):
    name: str
    def start(self, inject: Callable[[KeyEvent], None]) -> None: ...
    def stop(self) -> None: ...
```

- **CECBackend:** runs `cec-client -d 8` on a thread and parses lines like
  `key pressed: up (1)` by key name (up/down/left/right/select/enter,
  exit→back, root menu→home, display information→info) into `KeyEvent`s.
  The sink runs `xdotool key` (X11) so Chromium receives them as normal
  keystrokes. This mapping has not been verified on real hardware yet
  (README → "Future work / not implemented").
- **Web remote (phone):** the `/remote` page talks to the `/ws-remote`
  WebSocket with `{type:"move"|"click"|"wheel"|"key", ...}` messages. Pointer
  events and typed text go through `PointerRouter` (`pointer.py`): Chromium CDP
  first (the kiosk runs with `--remote-debugging-port=9222`), `xdotool`
  fallback. Named keys without text use the same `xdotool` sink as CEC.

## Connectivity backends

- **WifiManager:** two modes. *Managed* (client): first try the saved
  NetworkManager profile (`nmcli connection up id <ssid>`); only if that fails
  is the profile deleted and recreated with `nmcli device wifi connect`. Paired
  networks are stored as SSID+password in config with a last-used date.
  *AP mode*: start the `piellybox-hostapd` + `piellybox-dnsmasq` units for
  pairing. The hostapd unit's `ExecStartPre` runs `apconf.py up`, which renders
  `hostapd.conf` and `dnsmasq.conf` from `config.yaml` into `/run/piellybox`,
  takes the interface away from NetworkManager and assigns the hotspot address;
  `ExecStopPost` (`apconf.py down`) hands the interface back. With the defaults
  that is `PiellyBox-Setup` on `wlan0`, WPA2, IP 192.168.4.1, DHCP range
  .50–.150; an empty passphrase gives an open hotspot. The phone opens
  `http://192.168.4.1:8080/pair`, served from the same FastAPI process (which
  always listens on all interfaces, without authentication). Only secured
  unknown networks go through pairing; known and open ones connect directly.
  Captive-portal networks are not handled (README → "Future work / not
  implemented").
- **TailscaleManager:** first run `tailscale up --auth-key=… --hostname=piellybox
  --accept-routes=false`, fired automatically once WiFi is up, Tailscale is
  down and `tailscale.auth_key` is set (the key is then cleared from the file);
  state persists in `/var/lib/tailscale`, so reboots just reconnect. Uses
  MagicDNS → home reachable by name.

The control app runs as the unprivileged `piellybox` user. The commands that
change network state go through `sudo -n`, and `/etc/sudoers.d/piellybox`
(written by `install.sh`) allows only those: `systemctl start|stop` of the two
hotspot units, `nmcli radio wifi on`, `nmcli connection up id …`,
`nmcli connection delete id …`, `nmcli device wifi connect …`,
`tailscale up …` and `tailscale down`.

## Configuration: single source of truth

Everything configurable lives in **`/etc/piellybox/config.yaml`** (owner
`piellybox`, mode 600; template: `config/config.example.yaml`). There are no
hand-edited hostapd/dnsmasq files: `src/control_app/apconf.py` renders
`/run/piellybox/hostapd.conf` and `/run/piellybox/dnsmasq.conf` from it every
time the hotspot starts, so what the TV shows and what the hotspot uses cannot
drift apart.

```yaml
device_name: piellybox
jellyfin_url: http://jellyfin.home.ts.net:8096
wifi_country: US
tailscale:
  auth_key: ""            # one-time; cleared after first use
  hostname: piellybox
  home_node: jellyfin     # Tailscale name of the node running Jellyfin
setup_ap:
  ssid: PiellyBox-Setup
  passphrase: piellyboxsetup   # 8-63 chars; "" = open hotspot
  ip: 192.168.4.1              # a /24 is assumed
  interface: wlan0
  channel: 6                   # 2.4 GHz, 1-13
known_networks: {}        # SSID → {password, last_used}; filled in by pairing
```

| Key | Consumed by |
|---|---|
| `device_name` | control app: stored and exposed via `/api/config` only |
| `jellyfin_url` | control app: `/health` check, the banner, and the URL the SPA navigates to when `ready` |
| `wifi_country` | `apconf.py` (`country_code` in the generated hostapd config); `install.sh` and `piellybox-config set wifi_country` (set the system WiFi regulatory domain) |
| `tailscale.auth_key` | control app → `tailscale up --auth-key=…`, then cleared from the file |
| `tailscale.hostname` | control app → `tailscale up --hostname=…` |
| `tailscale.home_node` | control app: the peer it looks for in `tailscale status --json` |
| `setup_ap.ssid` | `apconf.py` (hostapd `ssid`); control app (shown on the TV pairing screen) |
| `setup_ap.passphrase` | `apconf.py` (hostapd WPA2 passphrase; empty = open hotspot, no WPA lines); control app (shown on the TV) |
| `setup_ap.ip` | `apconf.py` (interface address `/24`, dnsmasq DHCP range and gateway); control app (pairing URL / QR) |
| `setup_ap.interface` | `apconf.py` (hostapd + dnsmasq `interface`, the device taken from NetworkManager) |
| `setup_ap.channel` | `apconf.py` (hostapd `channel`) |
| `known_networks` | control app: auto-connect to known networks in range; written when a network is paired |

Who writes it: `install.sh` (creates it from the example, or from
`PIELLYBOX_CONFIG`, only if it does not exist), `scripts/piellybox-config`
(`show` / `set` for `jellyfin_url`, `home_node`, `ts_auth_key`,
`wifi_country`, `ap_ssid`, `ap_passphrase`; atomic write, then restarts the
control app), the control app itself (atomic rewrite when a network is paired,
the auth key is used, or the server is edited from the TV), and for the
flashable image `scripts/lib/preseed.py` (writes `piellybox.yaml` on the boot
partition, which the first boot passes to `install.sh`).

When it is read: the control app loads it once at start; `apconf.py` reads it
each time the hotspot starts (and validates it — `install.sh` runs the same
validation and fails on an unusable `setup_ap` / `wifi_country`). The setup
hotspot passphrase is a fixed default unless changed here (README → "Future
work / not implemented").

## Failure handling / watchdog

`piellybox-watchdog.service` (`scripts/watchdog.sh`, every 10 s): if
`tailscaled` is not running, restart it; if WiFi is down (and the setup hotspot
is not up), bring up the strongest saved NetworkManager WiFi profile in range.
It does not surface diagnostics — the error screen comes from the state
machine's 60 s stuck timeout.

## Why not an emulated Pi in QEMU

QEMU's Raspberry Pi models do not emulate WiFi, HDMI-CEC, or hardware video
decode — the three things this device exists for. So we don't emulate the Pi
and flash the result. Instead: the platform-agnostic code runs on any Linux
box, and day-to-day in an x86_64 Debian trixie QEMU guest that runs
`dev/run_dev.py` with fake WiFi/Tailscale (see `development.md`) — that VM does
not exercise `install.sh` or the production units. The Pi-specific commands are
thin wrappers unit-tested with mocks and still have to be verified on hardware.

## Deployment

There is one install procedure, `scripts/install.sh`, for Raspberry Pi OS Lite
(64-bit), reachable three ways: run from a checkout, piped from a download
(it then fetches the source tarball named by `PIELLYBOX_REPO` /
`PIELLYBOX_REF` / `PIELLYBOX_TARBALL`, by default
`github.com/arcturus/piellybox`; `PIELLYBOX_TOKEN` while that repo is private), or
on the first boot of a flashable image. `scripts/build_image.sh` builds that
image on a Linux box from the official Raspberry Pi OS Lite image: it copies
the source to `/opt/piellybox-src`, writes the config (example + optional
preseeded values) as `piellybox.yaml` on the boot partition, optionally
preseeds a WiFi profile and a login user, and enables
`piellybox-firstboot.service`. On the Pi that unit runs
`/opt/piellybox-src/firstboot.sh`: wait for a network, run `install.sh` with
`PIELLYBOX_CONFIG` pointing at `piellybox.yaml`, then remove the preseeded WiFi
profile and `piellybox.yaml` and mark the install done
(`/opt/piellybox/.installed`); until then it is retried on every boot. The
first boot therefore needs internet (Ethernet or the preseeded WiFi). Commands
and variables: `usage.md`. None of this has been verified on real hardware yet
(README → "Future work / not implemented").
