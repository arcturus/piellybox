# PiellyBox — Usage Guide

How to set up, use, and maintain a PiellyBox day-to-day. (For *building* it, see
[`architecture.md`](architecture.md); for developing against the QEMU VM, see
[`development.md`](development.md).)

## 1. One-time setup

### Install on the Pi

Flash Raspberry Pi OS **with desktop** (64-bit; not Lite — the kiosk needs X11
for `xdotool`), boot once with network access, then run the installer from a
checkout (there is no `curl … | bash` path):

```bash
git clone <your-repo> piellybox && cd piellybox && sudo ./scripts/install.sh
```

The installer creates the `piellybox` service user, copies the app to
`/opt/piellybox`, drops `/etc/piellybox/config.yaml` (chmod 600), builds a venv,
enables HDMI-CEC, and starts the `piellybox-control`, `piellybox-kiosk` and
`piellybox-watchdog` services.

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
  matches it against the peer HostName / DNSName in `tailscale status --json`;
  once that node is online and Jellyfin answers, PiellyBox hands off to
  Jellyfin automatically.

The one-time **Tailscale auth key** (`tailscale.auth_key` in
`/etc/piellybox/config.yaml`, from tailscale.com → admin → keys) is used
automatically once WiFi is up and Tailscale is down, then cleared from the file.
Reboots just rejoin the tailnet — no key needed again. (The control app reads
the file at start; `piellybox-config set …` restarts it for you.)

### First boot with a new network

1. Power on. No known WiFi → **WiFi picker** appears (TV-remote navigable).
2. Pick the SSID. An open network connects directly. A new secured one →
   PiellyBox starts its `PiellyBox-Setup` hotspot (WPA2); a QR code and the
   hotspot password (`piellyboxsetup` by default) appear on screen.
3. Join the hotspot with your phone, scan the QR (or open
   `http://192.168.4.1:8080/pair`), pick the target network, type its password
   on the phone's keyboard. The phone is told to check the TV: the box drops
   the hotspot to join the network, so the result shows there.
4. PiellyBox connects, starts Tailscale, waits for home — then Jellyfin opens
   fullscreen.

The hotspot password is set in `/etc/piellybox/hostapd.conf` (`wpa_passphrase`)
and mirrored in `config.yaml` (`setup_ap.passphrase`), which is what the TV
displays — change both together.

Every boot after that is one-touch: power on, wait for Jellyfin.

## 2. Day-to-day use

**TV remote (HDMI-CEC)** drives the PiellyBox screens — no keyboard or mouse
(the CEC key mapping is not yet verified on a real TV, see `hw/cec.md`):

| Key | Action |
|---|---|
| ↑ / ↓ | Navigate lists (WiFi picker, status actions) |
| OK / Select | Choose / confirm; retry on the error screen |
| Back / Exit | Leave the re-pick picker; cancel phone pairing |

Once Jellyfin has opened, Back/Home does **not** return to the PiellyBox UI
(not implemented).

**Status screen** — shown while WiFi is up and the home link is coming up:

```
PiellyBox
  ● WiFi        CoffeeShop_Guest
  ● Tailscale   online            ← home node reached
  ● Jellyfin    ok                ← /health answered
  [Re-pick network] [Edit server] [Diagnostics]
```

- **Re-pick network** — back to the WiFi picker, even while connected.
- **Edit server** — change `jellyfin_url` from the TV (opens a URL prompt).
- **Diagnostics** — current SSID, Tailscale up, this device's tailnet IP,
  home-node and Jellyfin reachability.

If the link is not up after 60 s the **error screen** names the failing step;
it stays until that step recovers or you press OK to retry.

### The URL banner

Once PiellyBox has an assigned tailnet IP, a banner appears across the top of
every PiellyBox screen:

```
Jellyfin   http://jellyfin.home.ts.net:8096  ·  100.64.0.9
```

The URL is the `jellyfin_url` you configured, and the address after it is this
PiellyBox's own tailnet IP (not the server's) — handy for checking the box is
on the tailnet or for SSH. If the handoff doesn't happen, you can try the URL
from another device on your tailnet. The banner stays up until PiellyBox hands
off to Jellyfin.

## 3. Phone as mouse + keyboard

PiellyBox has no pointer of its own, so your phone is one: open the remote page
on any device on the **same network** as the Pi —

```
http://<pi-address>:8080/remote
```

(on a dev VM: `http://127.0.0.1:18080/remote?base=http://127.0.0.1:18080`)

- **Touchpad** — drag to move the cursor (an orange dot on the TV shows exactly
  where you're pointing), tap to click, mouse wheel or the *Scroll* button for
  scroll; *Click* / *Right* buttons click at the cursor.
- **⌨ Keys** button — virtual keyboard for typing (e.g. the Jellyfin login
  form): letters, digits, a few symbols, Shift, Space, Backspace and Enter.
- If the connection drops, the page shows an *offline* / *reconnecting* badge
  and reconnects by itself; the TV keeps working via CEC in the meantime.

Phone input is injected through Chromium CDP first (`xdotool` fallback); the TV
remote's keys go through `xdotool`. Both remotes can be used at once.

The control app listens on all interfaces (`0.0.0.0:8080`) and has **no
authentication**: anyone on the same network as the Pi can open the remote or
call the API. Only use it on networks you trust.

## 4. Maintenance & troubleshooting

| Symptom | What to do |
|---|---|
| Stuck on the status screen / error screen | Status screen → *Diagnostics*; the error screen (after 60 s) names the failing step. WiFi wrong → *Re-pick network*. Tailscale dot red but WiFi green → check the home node is up (`tailscale status` from your laptop). |
| Banner shows but home stays offline | Home node down, or its MagicDNS name differs from `home_node`. Fix: `piellybox-config set home_node <correct-name>` — or try the URL in the banner from another device on your tailnet. |
| Jellyfin dot red (TS online) | Server not answering `GET /health` at `jellyfin_url`. Status screen → *Edit server*, or `piellybox-config set jellyfin_url …` over SSH. |
| Forgot the Pi's address | It has a normal DHCP lease on whatever network it joined; check your router, or SSH via its tailnet name (`ssh pi@<hostname>.<tailnet>`). |
| Full reset of a bad state | `sudo systemctl restart piellybox-control` — the state machine re-observes from zero. |
| Forget a saved network | Remove its entry under `known_networks:` in `/etc/piellybox/config.yaml`, delete its NetworkManager profile (`sudo nmcli connection delete id <ssid>` — the watchdog reconnects saved profiles), restart the control service. |

**Useful SSH one-liners:**

```bash
sudo /opt/piellybox/scripts/piellybox-config show          # current hosts
journalctl -u piellybox-control -f                         # live app log
tailscale status                                            # tailnet view from the Pi
sudo cat /etc/piellybox/config.yaml                         # full config (secrets inside)
```

`config.yaml` holds secrets (Tailscale key until it is used, WiFi passwords) — it is
`chmod 600`; don't commit or paste it anywhere.

## 5. What the Pi only gives you

The screens, the pairing page and the phone remote also run in the QEMU dev
VM, but there the app runs with fake WiFi/Tailscale and the installer, the
systemd units and the hotspot are not exercised. Hardware-only pieces are
HDMI-CEC with a *real* TV remote (not yet verified; key names can vary by
brand — see `hw/cec.md`), and Jellyfin video-decode performance. WiFi
client↔AP switching on the Pi's chip is exercised for real only on hardware.
