# PiellyBox — Usage Guide

How to set up, use, and maintain a PiellyBox day-to-day. (For *building* it, see
[`architecture.md`](architecture.md); for developing against the QEMU VM, see
[`development.md`](development.md).)

## 1. One-time setup

### Install on the Pi

There are two ways onto a Pi; both end up running the same
`scripts/install.sh`. **On a real Pi it has only run from a checkout**, not
piped and not from the image.

#### Option A — install by downloading

Flash **Raspberry Pi OS Lite (64-bit)** (no desktop needed: the kiosk starts
its own bare X session), boot once with network access, then run the installer
from a checkout, or download it, read it, and run it:

```bash
# from a checkout
git clone https://github.com/arcturus/piellybox && cd piellybox && sudo ./scripts/install.sh

# or without a checkout: download, read, run — the same tag or commit for the
# script and for the source it fetches (no release is tagged yet, so this takes
# main; a commit you have looked at works too)
REF=main
curl -fsSLo install.sh "https://raw.githubusercontent.com/arcturus/piellybox/$REF/scripts/install.sh"
less install.sh
sudo PIELLYBOX_REF="$REF" bash install.sh

# or piped, if you trust that ref without reading it
curl -fsSL "https://raw.githubusercontent.com/arcturus/piellybox/$REF/scripts/install.sh" \
  | sudo PIELLYBOX_REF="$REF" bash
```

A piped download that is cut short runs nothing: the whole script is one
function called on its last line.

| Variable | Meaning |
|---|---|
| `PIELLYBOX_REPO` | repo URL to download from when not run from a checkout (default `https://github.com/arcturus/piellybox`) |
| `PIELLYBOX_REF` | branch, tag or commit to download (default `main`); `refs/heads/<branch>` or `refs/tags/<tag>` when a branch and a tag share a name |
| `PIELLYBOX_TARBALL` | full URL of a source tarball (overrides `PIELLYBOX_REPO`/`PIELLYBOX_REF`) |
| `PIELLYBOX_CONFIG` | path of a ready-made `config.yaml` to install instead of the example (ignored if `/etc/piellybox/config.yaml` already exists) |

The installer installs the packages (bare Xorg + xinit + xauth, Chromium,
NetworkManager, hostapd, dnsmasq, Tailscale from its own apt repo, cec-utils,
xdotool, PipeWire), creates two service users — `piellybox` for the control
app (home `/var/lib/piellybox`) and `piellybox-kiosk` for Xorg and Chromium
(home `/var/lib/piellybox-kiosk`, where the Chromium profile with the
Jellyfin login lives) — copies the app to `/opt/piellybox` and builds its venv
there, both owned by root and read-only to the service users, drops
`/etc/piellybox/config.yaml` (readable by `piellybox` only, chmod 600),
writes `/etc/sudoers.d/piellybox` (the hotspot units, `nmcli radio wifi on` and
two root-owned wrappers for WiFi and Tailscale changes; the kiosk user gets
none), sets Chromium policies that keep save-password and permission prompts off
the TV, sends sound over HDMI only (`dtparam=audio=off`: the headphone jack is
turned off after the next reboot), allows the kiosk service to start the X server, sets
the WiFi country from `wifi_country` — only when the config names one;
otherwise it keeps the country the system already has (e.g. chosen in
Raspberry Pi Imager) and writes it into `wifi_country` — enables HDMI-CEC,
links `piellybox-config` into `/usr/local/bin`, and enables and starts the
`piellybox-control`, `piellybox-kiosk` and `piellybox-watchdog` services.

Re-running the installer is safe: it refreshes the code and units and leaves an
existing `config.yaml` untouched.

**Upgrading a box installed before the kiosk had its own user** (code in
`/opt/piellybox` owned by `piellybox`): run the installer again, the same way
as above. It stops the kiosk and the control app while it works (the TV goes
blank for a few minutes), builds the venv again, moves `piellybox`'s home to
`/var/lib/piellybox`, creates `piellybox-kiosk` and moves the Chromium profile
(so Jellyfin stays logged in) and the sound settings from `/opt/piellybox` to
`/var/lib/piellybox-kiosk`; other leftovers of the old home go to
`/var/backups/piellybox-old-home` (root only; delete it once the box works).
The config, the saved WiFi networks and Tailscale's login are kept. If it
stops with "could not move piellybox's home", a `piellybox` process was still
running: stop it (`sudo pkill -u piellybox`) and run the installer again.
Done on one real box so far: the Jellyfin login and the sound survived.

#### Option B — flashable image

Build an SD-card image on a Linux build box (needs root for `losetup`/`mount`,
about 8 GB free, and network):

```bash
sudo [VAR=value …] scripts/build_image.sh [output.img]
# e.g.
sudo JELLYFIN_URL=http://jellyfin.<tailnet>.ts.net:8096 HOME_NODE=jellyfin \
     TS_AUTHKEY=tskey-auth-… WIFI_COUNTRY=ES \
     WIFI_SSID=MyWifi WIFI_PASSWORD=secret \
     PI_USER=pi PI_PASSWORD=changeme \
     scripts/build_image.sh
# default output: dist/piellybox-rpi-<date>.img (+ SHA256SUMS next to it); flash it:
sudo dd if=dist/piellybox-rpi-<date>.img of=/dev/sdX bs=4M status=progress && sync
```

The script downloads the current official Raspberry Pi OS Lite (64-bit) image
(checked against the sha256 from the official image list), copies the PiellyBox source to `/opt/piellybox-src` and
enables a first-boot unit. Optional settings, given as environment variables:

