# PiellyBox — Usage Guide

How to set up, use, and maintain a PiellyBox day-to-day. (For *building* it, see
[`architecture.md`](architecture.md); for developing against the QEMU VM, see
[`development.md`](development.md).)

## 1. One-time setup

### Install on the Pi

Flash Raspberry Pi OS Lite (64-bit), boot once, then:

```bash
sudo curl -fsSL <your-repo>/scripts/install.sh | bash
```

The installer creates the `piellybox` service user, copies the app to
`/opt/piellybox`, drops `/etc/piellybox/config.yaml` (chmod 600), builds a venv,
enables HDMI-CEC, and starts the control + kiosk + watchdog services.

### Tell it where home is

The two hosts that matter — your Jellyfin server and its Tailscale name — are
set **once**, over SSH:

```bash
# from any machine on the same network as the Pi (or via tailscale):
ssh pi@<pi-address>

sudo /opt/piellybox/scripts/piellybox-config show        # current values
sudo /opt/piellybox/scripts/piellybox-config set jellyfin_url http://jellyfin.home.ts.net:8096
sudo /opt/piellybox/scripts/piellybox-config set home_node jellyfin
```

- **`jellyfin_url`** — where the kiosk goes when everything is up. Can also be
  changed later from the TV (status screen → *Edit server*) without SSH.
- **`home_node`** — the MagicDNS hostname of the node running Jellyfin. The app
  watches for it in `tailscale status`; if it comes online, PiellyBox hands off
  to Jellyfin automatically.

The one-time **Tailscale auth key** (`tailscale.auth_key` in
`/etc/piellybox/config.yaml`, from tailscale.com → admin → keys) is consumed on
first connect and cleared. Reboots just rejoin the tailnet — no key needed again.

### First boot with a new network

1. Power on. No known WiFi → **WiFi picker** appears (TV-remote navigable).
2. Pick the SSID → PiellyBox starts its `PiellyBox-Setup` hotspot; a QR code
   appears on screen.
3. Join the hotspot with your phone, scan the QR (or open
   `http://192.168.4.1/pair`), pick the target network, type its password on
   the phone's keyboard.
4. PiellyBox connects, starts Tailscale, waits for home — then Jellyfin opens
   fullscreen.

Every boot after that is one-touch: power on, wait for Jellyfin.

## 2. Day-to-day use

**TV remote (HDMI-CEC)** drives everything — no keyboard or mouse:

| Key | Action |
|---|---|
| ↑ / ↓ | Navigate lists (WiFi picker, status actions) |
| OK / Select | Choose / confirm |
| Back / Home | Return to the status screen from anywhere (incl. Jellyfin) |

**Status screen** — the escape hatch, always reachable via *Back/Home*:

```
PiellyBox
  ● WiFi        CoffeeShop_Guest
  ● Tailscale   online            ← home node reached
  ● Jellyfin    ok                ← /healthz answered
  [Re-pick network] [Edit server] [Diagnostics]
```

- **Re-pick network** — back to the WiFi picker.
- **Edit server** — change `jellyfin_url` from the TV (type it on a paired
  phone, see below).
- **Diagnostics** — current SSID, this device's tailnet IP, home-node and
  Jellyfin reachability.

### The URL banner (when the home name won't resolve)

Once PiellyBox has an assigned tailnet IP but can't reach your home node by
name, a banner appears across the top of every screen:

```
Jellyfin   http://jellyfin.home.ts.net:8096  ·  100.64.0.9
```

That URL is guaranteed to work (it's what you configured), so if
`home_node` DNS isn't resolving you can still get in — type it on a paired
phone, or note the IP and browse to `http://<that-IP>:8096`. The banner stays up
until PiellyBox hands off to Jellyfin.

## 3. Phone as mouse + keyboard

PiellyBox has no pointer of its own, so your phone is one: open the remote page
on any device on the **same network** as the Pi —

```
http://<pi-address>:8080/remote
```

(on a dev VM: `http://127.0.0.1:18080/remote?base=http://127.0.0.1:18080`)

- **Touchpad** — drag to move the cursor (an orange dot on the TV shows exactly
  where you're pointing), tap to click, two-finger / wheel for scroll.
- **⌨ Keys** button — virtual keyboard for typing (server URL, WiFi passwords).
  Full key events including Backspace/Enter/arrows.
- If the connection drops, the page shows an *offline* badge and reconnects by
  itself; the TV keeps working via CEC in the meantime.

Input lands through the same injection path as the TV remote (Chromium CDP
first, `xdotool` fallback), so both remotes can be used at once.

## 4. Maintenance & troubleshooting

| Symptom | What to do |
|---|---|
| Stuck on *Connecting…* | Status screen → *Diagnostics*. WiFi dot red → re-pick network. Tailscale dot red but WiFi green → check the home node is up (`tailscale status` from your laptop). |
| Banner shows but home stays offline | Home node down, or its MagicDNS name differs from `home_node`. Fix: `piellybox-config set home_node <correct-name>` — or use the URL in the banner directly. |
| Jellyfin dot red (TS online) | Server not answering `/healthz` at `jellyfin_url`. Status screen → *Edit server*, or `piellybox-config set jellyfin_url …` over SSH. |
| Forgot the Pi's address | It has a normal DHCP lease on whatever network it joined; check your router, or SSH via its tailnet name (`ssh pi@<hostname>.<tailnet>`). |
| Full reset of a bad state | `sudo systemctl restart piellybox-piellybox-control` — the state machine re-observes from zero. |
| Forget a saved network | Remove its entry under `known_networks:` in `/etc/piellybox/config.yaml`, restart the control service. |

**Useful SSH one-liners:**

```bash
sudo /opt/piellybox/scripts/piellybox-config show          # current hosts
journalctl -u piellybox-piellybox-control -f               # live app log
tailscale status                                            # tailnet view from the Pi
cat /etc/piellybox/config.yaml                              # full config (secrets inside)
```

`config.yaml` holds secrets (Tailscale key while unset, WiFi passwords) — it is
`chmod 600`; don't commit or paste it anywhere.

## 5. What the Pi only gives you

Everything above works in the QEMU dev VM too; the hardware-only pieces are
HDMI-CEC with a *real* TV remote (key codes can vary by brand — see
`hw/cec.md`), and Jellyfin video-decode performance. WiFi client↔AP switching
on the Pi's chip is exercised for real only on hardware.
