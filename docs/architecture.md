# Architecture

## Design goals

1. **Zero peripheral assumptions.** Only inputs are: the TV remote (HDMI-CEC),
   a phone browser (pairing, remote), and power. No keyboard/mouse needed.
2. **One status screen.** Shown while WiFi is up and the home link is coming
   up, showing which of {WiFi, Tailscale, Jellyfin} is up and offering re-pick /
   edit-server / diagnostics. (Returning to it from inside Jellyfin is not
   implemented.)
3. **Grow without rewriting.** The input layer and the connectivity layer are
   both interfaces with swappable backends (see below).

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

## State machine (`state.py`)

States (exactly these): `splash`, `wifi_scan`, `wifi_needed`,
`wifi_connecting`, `ts_connecting`, `ready`, `error`. Happy path:
`splash → ts_connecting → ready`; `wifi_needed` is the picker (and pairing).

Transitions are driven by a background poller (every 3s):
- WiFi up? read from `nmcli -t -f ACTIVE,SSID device wifi`.
- Tailscale online? `tailscale status --json` → `Self.Online`, then the home
  node is matched against each online peer's HostName / DNSName.
- Jellyfin reachable? HTTP GET of `<jellyfin_url>/health` (only checked once
  the home node is online).

Stuck timeout is 60 s: `wifi_connecting` / `ts_connecting` go to `error`, and
the splash falls through to the picker if a known network never connects.
`error` stays until the failing step recovers or the user retries.

The SPA subscribes via WebSocket and re-renders on state change. When state ==
`ready`, the SPA does `location.href = jellyfin_url` (single tab, no juggling).
There is no path back from Jellyfin to the PiellyBox UI yet.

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
  keystrokes. This mapping has not been verified on real hardware yet.
- **Web remote (phone):** the `/remote` page talks to the `/ws-remote`
  WebSocket with `{type:"move"|"click"|"wheel"|"key", ...}` messages. Pointer
  events and typed text go through `PointerRouter` (`pointer.py`): Chromium CDP
  first (the kiosk runs with `--remote-debugging-port=9222`), `xdotool`
  fallback. Named keys without text use the same `xdotool` sink as CEC.

## Connectivity backends

- **WifiManager:** two modes. *Managed* (client): `nmcli device wifi connect`
  (any stale profile is deleted first); paired networks are stored as
  SSID+password in config with a last-used date. *AP mode*: start the
  `piellybox-hostapd` + `piellybox-dnsmasq` units on `wlan0` (`PiellyBox-Setup`,
  WPA2, IP 192.168.4.1) for pairing; the phone opens
  `http://192.168.4.1:8080/pair`, served from the same FastAPI process (which
  always listens on all interfaces, without authentication). Only secured
  unknown networks go through pairing; known and open ones connect directly.
- **TailscaleManager:** first run `tailscale up --auth-key=… --hostname=piellybox
  --accept-routes=false`, fired automatically once WiFi is up, Tailscale is
  down and `tailscale.auth_key` is set (the key is then cleared from the file);
  state persists in `/var/lib/tailscale`, so reboots just reconnect. Uses
  MagicDNS → home reachable by name.

## Config (`/etc/piellybox/config.yaml`)

```yaml
device_name: piellybox
jellyfin_url: http://jellyfin.mytailnet.ts.net:8096
tailscale:
  auth_key: ""            # one-time; cleared after first use
  hostname: piellybox
  home_node: jellyfin     # Tailscale name of the node running Jellyfin
setup_ap:                 # display values; the hotspot itself is configured
  ssid: PiellyBox-Setup   # in /etc/piellybox/hostapd.conf + dnsmasq.conf
  ip: 192.168.4.1
  passphrase: piellyboxsetup   # must match wpa_passphrase in hostapd.conf
known_networks:           # SSID → {password, last_used}
  HomeOffice: { password: "…", last_used: "2026-11-03" }
```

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
The supported deployment artifact is `scripts/install.sh` run once, from a
checkout, on a freshly flashed Raspberry Pi OS with desktop;
`scripts/build_image.sh` (prebuilt full SD image, first boot needs wired
Ethernet) exists as an experimental convenience for multi-Pi deploys and is not
the canonical path.
