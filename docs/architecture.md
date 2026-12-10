# Architecture

## Design goals

1. **Zero peripheral assumptions.** Only inputs are: the TV remote (HDMI-CEC),
   a phone browser (pairing), and power. No keyboard/mouse needed for any task.
2. **One escape hatch.** A persistent HOME/STATUS screen reachable from anywhere,
   showing which of {WiFi, Tailscale, Jellyfin} is up and offering re-pick /
   edit-server / diagnostics.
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
│  Control App (FastAPI, 127.0.0.1:8080)                      │
│   · StateMachine (state.py)                                 │
│   · WifiManager (wifi.py)      → nmcli / hostapd            │
│   · TailscaleManager (tailscale.py) → tailscale CLI         │
│   · InputBridge  (input_bridge.py) ← CECBackend, WebRemote  │
│   · Phone-pairing endpoint (/pair)                          │
└───────────────▲───────────────────────────────▲─────────────┘
                │ inject key events             │ read status
        ┌───────┴────────┐            ┌─────────┴─────────┐
        │ CEC bridge     │            │ systemd services  │
        │ cec-bridge.py  │            │ wifi-manager, etc.│
        │ (cecctl → uinput/xdotool)   └───────────────────┘
        └────────────────┘
```

## State machine (`state.py`)

States: `BOOT → SPLASH → WIFI_SCAN → WIFI_CONNECTED → TS_CONNECTING → READY`
plus error branches `WIFI_NEEDED`, `TS_FAILED`, `JELLYFIN_UNREACHABLE`.

Transitions are driven by a background poller (every 3s):
- WiFi up? read from `nmcli -t -f STATE,SSID device wifi`.
- Tailscale online? `tailscale status --json` → look for the home node.
- Jellyfin reachable? HTTP HEAD to `jellyfin_url/healthz`.

The SPA subscribes via WebSocket and re-renders on state change. When state ==
`READY`, the SPA does `location.href = jellyfin_url` (single tab, no juggling).
A CEC "back/home" key or long-press returns to the status screen.

## Input backend abstraction (the growth seam)

`InputBridge` is the single funnel for all remote input:

```python
class InputBackend(Protocol):
    name: str
    def start(self, inject: Callable[[KeyEvent], None]) -> None: ...
    def stop(self) -> None: ...
```

- **CecBackend (v1):** runs `cecctl` in listen mode, maps CEC key codes
  (0x46 up, 0x47 down, 0x48 right, 0x49 left, 0x4B select, 0x4D back, ...) to
  `KeyEvent`s. `inject()` writes to a virtual keyboard via `uinput`
  (or `xdotool key` on X11) so Chromium receives them as normal keystrokes.
- **WebRemoteBackend (later, the "project itself"):** a WebSocket endpoint
  `/remote` that accepts `{type:"key"|"mouse", ...}` messages and calls the
  same `inject()`. Because it reuses the identical injection path, adding it
  later means writing one backend + one WS route — nothing else changes.

A stub `/remote` route is included now (returns 501) to reserve the seam.

## Connectivity backends

- **WifiManager:** two modes. *Managed* (client): `nmcli` add/connect/forget
  profiles, store SSID+pass in config with last-used timestamp. *AP mode*:
  start `hostapd` + `dnsmasq` on `wlan0` (`PiellyBox-Setup`, IP 192.168.4.1)
  for pairing; the phone hits the control app's `/pair` page served from the
  same FastAPI process (bound to all interfaces only while in AP mode).
- **TailscaleManager:** first run `tailscale up --auth-key=… --hostname=piellybox
  --advertise-routes=` ; state persists in `/var/lib/tailscale`, so reboots just
  reconnect. Uses MagicDNS → home reachable by name.

## Config (`/etc/piellybox/config.yaml`)

```yaml
device_name: piellybox
jellyfin_url: http://jellyfin.mytailnet.ts.net:8096
tailscale:
  auth_key: ""            # one-time; cleared after first use
  hostname: piellybox
known_networks:           # SSID → {password, last_used}
  HomeOffice: { password: "…", last_used: "2026-11-03" }
setup_ap:
  ssid: PiellyBox-Setup
  ip: 192.168.4.1
```

## Failure handling / watchdog

`health-watchdog.service`: if WiFi drops, re-run scan + reconnect best known;
if `tailscaled` is down, restart it; if state stuck in an error branch > 30s,
surface a big-text diagnostics screen (current SSID, TS node status, home ping).

## Why not QEMU

QEMU's Raspberry Pi models do not emulate WiFi, HDMI-CEC, or hardware video
decode — the three things this device exists for. So we don't develop "in
QEMU → flash". Instead: all platform-agnostic code runs on any Linux box/VM;
the Pi-specific commands are thin wrappers unit-tested with mocks and verified
once on hardware. The supported deployment artifact is `scripts/install.sh`
run once on a freshly flashed Raspberry Pi OS; `scripts/build_image.sh`
(prebuilt full SD image) exists as an experimental convenience for multi-Pi
deploys and is not the canonical path.
