# Architecture

## Design goals

1. **Zero peripheral assumptions.** Only inputs are: the TV remote (HDMI-CEC),
   a phone browser (pairing, remote), and power. No keyboard/mouse needed.
2. **One status screen.** Shown while WiFi is up and the home link is coming
   up, showing which of {WiFi, Tailscale, Jellyfin} is up and offering re-pick /
   edit-server / diagnostics. It can be brought up again from inside Jellyfin
   — see [Return from Jellyfin](#return-from-jellyfin).
3. **Grow without rewriting.** The input layer and the connectivity layer are
   both interfaces with swappable backends (see below).
4. **One config file, one installer.** `/etc/piellybox/config.yaml` is the
   single source of truth (hotspot included), and `scripts/install.sh` is the
   only install procedure — the flashable image runs it on first boot.

## Layers

```
┌─────────────────────────────────────────────────────────────┐
│  Kiosk SPA (Chromium --kiosk)                               │
│   splash · wifi picker · setup-QR · portal · home/status    │
│   · jellyfin                                                │
└───────────────▲───────────────────────────────▲─────────────┘
                │ WebSocket (live status)       │ location.href = jellyfin_url
┌───────────────┴───────────────────────────────┴─────────────┐
│  Control App (FastAPI, 0.0.0.0:8080, paired devices only)   │
│   · StateMachine (state.py)                                 │
│   · WifiManager (wifi.py)      → nmcli / hostapd units      │
│   · connectivity.py            → captive-portal HTTP probe  │
│   · TailscaleManager (tailscale.py) → tailscale CLI         │
│   · InputBridge  (input_bridge.py) ← CECBackend             │
│   · PointerRouter (pointer.py) ← /ws-remote (phone remote)  │
│       └ CdpSink.navigate → kiosk tab (sign-in page / back)  │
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

The control app lets the TV's own page in without a token; every other
device pairs once with a code shown on the TV (see
[Authentication and phone pairing](#authentication-and-phone-pairing)).
There is no TLS: tokens travel in clear on the network.

## Kiosk session (no desktop)

The base OS is Raspberry Pi OS **Lite**: there is no desktop, display manager
or window manager. `piellybox-kiosk.service` runs as its own user,
`piellybox-kiosk` (home `/var/lib/piellybox-kiosk`; groups `video`, `render`,
`audio`, `input`, `tty`), not as the control app's `piellybox`: the kiosk user
has no sudo rules and cannot read `/etc/piellybox`, so a compromised Chromium
gets neither (see the privileges part below). The unit has a login session on
tty7 and runs `scripts/kiosk-session.sh` in three steps:

1. `prepare` (`ExecStartPre`, as root, never failing): runs
   `src/control_app/jellyfin.py chromium-rule` **as `piellybox`** (with
   `setpriv`; only that user can read the config) and writes the result —
   `MAP <jellyfin host> <address>` when `jellyfin_address` is set, else an
   empty line — to `/run/piellybox/kiosk-host-rules`.
2. `xinit` (`ExecStart`): writes a new random X cookie (MIT-MAGIC-COOKIE,
   16 bytes from `/dev/urandom`, given to `xauth` on stdin, never on a command
   line) to `$RUNTIME_DIRECTORY/Xauthority` (`/run/piellybox-kiosk`, mode 700),
   then starts a bare Xorg with `xinit` (`:0 vt7 -nolisten tcp -nocursor -auth
   <that file>`), with the script itself as the only X client.
3. The session: `xhost +si:localuser:piellybox` lets the control app's user —
   and only it, by uid over the local socket — use the display, for the
   `xdotool` keys of the CEC bridge and the pointer fallback (the control unit
   has `DISPLAY=:0` and no cookie). Then it turns off screen blanking, reads
   the screen size with `xrandr` (falling back to 1920×1080) so Chromium can
   fill the screen without a window manager, waits up to 60 s for the control
   app, and `exec`s Chromium with `--kiosk`, a **persistent profile**
   (`--user-data-dir=$HOME/.chromium-kiosk`, i.e.
   `/var/lib/piellybox-kiosk/.chromium-kiosk`, not incognito, so the Jellyfin
   login survives reboots), DevTools (CDP) with `--remote-debugging-port=9222
   --remote-debugging-address=127.0.0.1` and, when the rule file has one,
   `--host-resolver-rules=…`.

DevTools listens on loopback only — Chromium's default, and the
`--remote-debugging-address` flag says so explicitly (recent Chromium honours
that flag only in headless mode, so the default is what holds) — but on
loopback it has no authentication: any local process, of any user, can drive
the browser through it. That is how the control app (another user) drives the
TV page; it also means the kiosk is at most as trusted as every local user.
Not yet checked on a Pi: that `ss -ltnp` shows 9222 bound to `127.0.0.1` only.
When Chromium exits, X exits and systemd
restarts the unit. The kiosk unit `Wants=` (not `Requires=`) the control unit,
so restarting the control app does not kill the kiosk. `install.sh` writes
`/etc/X11/Xwrapper.config` so the service may start the X server, and
`/etc/chromium/policies/managed/piellybox.json`: Chromium managed policies that
turn off what a kiosk cannot dismiss — the save-password bubble and leak
warnings, address/card autofill, translate, and notification/location
permission prompts (Jellyfin keeps its own login token, so it needs no
password manager). Sound: PipeWire (`pipewire`, `pipewire-pulse`,
`wireplumber`) runs as user services of the kiosk's login session (so as
`piellybox-kiosk`, with its state in that user's home; `install.sh` enables
the user units globally) and Chromium plays through it — on a real Pi 4 Chromium on plain ALSA played nothing over
HDMI while `speaker-test` did; `install.sh` also sets `dtparam=audio=off` so
the headphone jack's card (otherwise card 0, the default) is gone and HDMI is
the only output; `/etc/wireplumber/wireplumber.conf.d/50-piellybox.conf` makes
outputs start at full level (WirePlumber's default is 40%, which made the TV
need turning up), so volume is set on the TV. Before
starting X the unit runs `chvt 7` as root: systemd-logind only gives the
graphics devices to the session on the active console, and at boot that is
tty1, so without it Xorg gets "paused" devices, finds no screen and exits in a
loop. This start-up has run on a Pi 4 (Raspberry Pi OS Lite 64-bit, trixie)
installed with `install.sh`, with the TV on HDMI0, both upgraded from the
older layout and as a fresh install.

## State machine (`state.py`)

States (exactly these): `splash`, `wifi_scan`, `wifi_needed`,
`wifi_connecting`, `portal`, `ts_connecting`, `ready`, `error`. Happy path:
`splash → ts_connecting → ready`; `wifi_needed` is the picker (and pairing);
`portal` is "WiFi up, but the network wants its sign-in page completed first".

![State diagram: from power-on the box looks for WiFi, joins a network or asks for one, signs in if needed, reaches home and opens Jellyfin; failures lead to an error screen that OK retries](diagrams/state-machine.svg)

Amber is a normal start on a known network. The diagram shows the main moves
only: it leaves out, among others, a dropped WiFi (`portal` and
`ts_connecting` go to `wifi_needed`), changing network from the menu, and
`error` recovering by itself. `splash` and `wifi_scan` share a box because
they behave the same. When a transition in `state.py` changes, update
[`diagrams/state-machine.svg`](diagrams/state-machine.svg) too.

How `portal` is entered and left, in more detail:

```
WiFi comes up (from splash / wifi_scan / wifi_needed / wifi_connecting)
   │
   ├─ probe says "portal" ─────────► portal ◄──── probe says "portal" ────┐
   │                                  │                                   │
   │                                  │ probe no longer "portal"          │
   │                                  ▼ (fresh 60 s timer)                │
   └─ otherwise ─────────────────► ts_connecting ──────────────────────►──┤
                                      │      ▲   └─ 60 s stuck ─► error ──┘
                              all up  ▼      │ link lost
                                    ready ───┘

portal also leaves to: wifi_needed (WiFi dropped) · ready (home link fully up anyway)
```

Transitions are driven by a background poller (every 3s):
- WiFi up? read from `nmcli -t -f ACTIVE,SSID device wifi list --rescan no`
  (NetworkManager's cached list: the default `--rescan auto` rescans whenever
  the list is older than 30 s, taking the radio off-channel during playback).
  While connected the poller also reuses the last scan instead of scanning
  again, and does not look up saved profiles.
- Known networks in range (only while not connected): networks in
  `known_networks`, plus networks NetworkManager has a saved WiFi profile for
  — matched by the profile's SSID, not its name (Raspberry Pi Imager calls its
  profile `preconfigured`). The boot splash waits up to 60 s for one of these
  instead of showing the picker. Profiles are read with unprivileged
  `nmcli -t -f NAME,TYPE connection show` and
  `nmcli -g 802-11-wireless.ssid connection show id <name>`, cached 10 s.
- Tailscale online? `tailscale status --json` → `Self.Online`, then the home
  node is matched against each online peer's HostName / DNSName. When it is
  not up, the same output says whether it is a login problem
  (`TailscaleManager.login_state`): `key_expired` (`Self.Expired`, a
  `Self.KeyExpiry` in the past, or a Health message about an expired key),
  `needs_login` (`BackendState` `NeedsLogin`), `needs_approval`
  (`NeedsMachineAuth`). It travels as `ts_login`.
- Jellyfin reachable? HTTP GET of `<jellyfin_url>/health` (only checked once
  the home node is online). With `jellyfin_address` set (`jellyfin.py`), the
  request connects to that IP instead of resolving the URL's host; Host header
  and TLS SNI/certificate check still use the host name.
- Captive portal? one HTTP probe of `portal_probe_url` (see
  [Captive portals](#captive-portals)); the result travels in the observation
  as `connectivity` (`full` / `portal` / `limited` / `none`).

A WiFi connect that fails is reported in the observation as
`connect_error` (`not_found`, `wrong_password` or `failed`, from nmcli's error
text: *No network with SSID … found* / *… could not be found*, *Secrets were
required, but not provided* / an invalid PSK; see
`wifi.classify_connect_error`). `wifi_connecting` goes to `error` at once
with the step `wrong password`; `not_found` and `failed` are retried by the
poller (see [Pairing connect](#pairing-connect-and-the-setup-hotspot)) and,
after the 60 s, end in `network not found` or `wifi connect timed out`.

Stuck timeout is 60 s: `wifi_connecting` / `ts_connecting` go to `error`, and
the splash falls through to the picker if a known network never connects.
One exception: an expired Tailscale node key (`ts_login` = `key_expired`)
sends `ts_connecting` to `error` at once — it does not fix itself. The error
step names the cause: `tailscale key expired`, `tailscale not logged in`,
`tailscale device not approved`, otherwise `tailscale not up` /
`home node offline` / `jellyfin unreachable`.
`error` stays until the failing step recovers or the user retries. `portal`
has **no** stuck timeout — the user is working through a web form.

`portal` transitions:

| From | When | To |
|---|---|---|
| `splash`, `wifi_scan`, `wifi_needed`, `wifi_connecting` | WiFi just came up, probe says `portal`, home link not fully up | `portal` |
| `ts_connecting` | probe says `portal` (home link not fully up) | `portal` |
| `error` | WiFi up, probe says `portal`, home link not fully up | `portal` |
| `portal` | WiFi dropped | `wifi_needed` (picker) |
| `portal` | Tailscale, home node and Jellyfin all up (e.g. the probe host is blocked on a network that has no portal) | `ready` |
| `portal` | probe result is anything but `portal` | `ts_connecting`, with a fresh 60 s timer |
| `portal` | user: *Check again* (`retry`) | no transition of its own: the app probes at once; still `portal` → a notice on the TV, otherwise the next poll moves on as above |
| `portal` | user: *Pick another network* (`rescan`) | `wifi_needed`, picker held open |

An expired portal session needs no special case: the home link drops, `ready`
falls back to `ts_connecting`, the probe says `portal`, and the next poll
enters `portal` instead of waiting 60 s for the generic error.

The SPA subscribes via WebSocket and re-renders on state change. When state ==
`ready`, the SPA does `location.href = jellyfin_url` (single tab, no juggling)
— unless the PiellyBox menu was asked for (`menu_open`, see
[Return from Jellyfin](#return-from-jellyfin)). If a portal session expires
while Jellyfin is on screen, the portal keeper (`_portal_keeper_tick` in
`app.py`) sees the `portal` state with the kiosk tab on a foreign page and
navigates it back to the PiellyBox UI at once, which then shows the sign-in
screen; any other way out of `ready` brings the UI back after
`kiosk.auto_return` seconds.

## Return from Jellyfin

Epic #2. Navigation only: the control app sends the kiosk tab between
Jellyfin and its own UI with the same helper as the captive-portal code
(`CdpSink.navigate` / `current_url`, below). `state.py` is unchanged: whether
the menu is up is kiosk state kept in `app.py`, not a machine state.

- **Where the kiosk is.** A tab on an `http(s)` page whose host is not
  `127.0.0.1` / `localhost`, while no sign-in page is open, is taken to be
  Jellyfin (`_on_jellyfin`); the control app asks Chrome when it needs to know.
- **The menu flag** (`_menu_open`, in snapshots as `menu_open`): set when the
  PiellyBox screens are asked for on purpose in `ready` (`kiosk_menu`; out
  of `ready` it only brings the kiosk home and leaves the flag off, so the
  hand-off still happens when the box is back). In `ready` the SPA then shows
  the status screen as a menu — *Back to Jellyfin* first and selected, then
  *Re-pick network*, *Edit server*, *Diagnostics*, the pairing buttons — and
  does not hand off. It is cleared by *Back to Jellyfin* and by a network
  change (*Re-pick network*, a connect), so after one the box goes on to
  Jellyfin by itself. In memory only: a control-app restart, or a reboot,
  hands off as before.
- **The return key** (`kiosk.return_key`, default `home` = CEC Root Menu
  `0x09`). `_key_sink` intercepts it before `xdotool`; the decision is the
  pure `return_action()`:

  | Kiosk shows | State | Return key does |
  |---|---|---|
  | a sign-in page we opened | any | closes it (Home does too, whatever the return key) |
  | Jellyfin | any | menu: flag set, tab sent to `http://127.0.0.1:8080/` |
  | the PiellyBox UI | `ready`, menu up | back to Jellyfin: flag cleared, the SPA hands off |
  | the PiellyBox UI | `ready`, "Launching Jellyfin…" | stays: flag set |
  | the PiellyBox UI | anything else | nothing: the key goes to the page |
  | unknown (Chrome not answering) | any | nothing: the key goes to the page |

  Back (`0x0D` Exit, `0x91` Samsung Return) is never intercepted: Jellyfin
  needs it. On the PiellyBox menu, Back (Escape) is *Back to Jellyfin*.
  Other values: the colour keys `red` `green` `yellow` `blue` (`0x72` `0x73`
  `0x74` `0x71`; never typed into the page), and `back_long`: `InputBridge`
  then puts a `LongPress` filter between the CEC backend and the sink, which
  holds each Back press until its *User Control Released* (`0x45`) frame and
  passes it on as `back` (released within 1 s) or `back_long` (held longer).
  A TV that repeats the pressed frame while the key is down gets the long
  press as soon as a repeat passes 1 s; a lost release turns into a short
  Back before the next key. A `back_long` with nothing to switch is a Back.
- **Phone.** `/ws-remote` `{type:"kiosk", action:"menu"|"jellyfin"}`; the
  `/remote` page shows one button for it under its header (*⌂ PiellyBox menu
  on the TV* / *▶ Back to Jellyfin on the TV*, from the polled state). The
  D-pad's Home sends the `home` key and always acts as the return key,
  whatever `kiosk.return_key` says: that setting is about which keys the TV
  passes on.
- **Auto-return.** The keeper task that watches the portal state also notes
  when the state leaves `ready`. Once it has been out of `ready` (anything
  but `portal`, which returns at once) for `kiosk.auto_return` seconds
  (default 15; `0` = never) with Jellyfin on screen, it sends the tab to the
  PiellyBox UI, which shows the status or error screen. The menu flag stays
  off, so when the box is `ready` again the SPA hands off to Jellyfin by
  itself. A single failed 3 s poll (`ready` → `ts_connecting` → `ready`)
  does not reach the threshold, and the count starts again at each return
  to `ready`.

| Where | What |
|---|---|
| `POST /api/kiosk/menu` | the menu on the TV; `502` if Chrome's DevTools endpoint does not answer or the kiosk could not be navigated |
| `POST /api/kiosk/jellyfin` | leave the menu for Jellyfin; `409` outside `ready` |
| `/ws` actions `{type:"menu"}`, `{type:"jellyfin"}` | the same from the TV page (*Back to Jellyfin* failing outside `ready` answers `{notice: …}`) |
| `/ws-remote` `{type:"kiosk", action:"menu"\|"jellyfin"}` | the same from the phone |
| state snapshots | carry `menu_open` and `return_key` (the SPA names the key in its hints) |

Both routes follow the normal access rule (kiosk or paired phone); they
navigate the kiosk no further than `/api/portal/*` does. As for sign-in
pages there is no `xdotool` fallback: without the DevTools connection the
menu cannot be brought over Jellyfin. When Chrome does not answer at all the
flag is still set, so a PiellyBox page that is on screen shows the menu. Playback is not
paused before leaving Jellyfin: navigating away stops it, and where it resumes
depends on what Jellyfin had saved. On a real Pi the
switch has worked both ways with `red` on a Panasonic TV and with the phone's
Home, and auto-return has too. That TV keeps Root Menu for its
own home screen, so the default return key does nothing, and it breaks a held
Back in two (see [`hw/cec.md`](../hw/cec.md)).

## Captive portals

**Detection: a probe made by the control app, not NetworkManager's
connectivity check.** `connectivity.py` requests `portal_probe_url` (default
`http://connectivitycheck.gstatic.com/generate_204`) over plain HTTP, without
following redirects, 3 s timeout, and classifies the answer:

| Answer | `connectivity` |
|---|---|
| `204`, or `200` with an empty body | `full` |
| a `3xx` redirect, `200` with content, or `511` | `portal` |
| any other HTTP status | `limited` |
| no answer (no route, DNS failure, timeout) | `none` |

NetworkManager can report `portal` itself, but only when a connectivity-check
URI is configured for it, which would be one more thing for `install.sh` to
write and keep in step with the base OS. Doing the probe in the app needs no
system configuration, behaves the same on any base OS and in the dev
environment, puts the probe URL in `config.yaml` with everything else, and
lets the app decide when to probe. Whether Raspberry Pi OS enables
NetworkManager's check by default has not been checked on hardware; the app
does not depend on it either way.

When the probe runs (`_connectivity` in `app.py`): only while WiFi is up and
the home link is not fully up, and only if `portal_probe_url` is not empty
(empty = detection off, always `full`). A `full` answer is reused for 10 s; any
other answer is re-checked on every 3 s poll, so the box reacts quickly once
the sign-in page has been completed. A user-initiated connect or retry
discards the cached answer. Only `portal` changes the state machine; `limited`
and `none` take the normal `ts_connecting` → `error` path. While the probe
says `portal`, the one-time Tailscale auth key is not tried, so it is not
spent on a network that cannot reach Tailscale yet.

**Kiosk navigation helper.** The control app can send the kiosk tab to a URL
and bring it back: `CdpSink.navigate(url)` in `pointer.py` (CDP
`Page.navigate` on the kiosk's DevTools connection, port 9222) and
`CdpSink.current_url()`. It is deliberately generic: the return from
Jellyfin (#2, [above](#return-from-jellyfin)) uses the same two operations.
There is no `xdotool` fallback: without a working DevTools connection the
sign-in page cannot be shown (the TV gets a notice, the API answers 502).

On top of it, in `app.py`:

- `portal_open()` — only in the `portal` state: navigate the kiosk to
  `WifiManager.portal_url()`, which is the probe URL itself; the portal
  intercepts that request and answers with its own page. Sets `portal_open`.
- `portal_close()` — navigate back to `http://127.0.0.1:8080/`.
- A keeper task checks once a second and calls `portal_close()` as soon as
  the state is no longer `portal` (signed in, WiFi dropped, another network
  picked).
- Leaving on purpose: while `portal_open` is set, the **Home** key (CEC or
  phone) is consumed by the control app and closes the page; every other key
  is passed to the page. The phone remote's "Back to PiellyBox" sends
  `{type:"portal", action:"close"}`.
- After a control-app restart, a kiosk found on an `http(s)` page whose host is
  neither `127.0.0.1` / `localhost` nor the `jellyfin_url` host — or on
  Chromium's error page — is taken to be a sign-in page that was open, so the
  keeper or the user can bring the UI back.

The sign-in page is opened in the kiosk's normal persistent profile, so its
cookies are kept.

API surface:

| Where | What |
|---|---|
| `POST /api/portal/open` | show the sign-in page; `409` outside the `portal` state, `502` if the kiosk could not be navigated |
| `POST /api/portal/close` | back to the PiellyBox UI; `502` if the kiosk could not be navigated |
| `/ws` action `{type:"portal_open"}` | same as open, from the TV screen; on failure the socket gets `{notice: …}` |
| `/ws-remote` message `{type:"portal", action:"open"}` / `action:"close"` | same, from the phone remote |
| state snapshots (`/ws`, `/api/state`) | carry `connectivity` and `portal_open` |
| `GET /api/config` | `remote_url`: the phone-remote address on the current network, shown on the portal screen; the QR there (`GET /api/qr/pair?for=remote`) adds the pairing code |

Not supported: WPA-Enterprise / 802.1X, portals that need an app, networks
that block VPNs, automatic acceptance of terms, MAC cloning. Not yet verified
on a real captive-portal network or on Pi hardware; the dev environment
simulates one (see [`development.md`](development.md#captive-portal-simulated)).

## Input backend abstraction (the growth seam)

`InputBridge` is the single funnel for all remote input:

```python
class InputBackend(Protocol):
    name: str
    def start(self, inject: Callable[[KeyEvent], None]) -> None: ...
    def stop(self) -> None: ...
```

- **CECBackend:** runs `cec-client -t p -o PiellyBox -d 8` on a thread — a
  playback device named PiellyBox, logging TRAFFIC frames — and sends it `as`
  (Active Source) on every start, because TVs only forward remote keys to the
  active source (the TV switches to the box's input as a result). It parses
  received *User Control Pressed* frames (`>> X4:44:CC`) by the spec's UI
  command code (`CEC_UI_COMMANDS`: select, arrows, root menu→home,
  exit/Samsung return→back, media keys, digits, colour keys) into
  `KeyEvent`s; libcec's DEBUG text (`key pressed: up (1)`) is accepted too.
  The sink (`_key_sink` in `app.py`) first takes out the return key (see
  [Return from Jellyfin](#return-from-jellyfin)), then runs `xdotool key`
  (X11) so Chromium receives the rest as normal keystrokes; the colour keys
  are never typed. With `kiosk.return_key: back_long`, a `LongPress` filter
  between backend and sink tells a held Back from a short one. Arrow and
  Select frames are captured from one real TV; details and tested TVs in
  [`hw/cec.md`](../hw/cec.md).
- **Web remote (phone):** the `/remote` page talks to the `/ws-remote`
  WebSocket with `{type:"move"|"click"|"wheel"|"key", ...}` messages. Pointer
  events and typed text go through `PointerRouter` (`pointer.py`): Chromium CDP
  first (the kiosk runs with `--remote-debugging-port=9222`), `xdotool`
  fallback. Named keys without text use the same `xdotool` sink as CEC.
  The socket needs a paired phone (see
  [Authentication](#authentication-and-phone-pairing)).

## Connectivity backends

- **WifiManager:** two modes. *Managed* (client): first try a saved
  NetworkManager profile for the SSID (`nmcli connection up id <name>`; the
  profile is found by its SSID, so one made in Raspberry Pi Imager is used,
  otherwise the profile named after the SSID). Only if that fails, and there
  are credentials to replace it with (a password, or an open network), is
  PiellyBox's own profile (named after the SSID) deleted and recreated with
  `nmcli device wifi connect`. Other profiles for that SSID (Imager's
  `preconfigured`, `piellybox-preseed`) are deleted only after that connect has
  succeeded, and never the one that is up; if it fails they stay, so the
  watchdog still has a profile to rejoin. A profile PiellyBox has no password
  for is never deleted. With *remember* off the other profiles are kept. Paired
  networks are stored as SSID+password in config with a last-used date.
  Pairing with *remember* off stores nothing: the password is used for that
  one connect, and the profile is created in NetworkManager's memory only
  (`nmcli connection add save no type wifi con-name <ssid> ssid <ssid>
  wifi-sec.key-mgmt wpa-psk|sae wifi-sec.psk …`, SAE for WPA3-only networks),
  so no file is written and nothing rejoins it after a reboot (until then, the
  watchdog can still rejoin it like any profile). If it fails, the in-memory
  profile is deleted too.
  Picking a network in the TV picker joins it directly when it is in
  `known_networks`, when it has a saved profile, or when it is open; the
  picker (and the pairing page) mark the first two *known*. A profile-only
  network whose profile then fails to connect goes to phone pairing the next
  time it is picked.
  *AP mode*: start the `piellybox-hostapd` + `piellybox-dnsmasq` units for
  pairing. The hostapd unit's `ExecStartPre` runs `apconf.py up`, which renders
  `hostapd.conf` and `dnsmasq.conf` from `config.yaml` into `/run/piellybox`,
  takes the interface away from NetworkManager and assigns the hotspot address;
  `ExecStopPost` (`apconf.py down`) hands the interface back. With the defaults
  that is `PiellyBox-Setup` on `wlan0`, WPA2, IP 192.168.4.1, DHCP range
  .50–.150; an empty passphrase gives an open hotspot. The phone opens
  `http://192.168.4.1:8080/pair`, served from the same FastAPI process (which
  always listens on all interfaces; the QR on the TV carries the pairing
  code, see [Authentication](#authentication-and-phone-pairing)). Only secured
  unknown networks go through pairing; known and open ones connect directly.
  `connectivity()` / `portal_url()` wrap the captive-portal probe (see
  [Captive portals](#captive-portals)).
  Whether the hotspot is up is read from systemd, not remembered:
  `is_ap_on()` runs `systemctl is-active piellybox-hostapd.service` (no sudo;
  `active` / `activating` = up), cached for 2 s so a 3 s poll asks once. A
  hostapd that exits on its own (`Restart=no`) takes the TV off the pairing
  screen at the next poll, and a hotspot left running by an earlier
  control-app process is shown and can be cancelled: `stop_ap()` always asks
  systemd to stop both units. On a dev box without systemctl the last
  `start_ap()` / `stop_ap()` result is used.
- **TailscaleManager:** first run `tailscale up --auth-key=… --hostname=piellybox
  --accept-routes=false`, fired automatically once WiFi is up, Tailscale is
  down and `tailscale.auth_key` is set — but not while the probe reports a
  captive portal (the key is then cleared from the file). A key is tried once
  per attempt; a user *Retry* (or picking a network) allows one more try with
  the same key, e.g. when the first was made before DHCP had finished.
  State persists in `/var/lib/tailscale`, so reboots just reconnect — until the
  node key expires (180 days by default, unless key expiry is turned off for
  the device in the admin console); the TV then says the key expired (see
  above), and a new auth key is needed. Uses MagicDNS → home reachable by name.

The control app runs as the unprivileged `piellybox` user. The commands that
change network state go through `sudo -n`, and `/etc/sudoers.d/piellybox`
(written by `install.sh`) allows only these, with no wildcards:
`systemctl start|stop` of the two hotspot units, `nmcli radio wifi on`, and
two small root-owned wrapper scripts that `install.sh` installs in
`/usr/local/lib/piellybox/` (a directory that holds nothing else). The kiosk
runs as another user, `piellybox-kiosk`, which has no sudo rules at all:

- `piellybox-nm` (`scripts/lib/piellybox-nm.sh`): `up NAME` and
  `delete NAME` (WiFi profiles only: `nmcli connection up|delete id NAME`),
  and `connect save|nosave open|wpa-psk|sae SSID`, which creates a WiFi
  profile named after the SSID (`nmcli connection add [save no] type wifi
  con-name SSID ssid SSID [wifi-sec.key-mgmt …]`), brings it up
  (`nmcli -w 50 connection up uuid … [passwd-file F]`) and deletes it again if
  that fails.
- `piellybox-ts` (`scripts/lib/piellybox-ts.sh`): `up HOSTNAME` runs exactly
  `tailscale up --auth-key=file:F --hostname=HOSTNAME --accept-routes=false`;
  `down` runs `tailscale down`.

The wrappers check every argument: exact argument counts, fixed keywords,
names that are data and never options (an SSID or profile name starting with
`-` is refused, as are control characters and SSIDs over 32 bytes), a host
name of letters, digits, `.`, `_` and `-`. Anything else exits 2 without
running anything. As root they use a fixed `PATH`.

**Secrets never go on a command line.** The app writes the WiFi password or
the Tailscale auth key to the wrapper's standard input; the wrapper puts it
in a mode-600 file in `/run/piellybox/secrets` (root only, mode 700) for
nmcli's `passwd-file` (one line, `802-11-wireless-security.psk:<password>`)
or tailscale's `--auth-key=file:`, and removes the file when the command
returns. So neither sudo's log nor a process list shows them. As defence in
depth the sudoers file also has `Defaults:piellybox !log_allowed, !log_input,
!log_output` (sudo ≥ 1.8.29; bookworm and trixie ship 1.9.x): allowed
commands of the `piellybox` user are not logged at all. Joining a network
with a password typed on the phone has worked on a real Pi. Not yet checked
there: that NetworkManager stores a password given through `passwd-file` with
the profile (system-owned secret, so a saved network still joins after a
reboot).

**Root runs only root-owned code.** Root runs code from `/opt/piellybox`:
the `ExecStartPre`/`ExecStopPost` of `piellybox-hostapd.service`
(`scripts/lib/hotspot-config.sh`, then `apconf.py up|down` with the venv's
Python; `piellybox` may `sudo -n systemctl start` that unit), `piellybox-watchdog.service` (`scripts/watchdog.sh`,
`User=root`), the kiosk unit's `prepare` step (`scripts/kiosk-session.sh`),
and `piellybox-config` (`/usr/local/bin/piellybox-config` links into
`scripts/`; admins run it with `sudo`). So `install.sh` copies `src/`,
`scripts/` and `services/` afresh on every run, builds the venv as root (and
rebuilds one that is not wholly root's, as on boxes installed before),
precompiles the app's bytecode, and then makes the whole tree `root:root`
with no group/other write bit (`chown -R root:root`, `chmod -R a+rX,go-w`).
The control unit sets `PYTHONDONTWRITEBYTECODE=1`. Every root step in the
units runs a program from a system directory, `/usr/local/lib/piellybox/`
or `/opt/piellybox` (`tests/test_install_layout.py` checks the units and the
order of `install.sh`'s steps). The service users write only to their own
places:

| User | Writes | Reads, not writes |
|---|---|---|
| `piellybox` (control app) | `/etc/piellybox` (mode 700: `config.yaml`, 600), home `/var/lib/piellybox` | `/opt/piellybox`; the kiosk's X display (`xhost` rule); Chromium through DevTools on `127.0.0.1:9222` |
| `piellybox-kiosk` (Xorg, Chromium, PipeWire) | home `/var/lib/piellybox-kiosk` (Chromium profile, WirePlumber state; mode 700), `/run/piellybox-kiosk` (X cookie), `/run/user/<uid>` | `/opt/piellybox`, `/run/piellybox/kiosk-host-rules`; **not** `/etc/piellybox`; no sudo rules |
| root | everything | — |

`/run/piellybox` (hotspot config, the wrappers' secret files, the kiosk's
Jellyfin pin) is root's, made at boot by `/etc/tmpfiles.d/piellybox.conf`.
**The hotspot unit as root touches nothing in `/etc/piellybox`.** `piellybox`
owns that directory and may start the unit, and earlier versions of the
config writer (`config.py`) saved `config.yaml` through `config.yaml.tmp`,
following a symbolic link at that name and `chown`ing through it. Earlier versions
of this unit ran `apconf.py up` as root on `/etc/piellybox`; with no
`setup_ap.passphrase` in the file, `up` saved one, so `piellybox` could point
`config.yaml.tmp` at `/run/piellybox/dnsmasq.conf`, get that file, add a
`dhcp-script` (dnsmasq runs it as root) and start the DHCP unit: root,
without an admin. Now the unit's first step,
`scripts/lib/hotspot-config.sh` (root), runs `apconf.py ensure-passphrase`
**as `piellybox`** (`setpriv`), so a passphrase the app could not save is
saved by the file's own user, then reads `config.yaml` as `piellybox` and
writes a copy into the unit's own directory `/run/piellybox-hotspot`
(`RuntimeDirectory=`, root's, mode 700, made on every start and removed on
stop). `apconf.py up|down` run as root with `PIELLYBOX_CONFIG_DIR` pointing
at that copy: whatever they save lands there, and `piellybox` can put
nothing in that directory. If the passphrase step fails (`unsaved`), the
unit fails, as before. The unit is also sandboxed: `ProtectSystem=strict`,
`ProtectHome=yes`, `PrivateTmp=yes`, writable only `/etc/piellybox` (for
the step run as `piellybox`), `/run/piellybox` and its own directory.
`install.sh` stops the kiosk and control units (and `piellybox`'s user
manager) before it touches the users' files, refuses a `config.yaml` that is
a symbolic link and removes a stale `config.yaml.tmp` before root writes the
config.

The config writers — `config.py`'s `_write` and the same code in
`piellybox-config`, which an admin runs with `sudo` (also for
`paired-phones.json` on `forget-phones` / `forget-phone`) — no longer write
through a fixed temporary name, and neither does the control app's writer of
`paired-phones.json` (`auth.TokenStore._write`): they create a new file with
a random name in the directory (`mkstemp`: `O_CREAT|O_EXCL`, so never an existing name or a symbolic link
`piellybox` put there), set owner and mode 600 on the open descriptor
(`fchown`/`fchmod`, never by name) and rename it over the target (a link at
`config.yaml` itself is replaced, not followed). So an admin's
`sudo piellybox-config set …` can no longer be turned into a root write of
`piellybox`'s choosing (`tests/test_install_layout.py`). A power cut between
creating and renaming that file leaves a stray `config.yaml.<random>.tmp`
(mode 600) behind; nothing removes it. A fresh install and an
upgrade with this layout, and the hotspot started from it, have run on a real
Pi; the ownership and modes themselves were not inspected there
(`hw/check.sh` does that).

### Pairing connect and the setup hotspot

**Pairing connect.** `POST /api/pair` stores the credentials (with
*remember* on, in `known_networks`, as before; with it off, in memory), then
stops the hotspot, lets NetworkManager scan once (`wifi.scan()`), and asks
the state machine for `wifi_connecting`. The poller makes the first try, and
while the 60 s window lasts retries a `not_found` / `failed` one: 3 s after
the last try once the network is in the scan list (the poller scans every
tick while offline), otherwise every 10 s. A `wrong_password` ends the
attempt at once: the TV shows *wrong password*, a password just typed on the
pairing page with *remember* on is removed from `known_networks` again, and
the network counts as not known for the rest of the session (picking it on
the TV goes to phone pairing). A "remember off" password stays in memory for
the retries of its attempt and is dropped once it worked or was turned down.

**Hotspot keeper** (`_hotspot_keeper_tick` in `app.py`, every second, from
the last poll's state — no shell-out unless it acts):

- *Auto start*: offline (the last observation has no WiFi), state
  `wifi_needed` (not the re-pick picker, which is held open while online) or
  `error`, no connect running, and both the time in that state and the time
  since the last input at least `setup_ap.auto_start` seconds → start the
  hotspot; the TV shows the pairing screen (`ap_on`). Input is: any TV-remote
  key (CEC keys through `_key_sink`, and a `{"type":"activity"}` the TV page
  sends on every key press, which covers USB keyboards), any action from the
  TV page, any phone-remote event, and any HTTP request from a non-loopback
  address (a phone on the hotspot or the LAN). Input restarts the countdown;
  it never cancels it, so a box nobody can drive always offers the hotspot.
  A failed start is retried after another `auto_start` seconds. Snapshots
  carry `ap_auto_start` (the seconds, or 0 when it would not apply) for the
  picker's hint.
- *Idle stop*: a hotspot (started by anyone, also by an earlier process) with
  no input for `setup_ap.idle_stop` seconds, counted from when it was first
  seen up, is stopped and the state machine goes back to `wifi_scan`, so a
  known network back in range is joined. Without it an automatic hotspot
  would hold the single radio for good (the watchdog leaves the radio alone
  while it is up). The pairing page requests `/api/state` every 30 s while it
  is open, which counts as input.
- *Quick stop*: a hotspot the keeper started itself (`_start_ap_now(auto=
  True)`; not one picked on the TV or left by an earlier process), on a box
  that could join a network by itself when it started (`known_networks` in
  `config.yaml`, or a saved NetworkManager WiFi profile), is stopped after
  `AUTO_AP_UNUSED_S` (120 s, or `idle_stop` if shorter; never with
  `idle_stop: 0`) when it was never used: no input since it came up and no
  new or changed line in dnsmasq's lease file (`WifiManager.ap_leases()`, a
  plain file read: a phone that joined). Use switches it to the normal idle
  stop for that run. This is for a router that is slower than the Pi after a
  power cut, or rebooting: otherwise the hotspot would hold the radio (and
  the watchdog would skip its "saved network in range" branch) for
  `idle_stop`. After the stop the next automatic start waits another
  `auto_start`. Whether the `piellybox` user can read the lease file on the
  Pi is not verified; unreadable = no leases (only input counts).

`state.transition` stays pure: the keeper and the retries are side effects in
`app.py`, and reach the state machine only through observations
(`connect_error`, `ap_on`) and the existing actions.

**Hotspot passphrase (#4).** There is no shared default. `install.sh` runs
`apconf.py ensure-passphrase` once the venv exists: when `config.yaml` has no
`setup_ap.passphrase` (or an unusable one) it writes a new random one; when
it still holds the old shared default of earlier versions it replaces it and
says so; a passphrase the user set, and `passphrase: ""` (open hotspot), are
left alone. The passphrase is never printed by the installer. The flashable
image's `piellybox.yaml` (`scripts/lib/preseed.py`) carries no passphrase, so
every card makes its own on first boot. If the file still has none when the
control app starts, it generates and saves one (and `apconf.py up` does the
same before rendering, should the app not have managed to), so the TV and
hostapd always use the same value. When `config.yaml` could not be used at
all (`Config.load_failed`: not YAML, or building the settings failed) the
box runs on defaults, and those are never saved over the file by this: a
usable `setup_ap.passphrase` in the file as read is still used, otherwise
only `setup_ap.passphrase` is written into the file as read (every other key
unchanged), or into a new file when the unreadable one was moved to
`config.yaml.corrupt`. Where even that is not safe (the unreadable file is
still in place, or `setup_ap` is not a section) nothing is written:
`ensure_ap_passphrase` answers `unsaved`, the app logs it, `apconf.py up`
refuses to start the hotspot (no phone could join a passphrase only one
process knows) and `install.sh` stops with the message. The generator
(`config.generate_passphrase`) takes 12 characters from
`abcdefghjkmnpqrstuvwxyz23456789` with Python's `secrets` (the OS's
cryptographic source), in groups of four: `k7wq-3hzp-c9ma`, about 59 bits.
`piellybox-config new-ap-passphrase` writes a new one (same alphabet), restarts
the control app and, when the hotspot is up, the hotspot (its dnsmasq
follows), so the new value is in effect at once.

The TV's pairing screen shows two steps: a WiFi-join QR
(`WIFI:T:WPA;S:<ssid>;P:<passphrase>;;`, `T:nopass` for an open hotspot; `\`,
`;`, `,`, `:` and `"` escaped with a backslash — `wifi.wifi_join_payload`)
with the SSID and the passphrase in large monospace under it, and the
pairing-page QR with its address and the pairing code. The join QR is
rendered by `GET /api/qr/hotspot`, not passed through `/api/qr?text=`, so the
passphrase never appears in a URL or the access log; the pairing-page QR
(`GET /api/qr/pair?for=setup`) holds `http://192.168.4.1:8080/pair#code=…`,
so a never-paired phone that scans it is paired by that scan.

Only the local kiosk gets the passphrase: `GET /api/config` includes
`ap_passphrase` (and `/api/qr/hotspot` answers) only for the TV's own page
(`_from_kiosk`, see
[Authentication](#authentication-and-phone-pairing)). Everyone else —
paired phones on the hotspot, the LAN or the tailnet, a captive-portal page
or Jellyfin in the kiosk — gets `ap_open` (whether the hotspot is open;
visible to anyone in range anyway) but not the passphrase.

State snapshots (`/ws`, `/api/state`) carry, besides the machine state:
`portal_open`, `home_node` (the name looked for, for the status screen's
home-node row), `config_errors` (see below) and `wifi_busy` — true while the
app is changing networks (a connect running, the TV in `wifi_connecting`, or
the setup hotspot up), read by the watchdog.

## Authentication and phone pairing

Epic #1. Only someone who can see the TV can control the box; the TV's own
page needs no token. On by default (`require_pairing: true`); the owner's
decisions: it can be switched off in `config.yaml`, and the tailnet gets no
special trust (a tailnet address is treated like a LAN one). The code is in
`src/control_app/auth.py` (the code and the token file, no FastAPI) and the
`_deny` / `_ws_admit` rules in `app.py`. Pairing one phone with the code, and
it staying paired after a reboot, have worked on a real Pi; the rest has run only in tests and in desktop and
headless Chrome.

**Who is calling.**

- *The kiosk* (`_from_kiosk`): the request's peer is loopback, **and** its
  `Host` header is `127.0.0.1`, `localhost` or `[::1]` with the app's port,
  **and** it comes from the PiellyBox UI's own origin: `Origin` is
  `http://127.0.0.1:8080` / `http://localhost:8080` / `http://[::1]:8080`
  when the browser sends one (every POST/PUT and WebSocket), otherwise
  `Sec-Fetch-Site: same-origin` (Chromium sends no `Origin` on a same-origin
  GET). Loopback alone is not enough: a captive-portal sign-in page or
  Jellyfin shown in the kiosk also connects from loopback, but with its own
  `Origin` / `Sec-Fetch-Site: cross-site`. The Host check is the DNS-rebinding
  guard: a page whose own name was re-pointed at `127.0.0.1:8080` is
  same-origin with itself, but its `Host` is its own name. A request
  tunnelled or proxied in (an SSH tunnel to another port, `tailscale serve`)
  carries another `Host` and is not the kiosk — except an SSH tunnel to the
  very same port with the same address, which only someone who can log in
  to the box can make.
- *A paired device*: presents a device token, as the `piellybox_token`
  cookie (browsers) or `Authorization: Bearer <token>` (programs).
- *A local program* (`_local_program`): loopback, local `Host`, and none of
  the headers browsers add (`Origin`, `Sec-Fetch-*`). May read
  `GET /api/state` only: `watchdog.sh` polls it with `curl` for
  `wifi_busy`. Nothing else. (`kiosk-session.sh` waits for the app on the
  open `/health`.)
- *Anybody else*: the pages, `/health` and the pairing endpoints.

**Framing.** Every HTML page is sent with `X-Frame-Options: DENY` and
`Content-Security-Policy: frame-ancestors 'none'`, so another site cannot
show a PiellyBox page in a frame and trick a paired phone (or the TV) into
pressing its buttons (clickjacking).

**Requests from another site** are refused on every API route and both
WebSockets, with or without a token, also with `require_pairing: false`
(`_same_origin`): an `Origin` header must equal the address the request was
sent to (`Host`), and without one `Sec-Fetch-Site` must be absent,
`same-origin` or `none`. A refused WebSocket is turned down before the
upgrade (HTTP 403).

**Host names** (`_box_host`, against DNS rebinding). A page on another site
that re-points its own name at the box's address is same-origin with
itself, so the same-site rule lets it through. So these requests also need a
`Host` header that names the box (otherwise HTTP 403, "unknown host name"; a
WebSocket is refused before the upgrade):

- always, the pairing routes (`GET /api/auth/status`, `POST /api/auth/pair`,
  `POST /api/auth/show-code`): otherwise a rebinding page open in a phone's
  browser on the LAN could pop the code on the TV, spend wrong codes from
  that phone's address (making the phone wait, and counting towards the
  lockout for everyone), and, with a lucky guess, get a token cookie for its
  own name;
- with `require_pairing: false`, every API route and both WebSockets, since
  there is no token to stop a rebinding page.

Names that count as the box:

- any IP address, with or without the port: the LAN address, the tailnet
  address, the hotspot's `192.168.4.1`, `127.0.0.1` (IPv6 literals too,
  though the app listens on IPv4 only today: uvicorn `--host 0.0.0.0`). A
  rebinding page always has a name; a page whose origin is an address is a
  page of whatever answers at that address;
- the box's whole MagicDNS name from `tailscale status --json`
  (`Self.DNSName`, read by the 3 s poller), e.g.
  `piellybox.tail1234.ts.net`. Only that one: another tailnet's
  `piellybox.<other>.ts.net` is public DNS that tailnet's owner controls;
- `localhost`, the system host name (first label of `gethostname()`),
  `device_name`, `tailscale.hostname`, and the first label of the MagicDNS
  name (it differs from `tailscale.hostname` when Tailscale de-duplicated
  the name, `piellybox-1`, or it was renamed in the admin console), each
  alone or followed by exactly one of `.local` (mDNS), `.lan`, `.home.arpa`
  or `.internal`, e.g. `piellybox.local` but not `piellybox.evil.local`.
  Nobody can register such a name in public DNS, so a rebinding page cannot
  use one. A trailing dot is ignored.

Any other name is refused, including `<box name>.<a public domain>` and
names a home router hands out under another suffix (for example
`piellybox.fritz.box`): pair a phone (and, with pairing off, open the box)
by its address or one of the names above. The QR codes and the remote URL
the TV shows use the IP address, so the usual way in is not affected. There
is no config key to add names. The pages, `/health` and the kiosk are not
affected. With pairing on, the other API routes do not check the `Host`:
they need a token, and a rebinding page cannot get one, since the pairing
routes refuse its name.

**Routes.**

| Route | Who |
|---|---|
| `GET /`, `/pair`, `/remote` (pages), `GET /health`, `/dev/*` (dev app only) | anyone |
| `GET /api/auth/status`, `POST /api/auth/pair`, `POST /api/auth/show-code` | anyone, same-site only |
| `GET /api/auth/code`, `POST /api/auth/code` (fresh code, ends a lockout), `GET /api/qr/pair`, `GET /api/qr/hotspot` | the kiosk only (403 otherwise) |
| `GET /api/state` | kiosk, paired device, or a local program |
| everything else: `POST /api/auth/forget`, `GET /api/auth/devices`, `POST /api/auth/devices/forget`, `GET/PUT /api/config`, `POST /api/pair`, `POST /api/ap`, `GET /api/scan`, `GET /api/qr`, `POST /api/portal/*`, `POST /api/kiosk/*`, unknown paths (`/docs`, `/openapi.json`) | kiosk or paired device (401 otherwise; 403 from another site) |
| `WS /ws`, `WS /ws-remote` | kiosk or paired device; otherwise accepted and closed at once with code **4401** (from another site: refused, HTTP 403) |

`GET /api/config` still gives `ap_passphrase` only to the kiosk, and never
returns the Tailscale auth key or WiFi passwords (only the network names).
With `require_pairing: false` every route that needs a token is open again
(the behaviour of earlier versions) to requests whose `Host` names the box
(above); the same-site rule and the kiosk-only routes stay.

**The code on the TV** (`auth.Pairing`): 6 decimal digits from Python's
`secrets`, shown as `123 456`, valid for 5 minutes (`CODE_TTL`) and for one
pairing: a right code is used up at once and the TV fetches the next one. A
new code is made when the TV asks for one and the last one was used or ran
out. It is compared in constant time. The TV shows it on the hotspot
screen (inside the pairing-page QR as `#code=…`), on the captive-portal
screen (inside the phone-remote QR) and in a *Pair a phone* panel (status
screen button, or when a phone asks — below). It travels in the URL's
`#fragment`, which browsers never send to the server, so it is not in any
access log; the pages remove it from the address bar.

**Wrong codes** are limited in two ways (`auth.Pairing`). An answer refused
by either one (HTTP 429 with `Retry-After`; `retry_after` in the body) is
not checked and not counted.

- *Per client address.* Each address may send 3 wrong codes (`ADDR_FREE`)
  without waiting. From the 3rd on, each wrong code makes that address wait
  10 s (`ADDR_WAIT_FIRST`), then 20 s, 40 s, and so on up to an hour
  (`ADDR_WAIT_MAX`). Other addresses are not held up. An IPv6 address
  counts as itself, not by its /64: a guest network or the tailnet puts
  every client in one /64, so one guesser would hold up every other phone;
  rotating addresses still meets the lockout for everyone below. An
  IPv4-mapped address counts as the IPv4 one. (The app listens on IPv4 only
  today, so this matters only if it is ever bound to `::`.) At most 256 addresses are
  kept (`MAX_ADDRS`; the one with the oldest wrong code goes first), each
  for a day after its last wrong code (`ADDR_FORGET`). A right code clears
  that address's count. `GET /api/auth/status` reports the caller's own
  wait. The address is the connection's own: the app runs with uvicorn's
  `--no-proxy-headers` (`piellybox-control.service`, `dev/run_dev.py`), so
  an `X-Forwarded-For` header, which uvicorn would otherwise believe from
  loopback, cannot choose it.
- *For everyone together*, since an attacker can use many addresses: 10
  wrong codes in a row from any addresses (`MAX_FAILS`) void the code on
  the TV and refuse every code for 60 s, doubling with each further
  lockout up to an hour, until a phone pairs successfully. That bounds
  guessing to about 10 tries an hour against a fresh 1-in-a-million code
  each time. One address alone reaches the 10 only after about 20 minutes
  of waits (10 + 20 + … + 640 s), and then locks the others out for 60 s;
  its next 10 take hours.

Someone at the TV clears both: the TV page sends `POST /api/auth/code`
(kiosk only; `Pairing.reset`) when *Pair a phone* is pressed with the TV
remote and when the hotspot or captive-portal screen comes up, which ends
the lockout, forgets every address's wrong codes and makes a new code. A
phone's *Show it* request (below) only opens the panel and never resets
anything. Restarting the control app also clears both. The box sees each
phone's own address on the LAN and the tailnet; on the hotspot every phone
has its own DHCP address too. Behind NAT or a proxy (not a set-up the box
has) all clients would share one address and one count.

**Asking for the code from a phone.** A phone that is not paired can press
*No code on the TV? Show it* (`POST /api/auth/show-code`, once per 10 s for
everyone). The TV page opens the *Pair a phone* panel for 2 minutes. If the
kiosk shows Jellyfin (its host is the `jellyfin_url` host, a server the owner
trusts), the code is drawn over the Jellyfin page through CDP
(`Runtime.evaluate`) and removed once used. Over any other site's page (a
captive-portal sign-in page) it is **not** drawn, since that page could read
it; the phone is told to press Home on the TV remote first.

**Device tokens** (`auth.TokenStore`): 32 random bytes (`secrets.token_urlsafe`),
given to the phone once as an `HttpOnly`, `SameSite=Strict` cookie that lasts
400 days (refreshed whenever the phone checks `/api/auth/status`), never
shown to page scripts. The box keeps only their SHA-256, each with a device
record, in `/etc/piellybox/paired-phones.json` (mode 600, owner kept as the
file's or else the directory's, i.e. the `piellybox` service user; at most
50, oldest dropped):

```json
{"version": 2, "devices": {"<sha256 of the token>": {
  "name": "Chrome on Pixel 8", "paired": "2026-12-23T10:00:00",
  "last_seen": "2026-12-23T18:30:00", "label": "<User-Agent at pairing>"}}}
```

`name` is what was typed in *Name this phone* on the remote page's pairing
form, or else made from the User-Agent ("Chrome on Pixel 8", "Safari on
iPhone"). `last_seen` is the last request with the token; it is kept in
memory and written to the file at most once an hour per phone
(`SEEN_WRITE_EVERY`), so the SD card is not written on every request.
Times are the box's local time. A phone's **id** in lists and revocation is
the first 12 hex digits of the hash (`auth.device_id`): not the token, and
not enough of the hash to stand for it. The file before device records
(`{"devices": {hash: {"paired", "label"}}}`, no `version`) is read as it is:
every phone in it stays paired, its name is made from the stored
User-Agent, and the next write (that phone's next request, or any pairing)
adds the new fields. Tokens do not expire on the box; they survive reboots.
The file is re-read whenever it changes on disk, so a revocation from the
command line counts on the next request. A file that cannot be read pairs
nobody. It is written like `config.yaml`: a new file with a random name in
the same directory (`mkstemp`), mode and owner set on the open descriptor,
renamed over the old one.

**Paired phones, one by one.** `GET /api/auth/devices` (kiosk or paired
device) lists them: `{"devices": [{"id", "name", "paired", "last_seen"}],
"this": <the caller's id, or null for the TV>}`. `POST
/api/auth/devices/forget` with `{"id": …}` (kiosk or paired device) revokes
one (404 if there is no such phone) and closes the WebSockets its token
opened (code 4401). Where:

- the TV: *Paired phones* on the status screen opens a list, each row with
  its pairing date and last use (↑↓, scrolling to keep the selected row in
  view; OK forgets the selected phone after a confirmation; *Forget every
  phone*, *Close*; Back closes);
- the remote page: *Phones* at the top lists them, marks *this phone*, and
  has *Forget* on each and *Forget every phone*;
- SSH: `sudo piellybox-config phones` lists id, name, paired and last-seen
  times; `sudo piellybox-config forget-phone <id>` revokes one and restarts
  the control app.

A paired phone can see every paired phone's name and times and revoke any
of them, as it could already revoke all of them at once.

**Forget every paired phone.** `POST /api/auth/forget` (kiosk or paired device),
from *Forget every phone* in the TV's or the remote page's list, and
`sudo piellybox-config forget-phones` empty the token file, the calling
phone's token too. The TV's list is on its status screen (`ts_connecting`,
and the menu reached from Jellyfin with the return key, see
[Return from Jellyfin](#return-from-jellyfin)); a lost phone can also be
revoked from another paired phone or over SSH. Letting a paired phone forget
phones grants nothing new: it can already do everything the TV can. The app
also closes every WebSocket a token opened (code 4401); the CLI restarts the
control app, which drops them too. A socket's token is checked again on
every message it sends.

**Pages.** `remote.html` and `pair.html` ask `GET /api/auth/status` first:
not paired → a code field (pre-filled from a QR's `#code=…`, which pairs
without typing), and a button to show the code on the TV. A `/ws-remote`
closed with 4401, or a 401 from the API, brings that field back with "the
box does not know this phone (any more)" instead of reconnecting for ever.
The cookie belongs to the address the phone used: paired on the hotspot
(`192.168.4.1`), the phone pairs again at the box's LAN or tailnet address,
and again if the box gets another address from DHCP.

**Known limits.** No TLS: the code (when typed) and the token cross the
network in clear, so anyone who can watch the WiFi traffic (an open hotel
network, a shared WPA2 passphrase) can copy a token. Pairing is
all-or-nothing: a paired phone can do everything the TV page can except see
the hotspot passphrase, show the code or clear a pairing lockout. With
pairing off, the box has only the `Host` allowlist above against DNS
rebinding, and anyone who reaches it by address can use it. Someone with
many addresses (or one address for about 20 minutes) can still lock pairing
for everyone until someone at the TV presses *Pair a phone*. The token file
is written under the store's lock, with an `fsync`, and `valid()` runs on
the event loop for every request: while a pairing or a revoke is writing,
other requests wait for that write (on an SD card, possibly tens to
hundreds of milliseconds), and `valid()` itself writes last-seen on the
event loop at most once an hour per phone. If `piellybox-config
forget-phone` replaces the file between the app's re-read and such a
last-seen write, the revoked phone could come back; the CLI's restart of
the app closes that window in practice. None of the
limiter, the device list or the `Host` allowlist has run on a real Pi or
phone yet: only in tests and headless Chrome.

**Chromium's DevTools port.** The kiosk drives its page through CDP on port
9222 (`--remote-debugging-port=9222` in `scripts/kiosk-session.sh`; the
`--remote-debugging-address=127.0.0.1` there is only honoured in headless
mode, so Chromium's own default is what holds): Chromium listens on
`127.0.0.1` only, so the port is not reachable from other hosts. Checked with a desktop Chrome
(`lsof` shows `127.0.0.1:9222 (LISTEN)`); not yet on the Pi. To check a box:
`sudo ss -ltnp | grep 9222` must show only `127.0.0.1:9222` (or `[::1]`),
and from another machine `curl -m 3 http://<box>:9222/json/version` must
fail (`sudo ./hw/check.sh` does the first of these). Any local program can still use it, and through it everything the
kiosk can do.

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
jellyfin_address: ""      # optional IP for jellyfin_url's host instead of DNS
wifi_country: ""          # "" = keep the system's (install.sh records it here)
portal_probe_url: http://connectivitycheck.gstatic.com/generate_204   # "" = off
require_pairing: true     # phones pair with the TV's code; false = open (#1)
tailscale:
  auth_key: ""            # one-time; cleared after first use
  hostname: piellybox
  home_node: jellyfin     # Tailscale name of the node running Jellyfin
setup_ap:
  ssid: PiellyBox-Setup
  passphrase: k7wq-3hzp-c9ma   # per box, written by install.sh; "" = open hotspot
  ip: 192.168.4.1              # a /24 is assumed
  interface: wlan0
  channel: 6                   # 2.4 GHz, 1-13
  auto_start: 60               # s without input before the hotspot starts itself; 0 = never
  idle_stop: 600               # s an unused hotspot stays up; 0 = never
kiosk:
  return_key: home             # TV-remote key: Jellyfin <-> PiellyBox menu
  auto_return: 15              # s out of ready with Jellyfin shown; 0 = never
known_networks: {}        # SSID → {password, last_used}; filled in by pairing
```

| Key | Consumed by |
|---|---|
| `device_name` | control app: stored and exposed via `/api/config` only |
| `jellyfin_url` | control app: `/health` check, the banner, and the URL the SPA navigates to when `ready` |
| `jellyfin_address` | control app: where the `/health` check connects for the URL's host; `kiosk-session.sh` (Chromium `--host-resolver-rules`, read at kiosk start). Empty = DNS. For names only a home-LAN DNS server can resolve (the box does not accept subnet routes). Cleared when *Edit server* changes the URL's host |
| `wifi_country` | `apconf.py` (`country_code` in the generated hostapd config, none when empty); `install.sh` and `piellybox-config set wifi_country` (set the system WiFi regulatory domain — only when the file names a country; when it is empty or absent `install.sh` keeps the system's, e.g. from Raspberry Pi Imager, and writes it here) |
| `portal_probe_url` | control app: captive-portal probe (`connectivity.py`) and the URL the kiosk opens to reach the sign-in page; plain `http://` only, empty = detection off |
| `require_pairing` | control app: `true` (default, also when the key is missing) = every device but the TV's own page needs a device token from pairing; `false` = no token needed, as before #1. Only YAML `true` / `false`. `piellybox-config pairing on\|off` |
| `tailscale.auth_key` | control app → `tailscale up --auth-key=…`, then cleared from the file |
| `tailscale.hostname` | control app → `tailscale up --hostname=…` |
| `tailscale.home_node` | control app: the peer it looks for in `tailscale status --json` |
| `setup_ap.ssid` | `apconf.py` (hostapd `ssid`); control app (shown on the TV pairing screen) |
| `setup_ap.passphrase` | `apconf.py` (hostapd WPA2 passphrase; empty = open hotspot, no WPA lines); control app (shown on the TV, in the WiFi-join QR; given only to the local kiosk). No shared default: written per box by `install.sh` (`apconf.py ensure-passphrase`), else by the control app at start; `piellybox-config new-ap-passphrase` |
| `setup_ap.auto_start` | control app: seconds without input, offline on the picker or a WiFi error screen, before the hotspot starts by itself; 0 = never (default 60) |
| `setup_ap.idle_stop` | control app: seconds a hotspot with no input stays up before it is stopped and the box scans again; 0 = never (default 600) |
| `setup_ap.ip` | `apconf.py` (interface address `/24`, dnsmasq DHCP range and gateway); control app (pairing URL / QR) |
| `setup_ap.interface` | `apconf.py` (hostapd + dnsmasq `interface`, the device taken from NetworkManager) |
| `setup_ap.channel` | `apconf.py` (hostapd `channel`) |
| `kiosk.return_key` | control app: the TV-remote key that brings up the PiellyBox menu over Jellyfin and goes back from it — `home` (Root Menu, default), `back_long` (Back held 1 s; a short Back still goes to the page), `red`, `green`, `yellow`, `blue`; read at start (`piellybox-config set return_key …` restarts the app). See [Return from Jellyfin](#return-from-jellyfin) |
| `kiosk.auto_return` | control app: seconds out of `ready` (other than `portal`, which returns at once) with Jellyfin on screen before the kiosk is sent to the PiellyBox screen; 0 = never (default 15) |
| `known_networks` | control app: auto-connect to known networks in range; written when a network is paired |

Who writes it: `install.sh` (creates it from the example, or from
`PIELLYBOX_CONFIG`, only if it does not exist; records the system's WiFi
country when the file names none), `scripts/piellybox-config`
(`show` / `set` for `jellyfin_url`, `jellyfin_address`, `home_node`,
`ts_auth_key`, `wifi_country`, `ap_ssid`, `ap_passphrase`, `ap_auto_start`,
`ap_idle_stop`, `portal_probe_url`, plus `new-ap-passphrase`, `pairing
on|off` for `require_pairing`, `phones` (lists `paired-phones.json` next to
the config file), `forget-phone <id>`, which removes one phone from it, and
`forget-phones`, which empties it;
atomic write, then restarts the control app, and the kiosk when
`jellyfin_address` changes), the control app itself (atomic rewrite when a network is paired,
the auth key is used, or the server is edited from the TV), and for the
flashable image `scripts/lib/preseed.py` (writes `piellybox.yaml` on the boot
partition, which the first boot passes to `install.sh`).

When it is read: the control app loads it once at start; `apconf.py` reads it
each time the hotspot starts (and validates it — `install.sh` runs the same
validation and fails on an unusable `setup_ap` / `wifi_country`). The setup
hotspot passphrase is the box's own (see
[Pairing connect and the setup hotspot](#pairing-connect-and-the-setup-hotspot)).

How it is read (`Config.load`, also used by `apconf.py`):

- YAML with only `true`/`false` as booleans, so `wifi_country: NO` (Norway)
  stays `"NO"` (plain YAML 1.1 reads it as `false`); `piellybox-config` reads
  the file the same way. Writers quote such words.
- Each setting is checked on its own (type, and the same rules as
  `apconf.py` / `piellybox-config`: URL schemes, IP addresses, 2-letter
  country, hotspot SSID/passphrase/channel 1–13, …). A missing setting takes
  its default silently; one that is present but unusable takes its default,
  is logged, and is listed in `config_errors`. The hotspot passphrase has no
  default: a missing or unusable one is replaced by a newly generated one,
  which the next save writes to the file. For the two secrets
  (`tailscale.auth_key`, `setup_ap.passphrase`) the message names the setting
  only, never the value or the fallback: `config_errors` is served by
  `/api/state` and `/api/config` to every paired phone (to anyone on the
  network with `require_pairing: false`). A section that is not a mapping
  (`tailscale: x`) counts as unusable for all its settings. Under
  `known_networks`, a bare string (`Home: pw`) is used as the password and
  reported; anything else unusable is skipped and reported.
- The TV shows a "Settings problem" bar at the bottom of every PiellyBox
  screen while `config_errors` is not empty (with the first problem), and
  *Diagnostics* lists them all. It is not visible once Jellyfin is on screen.
- A file that is not YAML at all is moved to `config.yaml.corrupt` and the app
  runs on defaults, with a notice too.
- Saving (`Config.save`) writes the settings into the mapping it read, so keys
  this version does not know survive; a setting that was unusable is left as
  the user wrote it unless the app itself changed it (the notice stays until
  it is fixed). Comments are not kept.

## Failure handling / watchdog

`piellybox-watchdog.service` (`scripts/watchdog.sh`, every 10 s): if
`tailscaled` is not running, restart it; if WiFi is down, bring up the saved
NetworkManager WiFi profile of the strongest network in range (profiles are
matched by their SSID, not their name). It leaves the radio alone while the
setup hotspot is up, and while the control app is changing networks:
`GET /api/state` (3 s timeout) answering `"wifi_busy":true`. Without that
check, the radio being briefly down mid-switch (profile delete → connect)
let the watchdog bring the *old* network back. If the app does not answer,
the watchdog reconnects as before. "WiFi down" is read from NetworkManager's
cached list (`device wifi list --rescan no`), so the check itself never
triggers a scan; only when WiFi is down does it list networks with a scan.
It does not surface diagnostics — the error screen comes from the state
machine's 60 s stuck timeout. A small race remains: a connect the app starts
in the moment after the watchdog asked can still meet a watchdog reconnect.

The watchdog does not act on a captive portal, and needed no change for it:
behind a portal the WiFi link is active, so the reconnect branch is skipped,
and `tailscaled` is running (it just cannot reach its servers), so it is not
restarted. Both checks ask "is it running / associated", never "is the
internet reachable". The control app does not reconnect WiFi or restart
Tailscale on loss of internet either, so a pending portal can wait
indefinitely.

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
(64-bit), reachable three ways: run from a checkout, downloaded on its own
(it then fetches the source tarball named by `PIELLYBOX_REPO` /
`PIELLYBOX_REF` / `PIELLYBOX_TARBALL`, by default
`github.com/arcturus/piellybox`; `PIELLYBOX_REF` is a branch, a tag or a
commit, `refs/heads/…` / `refs/tags/…` when a name is both, and becomes
`<repo>/archive/<ref>.tar.gz`), or
on the first boot of a flashable image. The whole script is one function,
`main`, called on its last line with stdin from `/dev/null`: a piped download
cut short defines no complete `main` and runs nothing, and no command it runs
can read the rest of the script from bash's stdin. Re-running it converges a
box to the current layout (root-owned `/opt/piellybox`, the kiosk as
`piellybox-kiosk`, the homes in `/var/lib`): it stops the kiosk and control
units, moves `piellybox`'s home from `/opt/piellybox` to
`/var/lib/piellybox`, takes the kiosk's groups off `piellybox` (it keeps
`video` for `/dev/cec0`), moves the old Chromium profile (with the Jellyfin
login), `.pki` and WirePlumber state from `/opt/piellybox` to
`/var/lib/piellybox-kiosk`, and moves anything else left in `/opt/piellybox`
other than `src`, `scripts`, `services`, `venv` and `.installed` to
`/var/backups/piellybox-old-home` (root only). The config, the saved
networks (NetworkManager's) and Tailscale's state (`/var/lib/tailscale`) are
not touched. `scripts/build_image.sh` builds that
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
(see [`status.md`](status.md)).