| Variable | Effect |
|---|---|
| `JELLYFIN_URL` | sets `jellyfin_url` |
| `JELLYFIN_ADDRESS` | sets `jellyfin_address` (an IP address; see [Jellyfin name that only resolves at home](#jellyfin-name-that-only-resolves-at-home)) |
| `HOME_NODE` | sets `tailscale.home_node` |
| `TS_AUTHKEY` | sets `tailscale.auth_key` |
| `WIFI_COUNTRY` | sets `wifi_country` (2 letters) |
| `WIFI_SSID` / `WIFI_PASSWORD` | a network to join on first boot; also stored under `known_networks` |
| `PI_USER` / `PI_PASSWORD` | create a login user and enable SSH (`PI_USER` requires `PI_PASSWORD`); without them the script sets up no login user and no SSH |

These end up in **`piellybox.yaml` on the SD card's boot partition**. That
partition is FAT, so after flashing you can open the card on any PC and edit
the file (`jellyfin_url`, `tailscale.auth_key`, `wifi_country`, …) before the
first boot.

**First boot needs internet** — Ethernet, or the WiFi given as `WIFI_SSID` —
because it installs packages. `piellybox-firstboot.service` runs
`/opt/piellybox-src/firstboot.sh`, which waits for a network (up to about
10 minutes), then runs the same `scripts/install.sh` as option A with
`piellybox.yaml` as its config. If there is no network or the install fails it
is retried on every boot until it succeeds; then `piellybox.yaml` is deleted
from the boot partition (the config now lives in `/etc/piellybox/config.yaml`)
and the PiellyBox UI appears on the TV.

### Tell it where home is

The two hosts that matter — your Jellyfin server and its Tailscale name — are
set **once**, over SSH:

```bash
# from any machine on the same network as the Pi (or via tailscale):
ssh <user>@<pi-address>

sudo piellybox-config show        # current values
sudo piellybox-config setup       # interactive: asks for each value below in turn

# or one by one:
sudo piellybox-config set jellyfin_url http://jellyfin.home.ts.net:8096
sudo piellybox-config set home_node jellyfin
sudo piellybox-config set ts_auth_key tskey-auth-…
sudo piellybox-config set wifi_country ES
```

(With a flashable image you can preseed all of this instead — see option B.)

- **`jellyfin_url`** — where the kiosk goes when everything is up. Can also be
  changed later from the TV (status screen → *Edit server*) without SSH.
- **`jellyfin_address`** (optional) — only if the name in `jellyfin_url` does
  not resolve from the box; see
  [Jellyfin name that only resolves at home](#jellyfin-name-that-only-resolves-at-home).
- **`home_node`** — the MagicDNS hostname of the node running Jellyfin. The app
  matches it against the peer HostName / DNSName in `tailscale status --json`;
  once that node is online and Jellyfin answers, PiellyBox hands off to
  Jellyfin automatically.

- **`ts_auth_key`** — the one-time **Tailscale auth key** (`tailscale.auth_key`
  in `/etc/piellybox/config.yaml`, from tailscale.com → admin → keys). It is
  used automatically once WiFi is up and Tailscale is down, then cleared from
  the file. Reboots just rejoin the tailnet — no key needed again.
- **`wifi_country`** — the 2-letter country code of where the box is used
  (WiFi regulatory domain). Empty by default: `install.sh` then keeps the
  country the system already has (set in Raspberry Pi Imager, for example)
  and records it here. Set it when the box moves to another country.
  Installs made before this change copied `US` from the example file; if
  that is not where the box is, set the right one.

(The control app reads the file at start; `piellybox-config set …` restarts it
for you. All settings: [Changing settings](#changing-settings).)

### Jellyfin name that only resolves at home

Symptom: Tailscale is green, Jellyfin stays red, and on the Pi
`getent hosts <jellyfin host>` prints nothing (or `curl` says *Resolving timed
out*). Typical cause: your tailnet's split DNS sends that domain to a DNS
server on your home LAN (e.g. `192.168.1.2`), which the box cannot reach —
PiellyBox joins the tailnet with `--accept-routes=false`, so it does not use
subnet routes (a travel box must not send a hotel's `192.168.1.x` into the
tailnet).

If the machine serving Jellyfin (or its reverse proxy) answers on its tailnet
address, pin the name to that address:

```bash
sudo piellybox-config set jellyfin_address 100.x.y.z   # its IP in `tailscale status`
```

The control app's health check and the kiosk's Chromium
(`--host-resolver-rules`) then connect to that IP for the host in
`jellyfin_url`, without a DNS lookup; the URL is kept, so HTTPS still checks
the certificate for the real name. Nothing else on the box (or your tailnet)
changes. Check first from a tailnet machine that it answers there:
`curl --resolve <host>:443:100.x.y.z https://<host>/health`. `""` turns the
pin off. Changing the server's host from the TV (*Edit server*) clears the pin.

### First boot with a new network

1. Power on. No known WiFi → **WiFi picker** appears (TV-remote navigable).
   A network the Pi already has a saved WiFi profile for — e.g. the one given
   to Raspberry Pi Imager — counts as known: the boot screen waits for it
   (up to 60 s) instead of showing the picker.
2. Pick the SSID. An open network, or one marked *known* (paired before, or
   with a saved WiFi profile on the Pi), connects directly. A new secured one →
   PiellyBox starts its `PiellyBox-Setup` hotspot (WPA2) and the TV shows the
   **phone setup screen**.
   **If nothing is pressed** on the picker for 60 s (`setup_ap.auto_start`) —
   for example because the TV remote does not reach the box over HDMI-CEC —
   the box starts the hotspot by itself and shows the same screen, so a phone
   can set it up. Any key on the TV remote, a tap on the phone remote, or a key
   on a USB keyboard starts the 60 s over (it does not cancel it); the picker
   says so at the bottom. The same happens on a WiFi error screen (wrong
   password, network not found) when nothing is pressed. Not while the box is
   online (re-picking a network from the status screen never starts it).
3. The phone setup screen has two steps, each with a QR code:
   **1 — join this box's WiFi**: scan the first code with the phone's camera to
   join the hotspot without typing (Android and iOS cameras read WiFi codes),
   or join `PiellyBox-Setup` by hand with the password shown in large letters
   under it. **2 — open the setup page**: scan the second code — it also
   carries a one-time pairing code, so scanning it is all the phone needs to
   be let in — or open `http://192.168.4.1:8080/pair` and type the 6-digit
   code shown under the address. Pick the target network, type its password
   on the phone's keyboard. The phone is told to check the TV: the box drops
   the hotspot to join the network, so the result shows there.
   *Back* on the TV remote cancels and returns to the picker.
   *Remember this network* on (default): the password is stored in
   `config.yaml` and NetworkManager keeps a profile, so the box rejoins it
   after reboots. Off: the password is used for this one connect and nothing
   is saved — no `known_networks` entry and no NetworkManager profile on disk
   (an in-memory one only, gone after a reboot).
4. PiellyBox connects, starts Tailscale, waits for home — then Jellyfin opens
   fullscreen. (If the network has a sign-in page, that comes first — see
   [WiFi with a sign-in page](#wifi-with-a-sign-in-page-captive-portals).)
   Right after the hotspot goes down the network is often not in the box's
   scan list yet: it keeps retrying for up to 60 s. If the network turns the
   password down, the TV says **wrong password** (usually within about
   20 s) and stops trying; press OK and pick the network again to type a new
   password on the phone. A password that never worked is not kept, even with
   *Remember* on. If the network never shows up, the TV says **network not
   found** after 60 s.

A hotspot nobody uses — no key pressed and no phone on the setup page — is
stopped after 10 minutes (`setup_ap.idle_stop`); the box then looks for known
networks again (so it rejoins your home WiFi when that comes back), and starts
the hotspot again after another quiet minute if there is still none. A phone
with the setup page open keeps it up.

**After a power cut or a router reboot.** A box that already knows a network
(paired before, or a WiFi profile from Raspberry Pi Imager) can boot faster
than the router, or lose it while it restarts, and land on the picker. If
nothing is pressed the hotspot starts after 60 s as above, but a hotspot that
started *by itself* on such a box is stopped after 2 minutes if nobody uses
it: no key pressed, no phone joined it, no phone opened a page. The box then
looks for its networks again and rejoins as soon as the router is back. The
trade-off: while the router stays down the box alternates — about a minute
looking for networks, then 2 minutes of hotspot — so rejoining can take up
to about 3 minutes after the router is back (it would be up to 11 minutes
without this), and a phone has to join the hotspot within those 2 minutes
(joining it, or pressing any key, keeps it up for the full 10). A hotspot
picked on the TV, and one on a box with no known networks, keep the full
10 minutes. Not yet verified on a Pi; "a phone joined" is read from the
hotspot's DHCP leases (`/run/piellybox/dnsmasq.leases`), and where that file
cannot be read only a key press or a page request counts.

The hotspot's name, password and address come from `setup_ap.*` in
`/etc/piellybox/config.yaml` — the one place they are set, used both for what
the TV displays and for the hotspot itself (see
[Changing settings](#changing-settings)). **Every box has its own hotspot
password**: `install.sh` makes a random one when it installs the box (for the
flashable image: on its first boot), from lowercase letters and digits without
look-alikes (no `0`/`o`, `1`/`l`/`i`), like `k7wq-3hzp-c9ma`. It is never baked
into an image, and a re-install keeps it — and any password you set yourself,
and an open hotspot (`passphrase: ""`). A box upgraded from a version that
used the old shared default passphrase gets a new one on the next
`install.sh` run (the installer says so). If `config.yaml` has none at all,
the control app makes one when it starts. To see it: the TV's setup screen, or
`sudo piellybox-config show`. To make a new one:
`sudo piellybox-config new-ap-passphrase`. Only the TV's own page can read it
from the control app (`GET /api/config` leaves it out for every other caller:
phones, the LAN, the tailnet, and other sites' pages in the kiosk).

*Checked on a real Pi with an Android phone:* the automatic hotspot start,
joining by the WiFi QR code, the wrong-password message and trying again.
*Not yet verified there:* an iPhone, the *network not found* message, and the
stop of an unused hotspot (tests and the dev environment only).

Every boot after that is one-touch: power on, wait for Jellyfin.

### Changing settings

**`/etc/piellybox/config.yaml` is the single source of truth.** There are no
separate hostapd/dnsmasq files to edit: the hotspot's configuration is
generated from `config.yaml` each time the hotspot starts.

Two ways to change a setting:

1. **`piellybox-config`** (validates the value, writes the file, restarts the
   control app):

   ```bash
   sudo piellybox-config show
   sudo piellybox-config set <key> <value>
   sudo piellybox-config setup     # interactive, all the usual keys at once
   ```

   `setup` asks for the Jellyfin URL, an optional IP address for its host
   (`none` clears it), the home node name, the Tailscale auth key and the WiFi
   country (and, if you say yes, the hotspot name, password — `new` makes a
   random one — and how long the picker waits before starting it).
   Enter keeps the current value, an invalid answer is asked again, and
   everything is written in one go with a single restart of the control app.

   | Key | `config.yaml` field | Notes |
   |---|---|---|
   | `jellyfin_url` | `jellyfin_url` | must start with `http://` or `https://` |
   | `jellyfin_address` | `jellyfin_address` | optional IP address for the URL's host, used instead of DNS; `""` = normal DNS. Changing it also restarts the kiosk |
   | `home_node` | `tailscale.home_node` | Tailscale host name of the Jellyfin node |
   | `ts_auth_key` | `tailscale.auth_key` | one-time key; cleared after use |
   | `wifi_country` | `wifi_country` | 2-letter country code (`NO` works unquoted); `""` = keep the system's |
   | `ap_ssid` | `setup_ap.ssid` | hotspot name, 1–32 bytes |
   | `ap_passphrase` | `setup_ap.passphrase` | 8–63 ASCII characters, or `""` for an **open** hotspot. `sudo piellybox-config new-ap-passphrase` makes a new random one (and prints it). A new value restarts a hotspot that is up |
   | `ap_auto_start` | `setup_ap.auto_start` | seconds without any input on the picker / a WiFi error screen before the hotspot starts by itself; `0` = never (default 60) |
   | `ap_idle_stop` | `setup_ap.idle_stop` | seconds an unused hotspot stays up before the box looks for networks again; `0` = until cancelled (default 600) |
   | `portal_probe_url` | `portal_probe_url` | captive-portal check: a plain `http://` URL that answers `204 No Content` (`https://` is rejected); `""` turns detection off. Not asked by `setup` |
   | `return_key` | `kiosk.return_key` | TV-remote key from Jellyfin to the PiellyBox menu and back: `home` (default), `back_long`, `red`, `green`, `yellow`, `blue` ([Getting back to the PiellyBox menu](#getting-back-to-the-piellybox-menu-from-jellyfin)). Not asked by `setup` |
   | `auto_return` | `kiosk.auto_return` | seconds without a connection while Jellyfin is on screen before the TV shows the PiellyBox screen; `0` = never (default 15). Not asked by `setup` |

   `show` also prints `ts_hostname` (`tailscale.hostname`), which has no `set`
   key. Phone pairing (`require_pairing`) has its own commands:
   `sudo piellybox-config pairing [on|off]`, `sudo piellybox-config phones`
   (the paired phones and their ids), `sudo piellybox-config forget-phone
   <id>` and `sudo piellybox-config forget-phones` (see
   [Phone as mouse + keyboard](#3-phone-as-mouse--keyboard)).

2. **Edit the file** (`sudo nano /etc/piellybox/config.yaml`), then
   `sudo systemctl restart piellybox-control`. This is the only way to change
   `device_name`, `tailscale.hostname`, `setup_ap.ip`, `setup_ap.interface`
   and `setup_ap.channel`. Restart right after editing: the running app
   rewrites the file from its own copy whenever it saves (e.g. after pairing a
   network), which would drop your edit.

When changes take effect:

- `jellyfin_url`, `home_node`, the auth key, `portal_probe_url`, `kiosk.*` —
  when the control app restarts.
- Hotspot settings (`setup_ap.*`, and `wifi_country` for the hotspot) — **the
  next time the hotspot starts**; what the TV shows is read when the control
  app starts.
- `wifi_country` as the system's WiFi regulatory domain is applied by
  `install.sh` and by `piellybox-config set wifi_country`; after a hand edit
  of the file, use one of those to apply it.

The full list of keys and what reads each one is in
[`architecture.md`](architecture.md#configuration-single-source-of-truth).

## 2. Day-to-day use

### What happens at power-on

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

### The TV remote

**TV remote (HDMI-CEC)** drives the PiellyBox screens and Jellyfin — no
keyboard or mouse. Turn CEC on in the TV's settings (Sony *BRAVIA Sync*,
Samsung *Anynet+*, LG *SimpLink*, Panasonic *VIERA Link*, …) and use the Pi's HDMI0 port. When the box
starts, it makes itself the TV's active input (the TV switches to it): TVs only
send remote keys to the active input. Arrows and OK have been seen working on
two real TVs so far (a Sony and a Panasonic), Back on the Panasonic; which
other keys arrive depends on the TV — see
[`hw/cec.md`](../hw/cec.md). In Jellyfin, set *Settings → Display → Display
mode* to **TV**, or the arrows only scroll the page.

| Key | Action |
|---|---|
| ↑ / ↓ | Navigate lists (WiFi picker); change row when the buttons take two |
| ← / → | Move between the buttons (PiellyBox menu, status and "This WiFi needs sign-in" screens) |
| OK / Select | Choose / confirm; retry on the error screen |
| Back / Exit | Leave the re-pick picker; cancel phone pairing; on the PiellyBox menu: back to Jellyfin. In Jellyfin: Jellyfin's own Back |
| (nothing, 60 s) | On the picker while offline: the phone setup hotspot starts by itself |
| Home | Leave a network's sign-in page and return to the PiellyBox screen |
| Home (the *return key*) | In Jellyfin: open the PiellyBox menu. On the menu: back to Jellyfin |

Your Jellyfin login is kept across reboots: the kiosk's Chromium uses a
persistent profile, not incognito.

### Getting back to the PiellyBox menu from Jellyfin

After a boot the box goes straight to Jellyfin, as before. To reach the
status screen, *Re-pick network*, *Edit server* or *Diagnostics* while
Jellyfin is on the TV:

- **TV remote:** press **Home** (the key the TV sends as *Root Menu*). The
  TV shows the PiellyBox menu: the status dots and *Back to Jellyfin*,
  *Re-pick network*, *Edit server*, *Diagnostics*, *Pair a phone*, *Paired
  phones*. It stays up until you choose something.
- **Phone remote:** tap **⌂ PiellyBox menu on the TV** under the page's
  header (or **Home** on the ✚ Pad). While the box is not connected the
  button only brings the PiellyBox screen back to the TV, if Jellyfin is
  still on it: that screen already says what is wrong, and the box goes on
  to Jellyfin by itself once the connection is back.

![the PiellyBox menu over Jellyfin, Back to Jellyfin selected](screenshots/menu.png)

<img src="screenshots/remote-menu.png" alt="phone remote with the PiellyBox menu button" width="300">

*Dev-environment captures (`bash dev/dev.sh return-shots`: fake WiFi and
Tailscale, a stand-in for Jellyfin, Home sent through the fake cec-client),
not a real TV.*

Back to Jellyfin: **Back** or **Home** on the TV remote, OK on **Back to
Jellyfin**, or **▶ Back to Jellyfin on the TV** on the phone. Jellyfin
should open still logged in (the kiosk keeps its browser profile). Pressing Home while "Launching Jellyfin…" is on screen keeps
the menu instead. *Re-pick network* ends the menu: once the box is connected
again it goes on to Jellyfin by itself. Leaving Jellyfin stops whatever is
playing; where it resumes is up to Jellyfin.

Plain **Back** is never taken: inside Jellyfin it is always Jellyfin's Back.

**If Home does nothing in Jellyfin, or opens the TV's own menu:** many TVs
keep Home for themselves and never pass it to the box (a Panasonic does this).
Pick another key in `config.yaml`
(`kiosk.return_key`), for example:

```bash
sudo piellybox-config set return_key back_long   # hold Back for a second
sudo piellybox-config set return_key red         # or green / yellow / blue
sudo piellybox-config set return_key home        # the default again
```

With `back_long`, a short Back still reaches Jellyfin (it is sent when you let
go of the key); holding it for about a second opens the menu, and from the
menu goes back. [`hw/cec.md`](../hw/cec.md) shows how to see which keys your
TV sends. The phone button works whatever the key. **On real TVs:** `red`
works on a Panasonic, which keeps Home; it breaks a held Back in two, so
`back_long` can send Jellyfin a Back before the menu opens. Whether a Sony
BRAVIA passes Home on is unknown.

**When the connection drops while Jellyfin is on screen** (WiFi lost,
Tailscale down, the home server off): after `kiosk.auto_return` seconds
(default 15) of that, the TV switches from Jellyfin to the PiellyBox screen
that says what is wrong — the status screen, the WiFi picker or the error
screen. A drop shorter than that (one missed check) leaves Jellyfin alone.
When the connection is back, the box goes back to Jellyfin by itself.
`sudo piellybox-config set auto_return 0` turns this off (Jellyfin then stays
on screen, showing its own errors); a hotel sign-in page that comes back
still switches at once.

![the status screen the TV returns to when Jellyfin stops answering](screenshots/auto-return.png)

*Dev-environment capture: the Jellyfin stand-in stopped answering `/health`;
15 s later the box left it for this screen by itself.*

**Status screen** — shown while WiFi is up and the home link is coming up,
and as the PiellyBox menu (with *Back to Jellyfin* first) when you return
from Jellyfin:

```
PiellyBox
  ● WiFi                 CoffeeShop_Guest
  ● Tailscale            connected        ← or: down / key expired: needs re-login / …
  ● Home node (jellyfin) online           ← the home_node peer is online
  ● Jellyfin             ok               ← /health answered
  [Re-pick network] [Edit server] [Diagnostics]
```

- **Re-pick network** — back to the WiFi picker, even while connected.
- **Edit server** — change `jellyfin_url` from the TV (opens a URL prompt).
- **Diagnostics** — current SSID, Tailscale up (and why not, when it is a
  login problem), this device's tailnet IP, home node name and whether it is
  online, Jellyfin reachability, and any settings `config.yaml` had that could
  not be used.

If the link is not up after 60 s the **error screen** names the failing step;
it stays until that step recovers or you press OK to retry. An expired
Tailscale key is shown at once (*tailscale key expired*), with what to do —
see [Tailscale key expiry](#tailscale-key-expiry). OK (*Retry*) also lets the
box try a configured auth key once more, so a first join that failed (for
example before the network had given the box an address) does not need a
restart.

**Settings problem bar** — when `/etc/piellybox/config.yaml` has a setting the
box cannot use (a channel of `6a`, `tailscale: x`, a URL without `http://`,
…), the box still starts: it uses the default for that setting, and a bar at
the bottom of every PiellyBox screen says how many settings were ignored and
shows the first one (*Diagnostics* lists them all; so does
`journalctl -u piellybox-control`). Fix the file, or set the value with
`piellybox-config`, and the control app restarts without the bar. The bar is
not visible once Jellyfin is on screen.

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

### WiFi with a sign-in page (captive portals)

Hotel, café and airport networks often let a device join and then block the
internet until someone completes a web page. PiellyBox detects this and shows
that page on the TV. **This has so far only been run against a simulated portal
in the dev environment — not on a real captive-portal network or a real Pi.**

What you see: a few seconds after the box joins the network, the TV shows
**"This WiFi needs sign-in"** with the network name, three actions and a QR
code / address for the phone remote. There is no timeout on this screen.

| Action | What it does |
|---|---|
| **Open sign-in page** | shows the network's own sign-in page on the TV |
| **Pick another network** | opens the WiFi picker (Back returns here) |
| **Check again** | re-checks the network now; if it still needs sign-in the screen says so, otherwise the box carries on |

What to do:

1. Put your phone on the **same WiFi** and scan the QR on the TV — that opens
   the [phone remote](#3-phone-as-mouse--keyboard) and pairs the phone (or
   type the address shown under it, then the code under that). The phone may ask you to sign
   in to the network first; that sign-in is the phone's own and does not
   cover the box.
2. Choose **Open sign-in page** with the TV remote (←/→, OK), or tap **Show
   sign-in page on TV** on the phone remote.
3. Fill the page in from the phone: drag to move the pointer, tap to click
   fields, checkboxes and buttons, *⌨ Keys* to type.
4. Submit it. Within a few seconds the box notices the network is open, puts
   its own screen back on the TV and carries on to Tailscale and Jellyfin by
   itself.

*TV remote only:* you can open the sign-in page and leave it again, but the TV
remote has no pointer and cannot type, so in practice a page with a form needs
the phone.

**Leaving the sign-in page without signing in:** press **Home** on the TV
remote, or tap **Back to PiellyBox** on the phone remote. You are back on the
"This WiFi needs sign-in" screen and can pick another network from there.

**When the sign-in runs out** (many networks ask again after some hours or a
day): the box goes back to the "needs sign-in" state instead of the "Can't
reach home" error. If the PiellyBox screens are showing, the sign-in screen
appears and you repeat the steps above. If Jellyfin is on the TV at that
moment, playback stops loading and, a few seconds later, the box replaces
Jellyfin with the sign-in screen by itself; after signing in it goes back to
Jellyfin.

**Not supported:**

- WPA-Enterprise / 802.1X networks (user name + password at the WiFi level).
- Portals that need an app rather than a web page.
- Networks that block VPNs: sign-in works, but Tailscale still cannot connect
  and after 60 s the box shows the normal "Can't reach home" error.
- Accepting terms or filling in the form for you — you always do it yourself.
- Reusing another device's sign-in (MAC cloning).
- The phone remote needs the phone to reach the box over the WiFi. On a
  network that keeps guests' devices apart from each other it will not load,
  and then the form cannot be filled in.

**Turning detection off, or using another test address.** To detect a portal
the box asks `portal_probe_url` (by default
`http://connectivitycheck.gstatic.com/generate_204`) over plain HTTP and
expects an empty "204" answer; a redirect or a page instead means a portal. If
a network blocks or rewrites that address, change it or turn detection off
(the box then behaves as it did before: Tailscale is tried straight away):

```bash
sudo piellybox-config set portal_probe_url http://<another-host>/generate_204
sudo piellybox-config set portal_probe_url ""     # detection off
```

The URL must be `http://` — a portal cannot intercept `https`, so an `https`
address would never detect one. You can also edit `portal_probe_url:` in
`/etc/piellybox/config.yaml` and restart the control app
([Changing settings](#changing-settings)).

## 3. Phone as mouse + keyboard

PiellyBox has no pointer of its own, so your phone is one: open the remote page
on any device on the **same network** as the Pi —

```
http://<pi-address>:8080/remote
```

(on a dev VM: `http://127.0.0.1:18080/remote?base=http://127.0.0.1:18080`)

**Pairing (once per phone).** The first time, the page asks for the 6-digit
code shown on the TV. Where the TV shows it:

- on the phone setup (hotspot) screen and the "This WiFi needs sign-in"
  screen, inside the QR codes — scanning one pairs the phone without typing;
- on the status screen: **Pair a phone** opens a panel with a QR and the code;
- anywhere else (Jellyfin playing, for example): tap **No code on the TV?
  Show it** on the phone; the code appears on the TV for 2 minutes (over
  Jellyfin, in the top corner). It is not shown over another site's page,
  such as a hotel sign-in page: press Home on the TV remote first.

A code works once and for 5 minutes; the TV shows the next one by itself.
Pair at the address the QR code or the TV shows, or at one of the box's own
names (`piellybox.local`, below); a name your router hands out under another
suffix (such as `piellybox.fritz.box`) gets *unknown host name*, which keeps
web pages on other sites from pairing through a name of their own (DNS
rebinding).
You can type a name for the phone under the code (*Name this phone*); it is
shown in the list of paired phones. Without one, the box names it after the
browser and phone model ("Chrome on Pixel 8").

A phone that types 3 wrong codes must wait 10 seconds before the next try,
then 20, 40 and so on, up to an hour; other phones are not held up. After
10 wrong codes in a row from any phones, codes are refused for everyone for
a minute (longer if it happens again, up to an hour). Someone at the TV
ends both waits: press **Pair a phone** with the TV remote, or let the
hotspot or "This WiFi needs sign-in" screen come up again. The TV then
shows a new code that works at once (*Show it* on a phone does not end the
wait). Once paired, the phone
stays paired, also after the box reboots —
but per address: a phone paired on the setup hotspot (`192.168.4.1`) pairs
again at the box's address on your WiFi, and again if that address changes.
If the box forgets the phone (below), the page says so and asks for a new
code.

**Forgetting a paired phone** (for example, one was lost):

- on any paired phone: **Phones** at the top of the remote page lists the
  paired phones with when each paired and was last used; **Forget** next to
  one forgets that phone, **Forget every phone** forgets them all, the one
  you are holding too;
- on the TV: **Paired phones** on the status screen shows the same list,
  with the date each one paired; ↑↓ picks a phone (a long list scrolls), OK
  forgets it (after a confirmation), Back closes the list;
- over SSH: `sudo piellybox-config phones` lists them with an id each,
  `sudo piellybox-config forget-phone <id>` forgets one,
  `sudo piellybox-config forget-phones` forgets them all.

A forgotten phone must pair again; its open remote is cut off at once. The
TV's list is on its status screen: from Jellyfin, open the PiellyBox menu
first (Home on the TV remote), or use a phone or SSH. None of this has been
tried on a real Pi or phone yet (pairing itself has).

<img src="screenshots/phones-remote.png" alt="the remote page's list of paired phones" width="300">
<img src="screenshots/phones-tv.png" alt="the TV's list of paired phones" width="480">

(Captured in the dev environment with `bash dev/dev.sh phones-shots`.)

- **Touchpad** — drag to move the cursor (an orange dot on the TV shows exactly
  where you're pointing), tap to click, mouse wheel or the *Scroll* button for
  scroll; *Click* / *Right* buttons click at the cursor.
- **⌂ PiellyBox menu on the TV** / **▶ Back to Jellyfin on the TV** — the
  button under the header switches the TV between Jellyfin and the PiellyBox
  menu (see [Getting back to the PiellyBox menu](#getting-back-to-the-piellybox-menu-from-jellyfin)).
- **✚ Pad** button — swaps the touchpad for a D-pad: ▲ ▼ ◀ ▶, **OK**,
  **Back** and **Home**, the same keys as the TV remote. Hold an arrow to
  repeat; the phone vibrates on each press (Android). *🖱 Touch* brings the
  touchpad back; the page remembers which one you used last. For Jellyfin,
  set *Settings → Display → Display mode* to **TV** once: its TV layout is
  built for arrow-key navigation.
- **Type here → TV** field — tap it and type with the phone's own keyboard:
  the text goes to whatever field has focus on the TV (e.g. the Jellyfin
  login form; tap that field with the touchpad first). Any character the
  keyboard makes works, as do paste and accepted suggestions; each one is
  sent as soon as it is typed and the field empties again. A word the
  keyboard is still composing (underlined on Android, or Chinese/Japanese
  input) is sent when it is committed, or as soon as you use any other
  control (touchpad, D-pad, the buttons, ⌨ Keys, **⌫**), so a username is
  typed before the D-pad moves on to the password field. The phone's
  Backspace on the empty field and its Enter / Go key act on the TV, and so
  do the **⌫** and **⏎** buttons next to the field. The field's grey text shows what was sent
  since the last Enter. **🔒** turns it into a password field (dots, no
  suggestions, and the phone may offer saved passwords). Not yet checked on
  a real phone: so far this has only run in desktop Chrome, not on Android
  Chrome or iOS Safari.
- **⌨ Keys** button — built-in keyboard for when the phone's own one is in
  the way (or on a desktop): letters, digits, a few symbols, Shift, Space,
  Backspace and Enter.
- If the connection drops, the page shows an *offline* / *reconnecting* badge
  and reconnects by itself; the TV keeps working via CEC in the meantime.

Phone input is injected through Chromium CDP first (`xdotool` fallback): the
D-pad's arrows, OK (Enter) and Back (Escape) included; its Home is the named
key the TV remote sends, so it also leaves a sign-in page. The TV remote's keys
go through `xdotool`. Both remotes can be used at once.

The control app listens on all interfaces (`0.0.0.0:8080`). Only the TV's own
screen and paired phones can use it; over the tailnet a phone pairs just as
on the WiFi. There is **no encryption** (plain HTTP): on a network where
others can watch the traffic (an open hotel WiFi), someone could copy a
paired phone's token. To turn pairing off on a home network you trust
(anyone on it can then drive the box, as in earlier versions):

```bash
sudo piellybox-config pairing off     # `pairing on` turns it back on; `pairing` shows it
```

With pairing off, open the remote at the box's IP address (`http://<pi-address>:8080/remote`)
or at one of its own names: `piellybox`, `piellybox.local`, `piellybox.lan`,
`piellybox.home.arpa`, `piellybox.internal` or the box's own tailnet name
`piellybox.<your tailnet>.ts.net` (`piellybox` here stands for the box's host
name, `device_name`, `tailscale.hostname` or the name Tailscale actually gave
the box, such as `piellybox-1` when another device already had `piellybox`). Any other name, such as one your router hands out
under another suffix, gets *unknown host name*: that refusal keeps web
pages on other sites from reaching the box through a name of their own
(DNS rebinding).

The details and remaining limits are in
[`architecture.md`](architecture.md#authentication-and-phone-pairing). Pairing
with the code has worked on a real Pi with one phone; the rest has run in
desktop and headless Chrome only.

## 4. Maintenance & troubleshooting

| Symptom | What to do |
|---|---|
| Stuck on the status screen / error screen | Status screen → *Diagnostics*; the error screen (after 60 s) names the failing step. WiFi wrong → *Re-pick network*. Tailscale dot green but *Home node* red → check the home node is up and its name matches `home_node` (`tailscale status` from your laptop). Tailscale dot red → its text says whether it is a login problem. |
| Banner shows but home stays offline | Home node down, or its MagicDNS name differs from `home_node`. Fix: `piellybox-config set home_node <correct-name>` — or try the URL in the banner from another device on your tailnet. |
| Jellyfin dot red (TS online) | Server not answering `GET /health` at `jellyfin_url`. Status screen → *Edit server*, or `piellybox-config set jellyfin_url …` over SSH. If the name does not resolve on the Pi (`getent hosts <host>` is empty): [Jellyfin name that only resolves at home](#jellyfin-name-that-only-resolves-at-home). |
| Forgot the Pi's address | It has a normal DHCP lease on whatever network it joined; check your router, or SSH via its tailnet name (`ssh <user>@<hostname>.<tailnet>`). |
| No sound from the TV | `install.sh` sets up PipeWire and turns the headphone jack off (`dtparam=audio=off`, needs a reboot). Check: `cat /proc/asound/cards` lists `vc4hdmi0` as card 0; `speaker-test -c 2 -t wav -l 1` speaks from the TV; with a video playing, `sudo -u piellybox-kiosk XDG_RUNTIME_DIR=/run/user/$(id -u piellybox-kiosk) wpctl status` shows the HDMI 0 sink as default (`*`). Use the Pi's HDMI0 port. |
| Sound too quiet | Volume is meant to be set on the TV; the box's own output should be at 100%. Check / fix: `sudo -u piellybox-kiosk XDG_RUNTIME_DIR=/run/user/$(id -u piellybox-kiosk) wpctl get-volume @DEFAULT_AUDIO_SINK@`, then `… wpctl set-volume @DEFAULT_AUDIO_SINK@ 100%` (remembered across reboots). New installs start at 100%. |
| Full reset of a bad state | `sudo systemctl restart piellybox-control` — the state machine re-observes from zero. |
| WiFi needs a click-through page (hotel, café) | See [WiFi with a sign-in page](#wifi-with-a-sign-in-page-captive-portals): *Open sign-in page*, then fill it in with the phone remote. |
| TV says "This WiFi needs sign-in" but the network has none | The network blocks or rewrites the test address. If home is reachable anyway the box moves on by itself; otherwise set another `portal_probe_url`, or `""` to turn detection off. |
| Signed in, but then "Can't reach home" | The network probably blocks VPNs, so Tailscale cannot connect — not supported. Check from a phone on the same WiFi whether Tailscale works there. |
| "Could not open the sign-in page on this screen" | The control app could not reach the kiosk browser (DevTools connection on port 9222). `sudo systemctl restart piellybox-kiosk`, then try again. |
| Phone remote asks for a code | The phone is not paired at this address (new phone, the box's address changed, or the phones were forgotten). Type the code on the TV, or tap *No code on the TV? Show it*. |
| "Too many wrong codes" | Press **Pair a phone** on the TV's status screen (or wait for the hotspot / sign-in screen) and type the new code; or wait the time shown (a minute at first, up to an hour). A successful pairing resets it, and so does `sudo systemctl restart piellybox-control`. |
| *Show it* says the TV shows another page | A hotel sign-in page is on the TV: press Home on the TV remote, then try again. |
| Sign-in page is on the TV and you want out | **Home** on the TV remote, or *Back to PiellyBox* on the phone remote. |
| Forget a saved network | Remove its entry under `known_networks:` in `/etc/piellybox/config.yaml`, delete its NetworkManager profile (`sudo nmcli connection delete id <name>` — the watchdog reconnects saved profiles; `nmcli connection show` lists them, and a network set up in Raspberry Pi Imager is called `preconfigured`), restart the control service. |
| "Settings problem" bar on the TV | A setting in `config.yaml` could not be used and its default is in use; the bar shows the first one, *Diagnostics* all. Fix the file (`sudo piellybox-config show`, `set …`) or edit it and `sudo systemctl restart piellybox-control`. |
| Error *tailscale key expired* | See [Tailscale key expiry](#tailscale-key-expiry). |
| Error *tailscale not logged in* / *device not approved* | No auth key was used yet (`sudo piellybox-config set ts_auth_key tskey-auth-…`), or the tailnet requires device approval: approve the box in the Tailscale admin console. |
| Picking a known network asks for phone pairing | Its saved profile failed to connect, or the network turned its password down (password changed?). Pair from the phone with the new password. |
| TV shows the phone setup screen by itself | Nothing was pressed for 60 s while the box had no network. Set it up from the phone, or press Back to get the picker. If the TV remote never reaches the box, see [`hw/cec.md`](../hw/cec.md). `sudo piellybox-config set ap_auto_start 0` turns this off. |
| Error *wrong password* | The network turned the password down. OK, pick the network again and type the password on the phone. |
| Error *network not found* | The network was not in range (or its name was mistyped) for 60 s. OK retries. |
| Hotspot password | On the TV's setup screen, or `sudo piellybox-config show`. New one: `sudo piellybox-config new-ap-passphrase`. |

**Useful SSH one-liners:**

```bash
sudo piellybox-config show                                  # current settings
journalctl -u piellybox-control -f                         # live app log
journalctl -u piellybox-kiosk -f                           # kiosk (Xorg + Chromium) log
journalctl -u piellybox-firstboot                          # flashable image: first-boot install log
tailscale status                                            # tailnet view from the Pi
sudo cat /etc/piellybox/config.yaml                         # full config (secrets inside)
```

`config.yaml` holds secrets (Tailscale key until it is used, WiFi passwords, the
hotspot passphrase) — it is `chmod 600`; don't commit or paste it anywhere.

### Tailscale key expiry

Tailscale node keys expire — 180 days after the box joined, by default. After
that the box drops off the tailnet and the TV shows the error *tailscale key
expired*. To avoid it, turn key expiry off for the box once it has joined: in
the Tailscale admin console → *Machines* → the box's `…` menu → *Disable key
expiry*. (Devices joined with a key that carries ACL tags have key expiry off
by default.)

When it has expired: create a new auth key (admin console → *Settings* →
*Keys*), then `sudo piellybox-config set ts_auth_key tskey-auth-…`; the control
app restarts and runs `tailscale up` with it. Re-login with a new key after an
expiry has not been tried on the box yet; if the box stays on the error, run
`sudo tailscale up --auth-key=tskey-auth-… --force-reauth` over SSH.

### Checking a box's security

From the checkout the box was installed from:

```bash
sudo ./hw/check.sh
```

It changes nothing and prints one PASS / FAIL / WARN / SKIP line per check:
the installed code is this checkout's, owners and modes, what `sudo` would let
the service users do, no WiFi password or Tailscale key in the logs, Chromium's
debugging port closed to other machines, and requests refused without pairing.
The output holds no passwords, network names or addresses. The log check needs
a network set up from the TV or a phone since the last boot; run it after that
and before rebooting. Not yet run on a real Pi.

## 5. What the Pi only gives you

The screens, the pairing page and the phone remote also run in the QEMU dev
VM, but there the app runs with fake WiFi/Tailscale and the installer, the
systemd units (including the bare-X kiosk session) and the hotspot are not
exercised. What has run on a real Pi 4 is listed in
[`status.md`](status.md).
Hardware-only pieces are
HDMI-CEC with a *real* TV remote (tried on two TVs; the keys that arrive vary
by brand — see `hw/cec.md`), and Jellyfin video-decode performance. WiFi
client↔AP switching on the Pi's chip is exercised for real only on hardware.
