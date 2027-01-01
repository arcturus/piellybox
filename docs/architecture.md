# Architecture

## Design goals

1. Zero peripheral assumptions. The only inputs are the TV remote (HDMI-CEC), a
   phone browser (pairing and remote) and power. No keyboard or mouse is needed.
2. One status screen. It appears while WiFi is up and the home link is coming
   up. It shows which of WiFi, Tailscale and Jellyfin is up, and offers re-pick,
   edit-server and diagnostics. You can bring it up again from inside Jellyfin
   (see [Return from Jellyfin](#return-from-jellyfin)).
3. Growth without a rewrite. The input layer and the connectivity layer are both
   interfaces with swappable backends (see [Input backends](#input-backends) and
   [Connectivity backends](#connectivity-backends)).
4. One config file and one installer. `/etc/piellybox/config.yaml` is the single
   source of truth, for the hotspot too. `scripts/install.sh` is the only
   install procedure, and the flashable image runs it on first boot.

## Layers

![Block diagram: the TV remote and the phone send input to the control app, which drives the kiosk, the WiFi and Tailscale; the kiosk opens Jellyfin at home, and a watchdog reconnects the WiFi](diagrams/layers.svg)

- Kiosk (Chromium `--kiosk`): one tab. It shows the PiellyBox page (splash, WiFi
  picker, setup QR codes, sign-in, status), a network's sign-in page or
  Jellyfin. The page gets the live status over a WebSocket and opens
  `jellyfin_url` itself.
- Control app (FastAPI, `0.0.0.0:8080`, paired devices only):
  - `StateMachine` (`state.py`)
  - `WifiManager` (`wifi.py`): nmcli, and the two hotspot units
  - `connectivity.py`: the captive-portal HTTP probe
  - `TailscaleManager` (`tailscale.py`): the tailscale CLI
  - `InputBridge` (`input_bridge.py`): `CECBackend` runs `cec-client -d 8` in a
    thread and passes the keys on with xdotool
  - `PointerRouter` (`pointer.py`): the phone remote (`/ws-remote`).
    `CdpSink.navigate` sends the kiosk tab to a sign-in page and back.
  - the phone pairing page (`/pair`) and `/api/pair`
- Watchdog (`watchdog.sh`): reconnects the WiFi unless the app is changing
  networks, and restarts `tailscaled` if it stopped (not drawn).
- systemd units: `piellybox-control`, `-kiosk`, `-watchdog`, `-hostapd` and
  `-dnsmasq`. The last two are the setup hotspot.

The control app lets the TV's own page in without a token. Every other device
pairs once, with a code shown on the TV (see [Authentication and phone
pairing](#authentication-and-phone-pairing)). There is no TLS, so tokens travel
in clear on the network.

## Kiosk session (no desktop)

The base OS is Raspberry Pi OS Lite. It has no desktop, display manager or
window manager.

`piellybox-kiosk.service` runs as its own user, `piellybox-kiosk`. Its home is
`/var/lib/piellybox-kiosk` and its groups are `video`, `render`, `audio`,
`input` and `tty`. This user has no sudo rules and cannot read `/etc/piellybox`,
so a compromised Chromium gets neither (see [Privileges and root-owned
code](#privileges-and-root-owned-code)). The control app runs as another user,
`piellybox`.

### Start-up steps

The unit has a login session on tty7. It runs `scripts/kiosk-session.sh` in
three steps:

1. `prepare` (`ExecStartPre`, as root, never failing) runs
   `src/control_app/jellyfin.py chromium-rule` as `piellybox`, with `setpriv`.
   Only that user can read the config. The step writes the result to
   `/run/piellybox/kiosk-host-rules`: `MAP <jellyfin host> <address>` when
   `jellyfin_address` is set, and an empty line otherwise.
2. `xinit` (`ExecStart`) writes a new random X cookie to
   `$RUNTIME_DIRECTORY/Xauthority` (`/run/piellybox-kiosk`, mode 700). The
   cookie is a MIT-MAGIC-COOKIE, 16 bytes from `/dev/urandom`. `xauth` gets it
   on stdin, never on a command line. The step then starts a bare Xorg with
   `xinit` (`:0 vt7 -nolisten tcp -nocursor -auth <that file>`). The script
   itself is the only X client.
3. The session prepares the screen and starts Chromium:
   - `xhost +si:localuser:piellybox` lets the control app's user, and only that
     user, use the display. The check is by uid over the local socket. The
     control app needs the display for the `xdotool` keys of the CEC bridge and
     for the pointer fallback. Its unit has `DISPLAY=:0` and no cookie.
   - It turns off screen blanking.
   - It reads the screen size with `xrandr`, so that Chromium can fill the
     screen without a window manager. The fallback is 1920x1080.
   - It waits up to 60 s for the control app.
   - It `exec`s Chromium.

Chromium gets these flags:

- `--kiosk`.
- `--user-data-dir=$HOME/.chromium-kiosk`, which is
  `/var/lib/piellybox-kiosk/.chromium-kiosk`. This profile is persistent, not
  incognito, so the Jellyfin login survives reboots.
- `--remote-debugging-port=9222 --remote-debugging-address=127.0.0.1`, for
  DevTools (CDP).
- `--host-resolver-rules=…`, when the rule file has a rule.

When Chromium exits, X exits and systemd restarts the unit. The kiosk unit
`Wants=` the control unit and does not `Requires=` it, so a restart of the
control app does not kill the kiosk.

Before X starts, the unit runs `chvt 7` as root. systemd-logind gives the
graphics devices only to the session on the active console, and at boot that is
tty1. Without `chvt`, Xorg gets "paused" devices, finds no screen and exits in a
loop.

This start-up has run on a Pi 4 (Raspberry Pi OS Lite 64-bit, trixie) installed
with `install.sh`, with the TV on HDMI0. It has run on a box upgraded from the
older layout and on a fresh install.

### DevTools on loopback

DevTools listens on loopback only. That is Chromium's default. The
`--remote-debugging-address` flag says the same, but recent Chromium honours it
only in headless mode, so the default is what holds.

On loopback, DevTools has no authentication. Any local process, of any user, can
drive the browser through it. The control app, which is another user, drives the
TV page this way. It also means that the kiosk is at most as trusted as every
local user.

Nobody has checked on a Pi yet that `ss -ltnp` shows 9222 bound to `127.0.0.1`
only. [Chromium's DevTools port](#chromiums-devtools-port) says how to check.

### Files that install.sh writes for the kiosk

- `/etc/X11/Xwrapper.config` lets the service start the X server.
- `/etc/chromium/policies/managed/piellybox.json` holds Chromium managed
  policies. They turn off what nobody can dismiss on a kiosk: the save-password
  bubble and leak warnings, address and card autofill, translate, and the
  permission prompts for notifications and location. Jellyfin keeps its own
  login token, so it needs no password manager.

### Sound

PipeWire (`pipewire`, `pipewire-pulse`, `wireplumber`) runs as user services of
the kiosk's login session. It therefore runs as `piellybox-kiosk` and keeps its
state in that user's home. `install.sh` enables the user units globally.
Chromium plays through PipeWire because, on a real Pi 4, Chromium on plain ALSA
played nothing over HDMI while `speaker-test` did.

`install.sh` also sets two things:

- `dtparam=audio=off` removes the headphone jack's card, which is otherwise card
  0, the default. HDMI is then the only output.
- `/etc/wireplumber/wireplumber.conf.d/50-piellybox.conf` makes outputs start at
  full level. WirePlumber's default is 40%, and with it the TV had to be turned
  up. You set the volume on the TV.

## State machine (`state.py`)

The states are exactly `splash`, `wifi_scan`, `wifi_needed`, `wifi_connecting`,
`portal`, `ts_connecting`, `ready` and `error`. The happy path is `splash →
ts_connecting → ready`. `wifi_needed` is the picker, and pairing happens there
too. `portal` means that WiFi is up but the network wants its sign-in page
completed first.

![State diagram: from power-on the box looks for WiFi, joins a network or asks for one, signs in if needed, reaches home and opens Jellyfin; failures lead to an error screen that OK retries](diagrams/state-machine.svg)

Amber is a normal start on a known network. `splash` and `wifi_scan` share a box
because they behave the same. The diagram shows the main moves only. Among
others, it leaves out:

- a dropped WiFi (`portal` and `ts_connecting` go to `wifi_needed`)
- a change of network from the menu
- `error` recovering by itself

When a transition in `state.py` changes, update
[`diagrams/state-machine.svg`](diagrams/state-machine.svg) too. If the
transition involves `portal`, also update
[`diagrams/portal-states.svg`](diagrams/portal-states.svg).

`portal` is entered and left like this:

![State diagram: when the probe finds a sign-in page the box enters portal; it leaves for ts_connecting when the probe clears, for wifi_needed when WiFi drops, and for ready when home answers anyway](diagrams/portal-states.svg)

*WiFi comes up* stands for `splash`, `wifi_scan`, `wifi_needed` and
`wifi_connecting`. *Sign-in page* means that the probe says `portal`. *Probe
clears* means that it no longer does, and `ts_connecting` then gets a fresh 60 s
timer. The exact conditions are in [Portal transitions](#portal-transitions).

### What the poller reads

A background poller drives the transitions. Every 3 s it reads:

- Is WiFi up? The source is `nmcli -t -f ACTIVE,SSID device wifi list --rescan
  no`, which is NetworkManager's cached list. The default, `--rescan auto`,
  rescans whenever the list is older than 30 s, and that takes the radio
  off-channel during playback. While connected, the poller also reuses the last
  scan and does not look up saved profiles.
- Which known networks are in range? The poller checks this only while not
  connected. Known networks are those in `known_networks`, plus those that
  NetworkManager has a saved WiFi profile for.
  - A profile is matched by its SSID and not by its name, because Raspberry Pi
    Imager calls its profile `preconfigured`.
  - The boot splash waits up to 60 s for one of these networks before it shows
    the picker.
  - Profiles are read with unprivileged `nmcli -t -f NAME,TYPE connection show`
    and `nmcli -g 802-11-wireless.ssid connection show id <name>`, cached for 10
    s.
- Is Tailscale online? The source is `tailscale status --json`, field
  `Self.Online`. The home node is then matched against the HostName and DNSName
  of each online peer.
- If Tailscale is not up, is it a login problem? The same output says so
  (`TailscaleManager.login_state`), and the answer travels as `ts_login`:
  - `key_expired`: `Self.Expired`, a `Self.KeyExpiry` in the past, or a Health
    message about an expired key
  - `needs_login`: `BackendState` is `NeedsLogin`
  - `needs_approval`: `BackendState` is `NeedsMachineAuth`
- Is Jellyfin reachable? The poller sends an HTTP GET to
  `<jellyfin_url>/health`, but only once the home node is online. With
  `jellyfin_address` set (`jellyfin.py`), the request connects to that IP and
  does not resolve the URL's host. The Host header, the TLS SNI and the
  certificate check still use the host name.
- Is there a captive portal? The poller sends one HTTP probe to
  `portal_probe_url` (see [Captive portals](#captive-portals)). The result
  travels in the observation as `connectivity`: `full`, `portal`, `limited` or
  `none`.

### Failures and timeouts

The observation reports a failed WiFi connect as `connect_error`, taken from
nmcli's error text (`wifi.classify_connect_error`):

| `connect_error` | nmcli's text | Result |
|---|---|---|
| `wrong_password` | *Secrets were required, but not provided*, or an invalid PSK | `error` at once, with the step `wrong password` |
| `not_found` | *No network with SSID … found*, or *… could not be found* | the poller retries, and after 60 s the step is `network not found` |
| `failed` | anything else | the poller retries, and after 60 s the step is `wifi connect timed out` |

The retries are described in [Pairing
connect](#pairing-connect-and-the-setup-hotspot).

The stuck timeout is 60 s. After it, `wifi_connecting` and `ts_connecting` go to
`error`, and the splash falls through to the picker if a known network never
connects. An expired Tailscale node key (`ts_login` is `key_expired`) is the
exception. It does not fix itself, so it sends `ts_connecting` to `error` at
once.

For `ts_connecting`, the error step names the cause:

- `tailscale key expired`
- `tailscale not logged in`
- `tailscale device not approved`
- otherwise `tailscale not up`, `home node offline` or `jellyfin unreachable`

`error` stays until the failing step recovers or the user retries. `portal` has
no stuck timeout, because the user is working through a web form.

### Portal transitions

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

An expired portal session needs no special case. The home link drops, `ready`
falls back to `ts_connecting` and the probe says `portal`. The next poll then
enters `portal`, without the 60 s wait for the generic error.

### Hand-off to Jellyfin

The SPA subscribes via WebSocket and re-renders on each state change. In
`ready`, it does `location.href = jellyfin_url` in the same single tab. It does
not do so when the PiellyBox menu was asked for (`menu_open`, see [Return from
Jellyfin](#return-from-jellyfin)).

A portal session can expire while Jellyfin is on screen. The portal keeper
(`_portal_keeper_tick` in `app.py`) then sees the `portal` state with the kiosk
tab on a foreign page. It navigates the tab back to the PiellyBox UI at once,
and the UI shows the sign-in screen. Any other way out of `ready` brings the UI
back after `kiosk.auto_return` seconds.

## Return from Jellyfin

This is epic #2. It is navigation only. The control app sends the kiosk tab
between Jellyfin and its own UI with the same helper as the captive-portal code
(`CdpSink.navigate` and `current_url`, see [Kiosk
navigation](#kiosk-navigation)). Whether the menu is up is kiosk state in
`app.py`. It is not a machine state, so `state.py` does not know about it.

The control app asks Chrome where the kiosk is when it needs to know. It takes
the tab to be on Jellyfin (`_on_jellyfin`) when both of these are true:

- The tab is on an `http(s)` page whose host is not `127.0.0.1` or `localhost`.
- No sign-in page is open.

### The menu flag

The flag is `_menu_open`, and snapshots carry it as `menu_open`. `kiosk_menu`
sets it when someone asks for the PiellyBox screens in `ready`. Outside `ready`,
`kiosk_menu` only brings the kiosk home and leaves the flag off, so the hand-off
still happens when the box is back.

With the flag set in `ready`, the SPA shows the status screen as a menu and does
not hand off. *Back to Jellyfin* comes first and is selected. *Re-pick network*,
*Edit server*, *Diagnostics* and the pairing buttons follow.

*Back to Jellyfin* clears the flag. So does a network change (*Re-pick network*,
or a connect), and the box then goes on to Jellyfin by itself. The flag is in
memory only, so the SPA hands off again after a restart of the control app or a
reboot.

### The return key

The key is `kiosk.return_key`. The default is `home`, which is CEC Root Menu
(`0x09`). `_key_sink` intercepts it before `xdotool`. The pure function
`return_action()` makes the decision:

| Kiosk shows | State | Return key does |
|---|---|---|
| a sign-in page we opened | any | closes it (Home does too, whatever the return key) |
| Jellyfin | any | menu: flag set, tab sent to `http://127.0.0.1:8080/` |
| the PiellyBox UI | `ready`, menu up | back to Jellyfin: flag cleared, the SPA hands off |
| the PiellyBox UI | `ready`, "Launching Jellyfin…" | stays: flag set |
| the PiellyBox UI | anything else | nothing: the key goes to the page |
| unknown (Chrome not answering) | any | nothing: the key goes to the page |

Back (`0x0D` Exit, `0x91` Samsung Return) is never intercepted, because Jellyfin
needs it. On the PiellyBox menu, Back (Escape) is *Back to Jellyfin*.

The other values are:

- The colour keys `red`, `green`, `yellow` and `blue` (`0x72`, `0x73`, `0x74`,
  `0x71`). They are never typed into the page.
- `back_long`. `InputBridge` then puts a `LongPress` filter between the CEC
  backend and the sink. The filter holds each Back press until its *User Control
  Released* frame (`0x45`). It passes the press on as `back` if the release came
  within 1 s, and as `back_long` if the key was held longer.
  - A TV that repeats the pressed frame while the key is down gets the long
    press as soon as a repeat passes 1 s.
  - A lost release turns into a short Back before the next key.
  - A `back_long` with nothing to switch is a Back.

### From the phone

`/ws-remote` takes `{type:"kiosk", action:"menu"|"jellyfin"}`. The `/remote`
page shows one button for it under its header. The label comes from the polled
state: *⌂ PiellyBox menu on the TV* or *▶ Back to Jellyfin on the TV*.

The D-pad's Home sends the `home` key. It always acts as the return key,
whatever `kiosk.return_key` says, because that setting is about which keys the
TV passes on.

### Auto-return

The keeper task that watches the portal state also notes when the state leaves
`ready`. When the box has been out of `ready` for `kiosk.auto_return` seconds
with Jellyfin on screen, the task sends the tab to the PiellyBox UI. The UI
shows the status or error screen. The default is 15 s, and `0` means never.
`portal` does not wait for this, because it returns at once.

The menu flag stays off. When the box is `ready` again, the SPA hands off to
Jellyfin by itself. The count starts again at each return to `ready`, so a
single failed 3 s poll (`ready` → `ts_connecting` → `ready`) does not reach the
threshold.

### Routes and limits

| Where | What |
|---|---|
| `POST /api/kiosk/menu` | the menu on the TV; `502` if Chrome's DevTools endpoint does not answer or the kiosk could not be navigated |
| `POST /api/kiosk/jellyfin` | leave the menu for Jellyfin; `409` outside `ready` |
| `/ws` actions `{type:"menu"}`, `{type:"jellyfin"}` | the same from the TV page (*Back to Jellyfin* failing outside `ready` answers `{notice: …}`) |
| `/ws-remote` `{type:"kiosk", action:"menu"\|"jellyfin"}` | the same from the phone |
| state snapshots | carry `menu_open` and `return_key` (the SPA names the key in its hints) |

Both routes follow the normal access rule (kiosk or paired phone). They navigate
the kiosk no further than `/api/portal/*` does.

- There is no `xdotool` fallback, the same as for sign-in pages. Without the
  DevTools connection, the menu cannot be brought over Jellyfin.
- When Chrome does not answer at all, the flag is still set. A PiellyBox page
  that is on screen then shows the menu.
- Playback is not paused before the kiosk leaves Jellyfin. Navigating away stops
  it, and where it resumes depends on what Jellyfin had saved.

On a real Pi, the switch has worked both ways with `red` on a Panasonic TV and
with the phone's Home. Auto-return has worked too. That TV keeps Root Menu for
its own home screen, so the default return key does nothing there. It also
breaks a held Back in two (see [`hw/cec.md`](../hw/cec.md)).

## Captive portals

### Detection

The control app detects a portal with its own probe. It does not use
NetworkManager's connectivity check. `connectivity.py` requests
`portal_probe_url` over plain HTTP, with a 3 s timeout, and does not follow
redirects. The default URL is
`http://connectivitycheck.gstatic.com/generate_204`. The answer is classified
like this:

| Answer | `connectivity` |
|---|---|
| `204`, or `200` with an empty body | `full` |
| a `3xx` redirect, `200` with content, or `511` | `portal` |
| any other HTTP status | `limited` |
| no answer (no route, DNS failure, timeout) | `none` |

NetworkManager can report `portal` itself, but only when a connectivity-check
URI is configured for it. `install.sh` would then have to write one more thing
and keep it in step with the base OS. The probe in the app has these advantages:

- It needs no system configuration.
- It behaves the same on any base OS and in the dev environment.
- Its URL is in `config.yaml` with everything else.
- The app decides when to probe.

Whether Raspberry Pi OS enables NetworkManager's check by default has not been
checked on hardware. The app does not depend on it either way.

The probe (`_connectivity` in `app.py`) runs only when all of these are true:

- WiFi is up.
- The home link is not fully up.
- `portal_probe_url` is not empty. Empty turns detection off, and the answer is
  then always `full`.

A `full` answer is reused for 10 s. Any other answer is checked again on every 3
s poll, so the box reacts quickly after the sign-in. A connect or retry by the
user discards the cached answer.

Only `portal` changes the state machine. `limited` and `none` take the normal
`ts_connecting` → `error` path. While the probe says `portal`, the box does not
try the one-time Tailscale auth key. The key is then not spent on a network that
cannot reach Tailscale yet.

### Kiosk navigation

The control app can send the kiosk tab to a URL and bring it back. It uses two
operations in `pointer.py`: `CdpSink.navigate(url)` and `CdpSink.current_url()`.
The first is CDP `Page.navigate` on the kiosk's DevTools connection, port 9222.
Both are generic on purpose, and the [return from
Jellyfin](#return-from-jellyfin) (#2) uses them too.

There is no `xdotool` fallback. Without a working DevTools connection, the
sign-in page cannot be shown. The TV then gets a notice and the API answers 502.

`app.py` builds on these operations:

- `portal_open()` works only in the `portal` state. It navigates the kiosk to
  `WifiManager.portal_url()` and sets `portal_open`. The URL is the probe URL
  itself, because the portal intercepts that request and answers with its own
  page.
- `portal_close()` navigates back to `http://127.0.0.1:8080/`.
- A keeper task checks once a second. It calls `portal_close()` as soon as the
  state is no longer `portal`: signed in, WiFi dropped, or another network
  picked.
- While `portal_open` is set, the control app consumes the Home key (CEC or
  phone) and closes the page. Every other key goes to the page. "Back to
  PiellyBox" on the phone remote sends `{type:"portal", action:"close"}`.
- After a restart of the control app, the kiosk may still be on a sign-in page.
  The app assumes so when the tab is on Chromium's error page, or on an
  `http(s)` page whose host is neither `127.0.0.1` or `localhost` nor the
  `jellyfin_url` host. The keeper or the user can then bring the UI back.

The sign-in page opens in the kiosk's normal persistent profile, so its cookies
are kept.

### Portal API

| Where | What |
|---|---|
| `POST /api/portal/open` | show the sign-in page; `409` outside the `portal` state, `502` if the kiosk could not be navigated |
| `POST /api/portal/close` | back to the PiellyBox UI; `502` if the kiosk could not be navigated |
| `/ws` action `{type:"portal_open"}` | same as open, from the TV screen; on failure the socket gets `{notice: …}` |
| `/ws-remote` message `{type:"portal", action:"open"}` / `action:"close"` | same, from the phone remote |
| state snapshots (`/ws`, `/api/state`) | carry `connectivity` and `portal_open` |
| `GET /api/config` | `remote_url`: the phone-remote address on the current network, shown on the portal screen; the QR there (`GET /api/qr/pair?for=remote`) adds the pairing code |

### Limits

These are not supported:

- WPA-Enterprise and 802.1X
- portals that need an app
- networks that block VPNs
- automatic acceptance of terms
- MAC cloning

None of this has been verified on a real captive-portal network or on Pi
hardware. The dev environment simulates a portal (see
[`development.md`](development.md#captive-portal-simulated)).

## Input backends

This is the seam where new kinds of input can grow. `InputBridge` is the single
funnel for all remote input:

```python
class InputBackend(Protocol):
    name: str
    def start(self, inject: Callable[[KeyEvent], None]) -> None: ...
    def stop(self) -> None: ...
```

### CECBackend

`CECBackend` runs `cec-client -t p -o PiellyBox -d 8` on a thread. That is a
playback device named PiellyBox that logs TRAFFIC frames. On every start, the
backend sends it `as` (Active Source), because TVs forward remote keys only to
the active source. As a result, the TV switches to the box's input.

The backend turns received *User Control Pressed* frames (`>> X4:44:CC`) into
`KeyEvent`s by the UI command code of the spec (`CEC_UI_COMMANDS`):

- select and the arrows
- root menu, as home
- exit and Samsung return, as back
- media keys, digits and colour keys

It also accepts libcec's DEBUG text (`key pressed: up (1)`).

The sink (`_key_sink` in `app.py`) first takes out the return key (see [Return
from Jellyfin](#return-from-jellyfin)). It then runs `xdotool key` (X11), so
Chromium receives the rest as normal keystrokes. The colour keys are never
typed. With `kiosk.return_key: back_long`, a `LongPress` filter between backend
and sink tells a held Back from a short one.

The Arrow and Select frames were captured from one real TV. Details and the
tested TVs are in [`hw/cec.md`](../hw/cec.md).

### Web remote (phone)

The `/remote` page talks to the `/ws-remote` WebSocket with
`{type:"move"|"click"|"wheel"|"key", ...}` messages. The socket needs a paired
phone (see [Authentication](#authentication-and-phone-pairing)).

Pointer events and typed text go through `PointerRouter` (`pointer.py`). It
tries Chromium CDP first (the kiosk runs with `--remote-debugging-port=9222`)
and falls back to `xdotool`. Named keys without text use the same `xdotool` sink
as CEC.

## Connectivity backends

### WifiManager: joining a network

To join a network, `WifiManager` does this:

1. It tries a saved NetworkManager profile for the SSID (`nmcli connection up id
   <name>`). It finds the profile by its SSID, so one made in Raspberry Pi
   Imager is used. Otherwise it uses the profile named after the SSID.
2. If that fails and there are credentials to replace the profile with (a
   password, or an open network), it deletes PiellyBox's own profile, which is
   named after the SSID. It creates the profile again with `nmcli device wifi
   connect`.
3. After that connect has succeeded, it deletes the other profiles for the SSID,
   such as Imager's `preconfigured` or `piellybox-preseed`. It never deletes the
   one that is up. If the connect fails, they stay, so the watchdog still has a
   profile to rejoin.

It never deletes a profile that PiellyBox has no password for. With *remember*
off, it keeps the other profiles too.

Paired networks are stored in the config as SSID and password, with a last-used
date. With *remember* off, nothing is stored:

- The password is used for that one connect.
- The profile is created in NetworkManager's memory only (`nmcli connection add
  save no type wifi con-name <ssid> ssid <ssid> wifi-sec.key-mgmt wpa-psk|sae
  wifi-sec.psk …`, with SAE for WPA3-only networks).
- No file is written, so nothing rejoins the network after a reboot. Until then,
  the watchdog can still rejoin it like any profile.
- If the connect fails, the in-memory profile is deleted too.

The TV picker joins a network directly when it is in `known_networks`, when it
has a saved profile, or when it is open. The picker and the pairing page mark
the first two *known*. Only secured unknown networks go through phone pairing. A
network that is known only from its profile goes to phone pairing the next time
it is picked, if that profile failed to connect.

`connectivity()` and `portal_url()` wrap the captive-portal probe (see [Captive
portals](#captive-portals)).

### WifiManager: the hotspot

For pairing, `WifiManager` starts the `piellybox-hostapd` and
`piellybox-dnsmasq` units.

- The hostapd unit's `ExecStartPre` runs `apconf.py up`. It renders
  `hostapd.conf` and `dnsmasq.conf` from `config.yaml` into `/run/piellybox`,
  takes the interface away from NetworkManager and assigns the hotspot address.
- `ExecStopPost` (`apconf.py down`) hands the interface back.

With the defaults, the hotspot is `PiellyBox-Setup` on `wlan0`, WPA2, with IP
192.168.4.1 and DHCP range .50 to .150. An empty passphrase gives an open
hotspot.

The phone opens `http://192.168.4.1:8080/pair`. The same FastAPI process serves
it, and that process always listens on all interfaces. The QR on the TV carries
the pairing code (see [Authentication](#authentication-and-phone-pairing)).

`is_ap_on()` reads from systemd whether the hotspot is up. It runs `systemctl
is-active piellybox-hostapd.service` without sudo, and `active` or `activating`
means up. The answer is cached for 2 s, so a 3 s poll asks once. This has two
effects:

- If hostapd exits on its own (`Restart=no`), the TV leaves the pairing screen
  at the next poll.
- A hotspot left running by an earlier control-app process is shown and can be
  cancelled. `stop_ap()` always asks systemd to stop both units.

On a dev box without systemctl, the result of the last `start_ap()` or
`stop_ap()` is used.

### TailscaleManager

The first run is `tailscale up --auth-key=… --hostname=piellybox
--accept-routes=false`. It starts by itself once WiFi is up, Tailscale is down
and `tailscale.auth_key` is set. It does not start while the probe reports a
captive portal. When the join has worked, the key is cleared from the file.

A key is tried once per attempt. A user *Retry*, or picking a network, allows
one more try with the same key. That helps, for example, when the first try came
before DHCP had finished.

The state persists in `/var/lib/tailscale`, so after a reboot the box just
reconnects. This works until the node key expires. That takes 180 days by
default, unless key expiry is turned off for the device in the admin console.
The TV then says that the key expired (see [Failures and
timeouts](#failures-and-timeouts)), and a new auth key is needed.

MagicDNS makes home reachable by name.

## Privileges and root-owned code

### What the control app may do as root

The control app runs as the unprivileged `piellybox` user. Commands that change
network state go through `sudo -n`. `install.sh` writes
`/etc/sudoers.d/piellybox`, which allows only these, with no wildcards:

- `systemctl start|stop` of the two hotspot units
- `nmcli radio wifi on`
- two small root-owned wrapper scripts, which `install.sh` installs in
  `/usr/local/lib/piellybox/`. That directory holds nothing else.

The kiosk runs as another user, `piellybox-kiosk`, which has no sudo rules at
all.

The wrapper `piellybox-nm` (`scripts/lib/piellybox-nm.sh`) changes WiFi profiles
only:

- `up NAME` and `delete NAME` run `nmcli connection up|delete id NAME`.
- `connect save|nosave open|wpa-psk|sae SSID` creates a WiFi profile named after
  the SSID (`nmcli connection add [save no] type wifi con-name SSID ssid SSID
  [wifi-sec.key-mgmt …]`). It brings the profile up (`nmcli -w 50 connection up
  uuid … [passwd-file F]`) and deletes it again if that fails.

The wrapper `piellybox-ts` (`scripts/lib/piellybox-ts.sh`) has two commands:

- `up HOSTNAME` runs exactly `tailscale up --auth-key=file:F --hostname=HOSTNAME
  --accept-routes=false`.
- `down` runs `tailscale down`.

The wrappers check every argument. Anything that does not pass exits 2 and runs
nothing:

- The argument count must be exact and the keywords are fixed.
- Names are data and never options. An SSID or profile name that starts with `-`
  is refused. So are control characters and SSIDs over 32 bytes.
- A host name has only letters, digits, `.`, `_` and `-`.

As root, the wrappers use a fixed `PATH`.

### Secrets never go on a command line

The app writes the WiFi password or the Tailscale auth key to the wrapper's
standard input. The wrapper puts it in a mode-600 file in
`/run/piellybox/secrets` (root only, mode 700) and removes the file when the
command returns. nmcli reads the file as `passwd-file` (one line,
`802-11-wireless-security.psk:<password>`), and tailscale reads it as
`--auth-key=file:`. So neither sudo's log nor a process list shows the secret.

As defence in depth, the sudoers file also has `Defaults:piellybox !log_allowed,
!log_input, !log_output`. Allowed commands of the `piellybox` user are then not
logged at all. This needs sudo 1.8.29 or newer, and bookworm and trixie ship
1.9.x.

Joining a network with a password typed on the phone has worked on a real Pi.
One thing is not yet checked there: that NetworkManager stores a password given
through `passwd-file` with the profile. It would be a system-owned secret, so
that a saved network still joins after a reboot.

### Root runs only root-owned code

Root runs this code from `/opt/piellybox`:

- the `ExecStartPre` and `ExecStopPost` of `piellybox-hostapd.service`:
  `scripts/lib/hotspot-config.sh`, then `apconf.py up|down` with the venv's
  Python. `piellybox` may `sudo -n systemctl start` that unit.
- `piellybox-watchdog.service` (`scripts/watchdog.sh`, `User=root`)
- the kiosk unit's `prepare` step (`scripts/kiosk-session.sh`)
- `piellybox-config`, which admins run with `sudo`.
  `/usr/local/bin/piellybox-config` links into `scripts/`.

So on every run, `install.sh` does this:

1. It copies `src/`, `scripts/` and `services/` afresh.
2. It builds the venv as root. It rebuilds a venv that is not wholly root's, as
   on boxes installed before this layout.
3. It precompiles the app's bytecode.
4. It makes the whole tree `root:root` with no group or other write bit (`chown
   -R root:root`, `chmod -R a+rX,go-w`).

The control unit sets `PYTHONDONTWRITEBYTECODE=1`. Every root step in the units
runs a program from a system directory, `/usr/local/lib/piellybox/` or
`/opt/piellybox`. `tests/test_install_layout.py` checks the units and the order
of `install.sh`'s steps.

The service users write only to their own places:

| User | Writes | Reads, not writes |
|---|---|---|
| `piellybox` (control app) | `/etc/piellybox` (mode 700: `config.yaml`, 600), home `/var/lib/piellybox` | `/opt/piellybox`; the kiosk's X display (`xhost` rule); Chromium through DevTools on `127.0.0.1:9222` |
| `piellybox-kiosk` (Xorg, Chromium, PipeWire) | home `/var/lib/piellybox-kiosk` (Chromium profile, WirePlumber state; mode 700), `/run/piellybox-kiosk` (X cookie), `/run/user/<uid>` | `/opt/piellybox`, `/run/piellybox/kiosk-host-rules`; **not** `/etc/piellybox`; no sudo rules |
| root | everything | — |

`/run/piellybox` is root's, and `/etc/tmpfiles.d/piellybox.conf` makes it at
boot. It holds the hotspot config, the wrappers' secret files and the kiosk's
Jellyfin pin.

### The hotspot unit never touches /etc/piellybox as root

`piellybox` owns `/etc/piellybox` and may start the hotspot unit. So the unit,
as root, touches nothing in that directory. Earlier versions did, and that was a
way to root without an admin:

- The config writer (`config.py`) saved `config.yaml` through `config.yaml.tmp`.
  It followed a symbolic link at that name and ran `chown` through it.
- The unit ran `apconf.py up` as root on `/etc/piellybox`. With no
  `setup_ap.passphrase` in the file, `up` saved one.
- `piellybox` could therefore point `config.yaml.tmp` at
  `/run/piellybox/dnsmasq.conf` and get that file. It could then add a
  `dhcp-script`, which dnsmasq runs as root, and start the DHCP unit.

Now the unit works like this:

1. `scripts/lib/hotspot-config.sh` (root) runs `apconf.py ensure-passphrase` as
   `piellybox`, with `setpriv`. A passphrase that the app could not save is then
   saved by the file's own user. If this step fails (`unsaved`), the unit fails.
2. The script reads `config.yaml` as `piellybox`. It writes a copy into the
   unit's own directory, `/run/piellybox-hotspot` (`RuntimeDirectory=`). That
   directory is root's, mode 700, made on every start and removed on stop.
3. `apconf.py up|down` run as root with `PIELLYBOX_CONFIG_DIR` pointing at that
   copy. Whatever they save lands there, and `piellybox` can put nothing in that
   directory.

The unit is also sandboxed with `ProtectSystem=strict`, `ProtectHome=yes` and
`PrivateTmp=yes`. It can write only to `/etc/piellybox` (for the step run as
`piellybox`), `/run/piellybox` and its own directory.

`install.sh` takes similar care. It stops the kiosk and control units, and
`piellybox`'s user manager, before it touches the users' files. Before root
writes the config, it refuses a `config.yaml` that is a symbolic link and
removes a stale `config.yaml.tmp`.

### How config files are written

Three writers share one method:

- `_write` in `config.py`
- the same code in `piellybox-config`, which an admin runs with `sudo`. It also
  writes `paired-phones.json` for `forget-phones` and `forget-phone`.
- the control app's writer of `paired-phones.json` (`auth.TokenStore._write`)

The method never writes through a fixed temporary name:

1. It creates a new file with a random name in the directory (`mkstemp`, with
   `O_CREAT|O_EXCL`). It is never an existing name or a symbolic link that
   `piellybox` put there.
2. It sets the owner and mode 600 on the open descriptor (`fchown` and `fchmod`,
   never by name).
3. It renames the file over the target. A link at `config.yaml` itself is
   replaced and not followed.

So nobody can turn an admin's `sudo piellybox-config set …` into a root write of
`piellybox`'s choosing (`tests/test_install_layout.py`). A power cut between
steps 1 and 3 leaves a stray `config.yaml.<random>.tmp` (mode 600) behind, and
nothing removes it.

A fresh install and an upgrade with this layout have run on a real Pi, and so
has the hotspot started from it. The ownership and modes themselves were not
inspected there. [`hw/check.sh`](../hw/check.sh) does that.

## Pairing connect and the setup hotspot

### Pairing connect

`POST /api/pair` does this:

1. It stores the credentials: in `known_networks` with *remember* on, in memory
   with it off.
2. It stops the hotspot and lets NetworkManager scan once (`wifi.scan()`).
3. It asks the state machine for `wifi_connecting`.

The poller makes the first try. While the 60 s window lasts, it retries a
`not_found` or `failed` connect. It retries 3 s after the last try once the
network is in the scan list, and every 10 s otherwise. While offline, the poller
scans on every tick.

A `wrong_password` ends the attempt at once:

- The TV shows *wrong password*.
- A password just typed on the pairing page with *remember* on is removed from
  `known_networks` again.
- The network counts as not known for the rest of the session, so picking it on
  the TV goes to phone pairing.

A password sent with *remember* off stays in memory for the retries of its
attempt. It is dropped once it worked or was turned down.

### Hotspot keeper

`_hotspot_keeper_tick` in `app.py` runs every second. It works from the last
poll's state and runs no external command unless it acts.

#### Auto start

The keeper starts the hotspot, and the TV shows the pairing screen (`ap_on`),
when all of these are true:

- The box is offline: the last observation has no WiFi.
- The state is `error` or `wifi_needed`. The re-pick picker does not count,
  because it is held open while online.
- No connect is running.
- Both the time in that state and the time since the last input are at least
  `setup_ap.auto_start` seconds.

Input is any of these:

- a TV-remote key. CEC keys come through `_key_sink`. The TV page also sends
  `{"type":"activity"}` on every key press, which covers USB keyboards.
- an action from the TV page
- a phone-remote event
- an HTTP request from a non-loopback address, which is a phone on the hotspot
  or the LAN

Input restarts the countdown and never cancels it, so a box that nobody can
drive always offers the hotspot. A failed start is retried after another
`auto_start` seconds. Snapshots carry `ap_auto_start` for the picker's hint. It
is the number of seconds, or 0 when auto start would not apply.

#### Idle stop

The keeper stops a hotspot that has had no input for `setup_ap.idle_stop`
seconds, counted from when it was first seen up. It does not matter who started
the hotspot, and an earlier process counts too. The state machine then goes back
to `wifi_scan`, so the box joins a known network that is back in range.

Without the idle stop, an automatic hotspot would hold the single radio for
good, because the watchdog leaves the radio alone while the hotspot is up. An
open pairing page requests `/api/state` every 30 s, and that counts as input.

#### Quick stop

The keeper stops a hotspot sooner when all of these are true:

- The keeper started it itself (`_start_ap_now(auto=True)`). A hotspot picked on
  the TV or left by an earlier process does not count.
- The box could join a network by itself at that time, from `known_networks` in
  `config.yaml` or from a saved NetworkManager WiFi profile.
- The hotspot was never used. There was no input since it came up, and no new or
  changed line in dnsmasq's lease file, which would be a phone that joined.
  `WifiManager.ap_leases()` is a plain read of that file.

The limit is `AUTO_AP_UNUSED_S` (120 s), or `idle_stop` if that is shorter. With
`idle_stop: 0` there is no quick stop. Once the hotspot is used, the normal idle
stop applies for that run. After a quick stop, the next automatic start waits
another `auto_start`.

The quick stop is for a router that is rebooting, or that is slower than the Pi
after a power cut. Otherwise the hotspot would hold the radio for `idle_stop`,
and the watchdog would skip its "saved network in range" branch.

It is not verified that the `piellybox` user can read the lease file on the Pi.
An unreadable file counts as no leases, and then only input counts.

`state.transition` stays pure. The keeper and the retries are side effects in
`app.py`. They reach the state machine only through observations
(`connect_error`, `ap_on`) and the existing actions.

### Hotspot passphrase

There is no shared default (#4). The generator (`config.generate_passphrase`)
takes 12 characters from `abcdefghjkmnpqrstuvwxyz23456789` with Python's
`secrets`, which is the OS's cryptographic source. It writes them in groups of
four, such as `k7wq-3hzp-c9ma`. That is about 59 bits.

`install.sh` runs `apconf.py ensure-passphrase` once the venv exists:

- When `config.yaml` has no `setup_ap.passphrase`, or an unusable one, it writes
  a new random one.
- When the file still holds the old shared default of earlier versions, it
  replaces it and says so.
- It leaves alone a passphrase that the user set, and `passphrase: ""` (open
  hotspot).

The installer never prints the passphrase. The flashable image's
`piellybox.yaml` (`scripts/lib/preseed.py`) carries none, so every card makes
its own on first boot.

If the file still has none when the control app starts, the app generates and
saves one. If the app did not manage to, `apconf.py up` does the same before it
renders the files. The TV and hostapd therefore always use the same value.

Sometimes `config.yaml` cannot be used at all (`Config.load_failed`), because it
is not YAML or because building the settings failed. The box then runs on
defaults, and this step never saves those over the file:

- A usable `setup_ap.passphrase` in the file as read is still used.
- Otherwise only `setup_ap.passphrase` is written. It goes into the file as
  read, with every other key unchanged, or into a new file when the unreadable
  one was moved to `config.yaml.corrupt`.
- Nothing is written where even that is not safe: the unreadable file is still
  in place, or `setup_ap` is not a section. `ensure_ap_passphrase` then answers
  `unsaved` and the app logs it. `apconf.py up` refuses to start the hotspot,
  because no phone could join with a passphrase that only one process knows.
  `install.sh` stops with the message.

`piellybox-config new-ap-passphrase` writes a new one from the same alphabet. It
restarts the control app. When the hotspot is up, it restarts the hotspot too,
and its dnsmasq follows. The new value is then in effect at once.

### Pairing screen

The TV's pairing screen has two steps:

1. A WiFi-join QR, with the SSID and the passphrase in large monospace under it.
   The QR holds `WIFI:T:WPA;S:<ssid>;P:<passphrase>;;`, or `T:nopass` for an
   open hotspot. The characters `\`, `;`, `,`, `:` and `"` are escaped with a
   backslash (`wifi.wifi_join_payload`).
2. The QR of the pairing page, with its address and the pairing code.

`GET /api/qr/hotspot` renders the join QR. It is not passed through
`/api/qr?text=`, so the passphrase never appears in a URL or the access log. The
QR of the pairing page (`GET /api/qr/pair?for=setup`) holds
`http://192.168.4.1:8080/pair#code=…`. A never-paired phone that scans it is
paired by that scan.

Only the local kiosk gets the passphrase. `GET /api/config` includes
`ap_passphrase`, and `/api/qr/hotspot` answers, only for the TV's own page
(`_from_kiosk`, see [Authentication](#authentication-and-phone-pairing)).
Everyone else gets `ap_open`, which says whether the hotspot is open. Anyone in
range can see that anyway. "Everyone else" includes paired phones on the
hotspot, the LAN or the tailnet, and a captive-portal page or Jellyfin in the
kiosk.

### State snapshots

Snapshots (`/ws`, `/api/state`) carry the machine state and these:

- `portal_open`
- `home_node`: the name that the box looks for, for the home-node row of the
  status screen
- `config_errors` (see [How the file is read](#how-the-file-is-read))
- `wifi_busy`: true while the app is changing networks. That means a connect is
  running, the TV is in `wifi_connecting`, or the setup hotspot is up. The
  watchdog reads it.

## Authentication and phone pairing

This is epic #1. Only someone who can see the TV can control the box. The TV's
own page needs no token.

Pairing is on by default (`require_pairing: true`). The owner made two
decisions: pairing can be switched off in `config.yaml`, and the tailnet gets no
special trust. A tailnet address is treated like a LAN one.

The code is in two places. `src/control_app/auth.py` has the pairing code and
the token file, without FastAPI. `app.py` has the `_deny` and `_ws_admit` rules.

On a real Pi, pairing one phone with the code has worked, and the phone stayed
paired after a reboot. The rest has run only in tests and in desktop and
headless Chrome.

### Who is calling

The app tells four kinds of caller apart.

The kiosk (`_from_kiosk`) is a request for which all of these are true:

- Its peer is loopback.
- Its `Host` header is `127.0.0.1`, `localhost` or `[::1]`, with the app's port.
- It comes from the PiellyBox UI's own origin. When the browser sends an
  `Origin` (every POST, PUT and WebSocket), it is `http://127.0.0.1:8080`,
  `http://localhost:8080` or `http://[::1]:8080`. Otherwise the request has
  `Sec-Fetch-Site: same-origin`, because Chromium sends no `Origin` on a
  same-origin GET.

Loopback alone is not enough. A captive-portal sign-in page or Jellyfin in the
kiosk also connects from loopback, but with its own `Origin` or with
`Sec-Fetch-Site: cross-site`.

The `Host` check guards against DNS rebinding. A page whose own name was
re-pointed at `127.0.0.1:8080` is same-origin with itself, but its `Host` is its
own name. A request that is tunnelled or proxied in (an SSH tunnel to another
port, `tailscale serve`) carries another `Host` too, and is not the kiosk. The
exception is an SSH tunnel to the very same port with the same address. Only
someone who can log in to the box can make one.

A paired device presents a device token. Browsers send it as the
`piellybox_token` cookie, and programs as `Authorization: Bearer <token>`.

A local program (`_local_program`) is on loopback with a local `Host`, and sends
none of the headers that browsers add (`Origin`, `Sec-Fetch-*`). It may read
`GET /api/state` and nothing else. `watchdog.sh` polls that route with `curl`
for `wifi_busy`. `kiosk-session.sh` waits for the app on the open `/health`.

Anybody else gets the pages, `/health` and the pairing endpoints.

### Framing

Every HTML page is sent with `X-Frame-Options: DENY` and
`Content-Security-Policy: frame-ancestors 'none'`. Another site therefore cannot
show a PiellyBox page in a frame and trick a paired phone, or the TV, into
pressing its buttons (clickjacking).

### Requests from another site

Every API route and both WebSockets refuse requests from another site
(`_same_origin`). This holds with or without a token, and also with
`require_pairing: false`. An `Origin` header must equal the address that the
request was sent to (`Host`). Without an `Origin`, `Sec-Fetch-Site` must be
absent, `same-origin` or `none`. A refused WebSocket is turned down before the
upgrade (HTTP 403).

### Host names

This check (`_box_host`) guards against DNS rebinding too. A page on another
site that re-points its own name at the box's address is same-origin with
itself, so the same-site rule lets it through. These requests therefore also
need a `Host` header that names the box:

- The pairing routes, always: `GET /api/auth/status`, `POST /api/auth/pair` and
  `POST /api/auth/show-code`.
- Every API route and both WebSockets with `require_pairing: false`, because
  there is no token to stop a rebinding page.

Without such a header, the answer is HTTP 403, "unknown host name". A WebSocket
is refused before the upgrade.

Without the check on the pairing routes, a rebinding page open in a phone's
browser on the LAN could do this:

- pop the code up on the TV
- spend wrong codes from that phone's address. The phone would then have to
  wait, and the codes would count towards the lockout for everyone.
- with a lucky guess, get a token cookie for its own name

These names count as the box:

- Any IP address, with or without the port: the LAN address, the tailnet
  address, the hotspot's `192.168.4.1` and `127.0.0.1`. IPv6 literals count too,
  although the app listens on IPv4 only today (uvicorn `--host 0.0.0.0`). A
  rebinding page always has a name. A page whose origin is an address is a page
  of whatever answers at that address.
- The box's whole MagicDNS name, such as `piellybox.tail1234.ts.net`. The 3 s
  poller reads it from `tailscale status --json` (`Self.DNSName`). Only that one
  counts, because another tailnet's `piellybox.<other>.ts.net` is public DNS
  that the owner of that tailnet controls.
- Each of these short names, alone or followed by exactly one of `.local`
  (mDNS), `.lan`, `.home.arpa` or `.internal`:
  - `localhost`
  - the system host name (first label of `gethostname()`)
  - `device_name`
  - `tailscale.hostname`
  - the first label of the MagicDNS name. It differs from `tailscale.hostname`
    when Tailscale de-duplicated the name (`piellybox-1`) or when it was renamed
    in the admin console.

So `piellybox.local` counts, but `piellybox.evil.local` does not. Nobody can
register such a name in public DNS, so a rebinding page cannot use one. A
trailing dot is ignored.

Any other name is refused. That includes `<box name>.<a public domain>`, and
names that a home router hands out under another suffix, such as
`piellybox.fritz.box`. Pair a phone by the box's address or by one of the names
above. With pairing off, open the box that way too. The QR codes and the remote
URL on the TV use the IP address, so the usual way in is not affected. There is
no config key to add names.

The check does not affect the pages, `/health` and the kiosk. With pairing on,
the other API routes do not check the `Host`. They need a token, and a rebinding
page cannot get one because the pairing routes refuse its name.

### Routes

| Route | Who |
|---|---|
| `GET /`, `/pair`, `/remote` (pages), `GET /health`, `/dev/*` (dev app only) | anyone |
| `GET /api/auth/status`, `POST /api/auth/pair`, `POST /api/auth/show-code` | anyone, same-site only |
| `GET /api/auth/code`, `POST /api/auth/code` (fresh code, ends a lockout), `GET /api/qr/pair`, `GET /api/qr/hotspot` | the kiosk only (403 otherwise) |
| `GET /api/state` | kiosk, paired device, or a local program |
| everything else: `POST /api/auth/forget`, `GET /api/auth/devices`, `POST /api/auth/devices/forget`, `GET/PUT /api/config`, `POST /api/pair`, `POST /api/ap`, `GET /api/scan`, `GET /api/qr`, `POST /api/portal/*`, `POST /api/kiosk/*`, unknown paths (`/docs`, `/openapi.json`) | kiosk or paired device (401 otherwise; 403 from another site) |
| `WS /ws`, `WS /ws-remote` | kiosk or paired device; otherwise accepted and closed at once with code **4401** (from another site: refused, HTTP 403) |

`GET /api/config` gives `ap_passphrase` only to the kiosk. It never returns the
Tailscale auth key or WiFi passwords, only the network names.

With `require_pairing: false`, every route that needs a token is open to
requests whose `Host` names the box. This was the behaviour of earlier versions.
The same-site rule and the kiosk-only routes stay.

### The code on the TV

The code (`auth.Pairing`) is 6 decimal digits from Python's `secrets`, shown as
`123 456`. It is valid for 5 minutes (`CODE_TTL`) and for one pairing. A right
code is used up at once, and the TV fetches the next one. A new code is made
when the TV asks for one and the last one was used or ran out. The comparison
takes constant time.

The TV shows the code in three places:

- the hotspot screen, and inside its pairing-page QR as `#code=…`
- the captive-portal screen, and inside its phone-remote QR
- the *Pair a phone* panel, which opens from a button on the status screen or
  when [a phone asks](#asking-for-the-code-from-a-phone)

The code travels in the URL's `#fragment`. Browsers never send that to the
server, so the code is not in any access log. The pages remove it from the
address bar.

### Wrong codes

`auth.Pairing` limits wrong codes per client address and for everyone together.
An answer refused by either limit is not checked and not counted. It gets HTTP
429 with `Retry-After`, and `retry_after` in the body.

The limit per client address works like this:

- Each address may send 3 wrong codes (`ADDR_FREE`) without waiting. From the
  3rd on, each wrong code makes that address wait: 10 s (`ADDR_WAIT_FIRST`),
  then 20 s, 40 s and so on, up to an hour (`ADDR_WAIT_MAX`). Other addresses
  are not held up.
- A right code clears that address's count.
- `GET /api/auth/status` reports the caller's own wait.
- At most 256 addresses are kept (`MAX_ADDRS`), each for a day after its last
  wrong code (`ADDR_FORGET`). The one with the oldest wrong code goes first.
- An IPv6 address counts as itself, and not by its /64. A guest network or the
  tailnet puts every client in one /64, so one guesser would hold up every other
  phone. Someone who rotates addresses still meets the lockout for everyone.
- An IPv4-mapped address counts as the IPv4 one. The app listens on IPv4 only
  today, so this matters only if it is ever bound to `::`.
- The address is the connection's own. uvicorn would otherwise believe an
  `X-Forwarded-For` header from loopback, so the app runs with
  `--no-proxy-headers` (`piellybox-control.service`, `dev/run_dev.py`).

An attacker can use many addresses, so there is also a limit for everyone
together:

- After 10 wrong codes in a row from any addresses (`MAX_FAILS`), the code on
  the TV is void and every code is refused for 60 s. The time doubles with each
  further lockout, up to an hour, until a phone pairs successfully.
- That bounds guessing to about 10 tries an hour, each against a fresh
  1-in-a-million code.
- One address alone reaches the 10 only after about 20 minutes of waits (10 + 20
  + … + 640 s). It then locks the others out for 60 s, and its next 10 take
  hours.

Someone at the TV clears both limits. The TV page sends `POST /api/auth/code`
(kiosk only, `Pairing.reset`) when someone presses *Pair a phone* with the TV
remote, and when the hotspot or captive-portal screen comes up. This ends the
lockout, forgets every address's wrong codes and makes a new code. A restart of
the control app also clears both. A phone's *Show it* request only opens the
panel and never resets anything.

The box sees each phone's own address on the LAN and the tailnet. On the
hotspot, every phone has its own DHCP address too. Behind NAT or a proxy, all
clients would share one address and one count, but the box has no such set-up.

### Asking for the code from a phone

A phone that is not paired can press *No code on the TV? Show it* (`POST
/api/auth/show-code`, once per 10 s for everyone). The TV page opens the *Pair a
phone* panel for 2 minutes.

If the kiosk shows Jellyfin, the code is drawn over the Jellyfin page through
CDP (`Runtime.evaluate`) and removed once used. Jellyfin here means the
`jellyfin_url` host, a server that the owner trusts. Over any other site's page,
such as a captive-portal sign-in page, the code is not drawn, because that page
could read it. The phone is told to press Home on the TV remote first.

### Device tokens

A token (`auth.TokenStore`) is 32 random bytes (`secrets.token_urlsafe`). The
phone gets it once, as an `HttpOnly`, `SameSite=Strict` cookie that page scripts
never see. The cookie lasts 400 days and is refreshed whenever the phone checks
`/api/auth/status`. Tokens do not expire on the box, and they survive reboots.

The box keeps only the SHA-256 of each token, with a device record, in
`/etc/piellybox/paired-phones.json`. It keeps at most 50 and drops the oldest.
The file has mode 600. Its owner stays as it was, or else is the directory's
owner, which is the `piellybox` service user.

```json
{"version": 2, "devices": {"<sha256 of the token>": {
  "name": "Chrome on Pixel 8", "paired": "2026-12-23T10:00:00",
  "last_seen": "2026-12-23T18:30:00", "label": "<User-Agent at pairing>"}}}
```

- `name` is what was typed in *Name this phone* on the remote page's pairing
  form. Without that, it is made from the User-Agent ("Chrome on Pixel 8",
  "Safari on iPhone").
- `last_seen` is the last request with the token. It is kept in memory and
  written at most once an hour per phone (`SEEN_WRITE_EVERY`), so the SD card is
  not written on every request.
- Times are the box's local time.
- A phone's id in lists and revocation is the first 12 hex digits of the hash
  (`auth.device_id`). It is not the token, and not enough of the hash to stand
  for it.

The file is read again whenever it changes on disk, so a revocation from the
command line counts on the next request. A file that cannot be read pairs
nobody. It is written like `config.yaml` (see [How config files are
written](#how-config-files-are-written)).

An older file without device records (`{"devices": {hash: {"paired",
"label"}}}`, no `version`) is read as it is. Every phone in it stays paired, and
its name is made from the stored User-Agent. The next write adds the new fields.
That is the phone's next request, or any pairing.

### Listing and forgetting phones

`GET /api/auth/devices` (kiosk or paired device) lists the phones: `{"devices":
[{"id", "name", "paired", "last_seen"}], "this": <the caller's id, or null for
the TV>}`.

`POST /api/auth/devices/forget` with `{"id": …}` (kiosk or paired device)
revokes one. It closes the WebSockets that the phone's token opened (code 4401),
and answers 404 if there is no such phone.

`POST /api/auth/forget` (kiosk or paired device) empties the token file, and the
calling phone's token goes too. The app also closes every WebSocket that a token
opened (code 4401). `sudo piellybox-config forget-phones` empties the file as
well and restarts the control app, which drops the sockets too.

A socket's token is checked again on every message that it sends.

You can do this from three places:

- On the TV, *Paired phones* on the status screen opens a list with each phone's
  pairing date and last use. The up and down keys select a phone, and the list
  scrolls to keep it in view. OK forgets the selected phone after a
  confirmation. *Forget every phone* and *Close* are there too, and Back closes
  the list. The status screen is `ts_connecting`, or the menu reached from
  Jellyfin with the return key (see [Return from
  Jellyfin](#return-from-jellyfin)).
- On the remote page, *Phones* at the top lists them and marks *this phone*. It
  has *Forget* on each, and *Forget every phone*.
- Over SSH, `sudo piellybox-config phones` lists the id, name, paired and
  last-seen times. `sudo piellybox-config forget-phone <id>` revokes one and
  restarts the control app.

So a lost phone can also be revoked from another paired phone or over SSH.

A paired phone can see every paired phone's name and times, and can revoke any
of them or all at once. This grants nothing new, because a paired phone can
already do everything the TV can.

### Pages

`remote.html` and `pair.html` ask `GET /api/auth/status` first. If the phone is
not paired, they show a code field and a button that shows the code on the TV. A
QR's `#code=…` fills in the field and pairs without typing.

A `/ws-remote` closed with 4401, or a 401 from the API, brings that field back
with "the box does not know this phone (any more)". The page does not keep
reconnecting.

The cookie belongs to the address that the phone used. A phone paired on the
hotspot (`192.168.4.1`) pairs again at the box's LAN or tailnet address, and
again if the box gets another address from DHCP.

### Known limits

- There is no TLS. The code (when typed) and the token cross the network in
  clear. Anyone who can watch the WiFi traffic (an open hotel network, a shared
  WPA2 passphrase) can copy a token.
- Pairing is all-or-nothing. A paired phone can do everything the TV page can,
  except see the hotspot passphrase, show the code or clear a pairing lockout.
- With pairing off, the box has only the `Host` allowlist against DNS rebinding.
  Anyone who reaches it by address can use it.
- Someone with many addresses, or with one address for about 20 minutes, can
  still lock pairing for everyone. It lasts until someone at the TV presses
  *Pair a phone*.
- The token file is written under the store's lock, with an `fsync`, and
  `valid()` runs on the event loop for every request. While a pairing or a
  revoke is writing, other requests wait for that write. On an SD card, that is
  possibly tens to hundreds of milliseconds. `valid()` itself writes last-seen
  on the event loop at most once an hour per phone.
- A revoked phone could come back if `piellybox-config forget-phone` replaces
  the file between the app's re-read and such a last-seen write. In practice,
  the CLI's restart of the app closes that window.
- The limiter, the device list and the `Host` allowlist have not run on a real
  Pi or phone yet. They have run only in tests and headless Chrome.

### Chromium's DevTools port

The kiosk drives its page through CDP on port 9222
(`--remote-debugging-port=9222` in `scripts/kiosk-session.sh`). Chromium listens
on `127.0.0.1` only, so other hosts cannot reach the port. That is Chromium's
own default. The `--remote-debugging-address=127.0.0.1` in the script is
honoured only in headless mode.

This was checked with a desktop Chrome (`lsof` shows `127.0.0.1:9222 (LISTEN)`),
and not yet on the Pi. To check a box:

1. Run `sudo ss -ltnp | grep 9222`. It must show only `127.0.0.1:9222` (or
   `[::1]`). `sudo ./hw/check.sh` does this step.
2. From another machine, run `curl -m 3 http://<box>:9222/json/version`. It must
   fail.

Any local program can still use the port, and through it everything the kiosk
can do.

## Configuration: single source of truth

Everything configurable is in `/etc/piellybox/config.yaml` (owner `piellybox`,
mode 600). The template is
[`config/config.example.yaml`](../config/config.example.yaml).

There are no hand-edited hostapd or dnsmasq files. `src/control_app/apconf.py`
renders `/run/piellybox/hostapd.conf` and `/run/piellybox/dnsmasq.conf` from the
config every time the hotspot starts. What the TV shows and what the hotspot
uses therefore cannot drift apart.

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
| `wifi_country` | `apconf.py` (`country_code` in the generated hostapd config, none when empty); `install.sh` and `piellybox-config set wifi_country` (set the system WiFi regulatory domain, but only when the file names a country. When it is empty or absent, `install.sh` keeps the system's, e.g. from Raspberry Pi Imager, and writes it here) |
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
| `kiosk.return_key` | control app: the TV-remote key that brings up the PiellyBox menu over Jellyfin and goes back from it: `home` (Root Menu, default), `back_long` (Back held 1 s; a short Back still goes to the page), `red`, `green`, `yellow`, `blue`; read at start (`piellybox-config set return_key …` restarts the app). See [Return from Jellyfin](#return-from-jellyfin) |
| `kiosk.auto_return` | control app: seconds out of `ready` (other than `portal`, which returns at once) with Jellyfin on screen before the kiosk is sent to the PiellyBox screen; 0 = never (default 15) |
| `known_networks` | control app: auto-connect to known networks in range; written when a network is paired |

### Who writes the file

- `install.sh` creates it from the example, or from `PIELLYBOX_CONFIG`, only if
  it does not exist. It records the system's WiFi country when the file names
  none.
- `scripts/piellybox-config` changes it with an atomic write. It then restarts
  the control app, and the kiosk too when `jellyfin_address` changes. Its
  commands are:
  - `show`
  - `set`, for `jellyfin_url`, `jellyfin_address`, `home_node`, `ts_auth_key`,
    `wifi_country`, `ap_ssid`, `ap_passphrase`, `ap_auto_start`, `ap_idle_stop`
    and `portal_probe_url`
  - `new-ap-passphrase`
  - `pairing on|off`, for `require_pairing`
  - `phones`, which lists `paired-phones.json` next to the config file
  - `forget-phone <id>`, which removes one phone from that file, and
    `forget-phones`, which empties it
- The control app rewrites it atomically when a network is paired, when the auth
  key is used, or when the server is edited from the TV.
- For the flashable image, `scripts/lib/preseed.py` writes `piellybox.yaml` on
  the boot partition. The first boot passes that file to `install.sh`.

### How the file is read

The control app loads the file once, at start. `apconf.py` reads and validates
it each time the hotspot starts. `install.sh` runs the same validation and fails
on an unusable `setup_ap` or `wifi_country`. The setup hotspot passphrase is the
box's own (see [Hotspot passphrase](#hotspot-passphrase)).

`Config.load`, which `apconf.py` also uses, follows these rules:

- Only `true` and `false` are booleans, so `wifi_country: NO` (Norway) stays
  `"NO"`. Plain YAML 1.1 reads it as `false`. `piellybox-config` reads the file
  the same way, and writers quote such words.
- Each setting is checked on its own, for its type and with the same rules as
  `apconf.py` and `piellybox-config`. Examples are URL schemes, IP addresses,
  the 2-letter country, and the hotspot SSID, passphrase and channel (1 to 13).
- A missing setting takes its default silently. A setting that is present but
  unusable takes its default, is logged and is listed in `config_errors`.
- The hotspot passphrase has no default. A missing or unusable one is replaced
  by a newly generated one, and the next save writes it to the file.
- For the two secrets (`tailscale.auth_key`, `setup_ap.passphrase`), the message
  names only the setting. It never has the value or the fallback, because
  `/api/state` and `/api/config` serve `config_errors` to every paired phone.
  With `require_pairing: false`, they serve it to anyone on the network.
- A section that is not a mapping (`tailscale: x`) counts as unusable for all
  its settings.
- Under `known_networks`, a bare string (`Home: pw`) is used as the password and
  reported. Anything else unusable is skipped and reported.
- A file that is not YAML at all is moved to `config.yaml.corrupt`. The app then
  runs on defaults, and shows a notice for this too.

While `config_errors` is not empty, the TV shows a "Settings problem" bar with
the first problem at the bottom of every PiellyBox screen. *Diagnostics* lists
them all. The bar is not visible once Jellyfin is on screen.

`Config.save` writes the settings into the mapping that it read, so keys that
this version does not know survive. An unusable setting stays as the user wrote
it, unless the app itself changed it. The notice stays until the setting is
fixed. Comments are not kept.

## Failure handling and watchdog

`piellybox-watchdog.service` runs `scripts/watchdog.sh`, which checks two things
every 10 s:

- If `tailscaled` is not running, it restarts it.
- If WiFi is down, it brings up the saved NetworkManager WiFi profile of the
  strongest network in range. It matches profiles by their SSID and not by their
  name.

It leaves the radio alone while the setup hotspot is up, and while the control
app is changing networks. For the second case, it asks `GET /api/state` (3 s
timeout) and looks for `"wifi_busy":true`. Without that check, the watchdog
brought the *old* network back, because the radio is briefly down in the middle
of a switch (profile delete, then connect). If the app does not answer, the
watchdog reconnects anyway.

A small race remains. The app can start a connect in the moment after the
watchdog asked, and that connect can still meet a watchdog reconnect.

The watchdog reads "WiFi down" from NetworkManager's cached list (`device wifi
list --rescan no`), so the check itself never triggers a scan. Only when WiFi is
down does it list networks with a scan.

The watchdog does not show diagnostics. The error screen comes from the state
machine's 60 s stuck timeout.

The watchdog does not act on a captive portal. Behind a portal, the WiFi link is
active, so the watchdog does not reconnect. `tailscaled` is running and just
cannot reach its servers, so the watchdog does not restart it. Both checks ask
"is it running" or "is it associated", and never "is the internet reachable".
The control app does not reconnect WiFi or restart Tailscale on loss of internet
either, so a pending portal can wait indefinitely.

## Why not an emulated Pi in QEMU

QEMU's Raspberry Pi models do not emulate WiFi, HDMI-CEC or hardware video
decode. This device exists for those three things, so the project does not
emulate the Pi and flash the result.

The platform-agnostic code runs on any Linux box. Day to day, it runs in an
x86_64 Debian trixie QEMU guest, where `dev/run_dev.py` provides fake WiFi and
Tailscale (see [`development.md`](development.md)). That VM does not exercise
`install.sh` or the production units. The Pi-specific commands are thin
wrappers, unit-tested with mocks, and they still have to be verified on
hardware.

## Deployment

There is one install procedure, `scripts/install.sh`, for Raspberry Pi OS Lite
(64-bit). You can reach it in three ways:

- Run it from a checkout.
- Download it on its own. It then fetches the source tarball that
  `PIELLYBOX_REPO`, `PIELLYBOX_REF` or `PIELLYBOX_TARBALL` names. The default is
  `github.com/arcturus/piellybox`. `PIELLYBOX_REF` is a branch, a tag or a
  commit, and becomes `<repo>/archive/<ref>.tar.gz`. When a name is both a
  branch and a tag, use `refs/heads/…` or `refs/tags/…`.
- Boot a flashable image, which runs it on first boot.

Commands and variables are in [`usage.md`](usage.md). `install.sh` has run on a
real Pi only from a checkout. The download and the image have not been verified
on real hardware yet (see [`status.md`](status.md)).

The whole script is one function, `main`, called on its last line with stdin
from `/dev/null`. A piped download that is cut short defines no complete `main`
and runs nothing. No command that the script runs can read the rest of it from
bash's stdin.

### Running install.sh again

Running it again brings a box to the current layout: root-owned
`/opt/piellybox`, the kiosk as `piellybox-kiosk`, and the homes in `/var/lib`.
The script does this:

- It stops the kiosk and control units.
- It moves `piellybox`'s home from `/opt/piellybox` to `/var/lib/piellybox`.
- It takes the kiosk's groups off `piellybox`, which keeps `video` for
  `/dev/cec0`.
- It moves the old Chromium profile (with the Jellyfin login), `.pki` and the
  WirePlumber state from `/opt/piellybox` to `/var/lib/piellybox-kiosk`.
- It moves anything else left in `/opt/piellybox` to
  `/var/backups/piellybox-old-home` (root only). The exceptions are `src`,
  `scripts`, `services`, `venv` and `.installed`.

It does not touch the config, the saved networks (NetworkManager's) or
Tailscale's state (`/var/lib/tailscale`).

### The flashable image

`scripts/build_image.sh` builds the image on a Linux box from the official
Raspberry Pi OS Lite image:

1. It copies the source to `/opt/piellybox-src`.
2. It writes the config as `piellybox.yaml` on the boot partition. That is the
   example plus optional preseeded values.
3. It optionally preseeds a WiFi profile and a login user.
4. It enables `piellybox-firstboot.service`.

On the Pi, that unit runs `/opt/piellybox-src/firstboot.sh`:

1. It waits for a network. The first boot therefore needs internet, from
   Ethernet or the preseeded WiFi.
2. It runs `install.sh` with `PIELLYBOX_CONFIG` pointing at `piellybox.yaml`.
3. It removes the preseeded WiFi profile and `piellybox.yaml`.
4. It marks the install done (`/opt/piellybox/.installed`). Until then, it is
   retried on every boot.
