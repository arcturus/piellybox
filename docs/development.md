# Developing PiellyBox with the dev VM

The control app, SPA, state machine, phone remote and kiosk Chrome run **for
real** in an x86_64 QEMU guest; WiFi and Tailscale are faked by default
(`dev/run_dev.py` shims) and CEC is simulated. What you cannot test there: the
physical bits (HDMI-CEC hardware, video decode, the Pi WiFi chip's AP-mode
quirks — see `dev/README.md`) and the Pi install itself — the VM does not run
`scripts/install.sh` or the production `piellybox-*` units.

The VM is your integration target for control-app and UI changes. "It works in
the VM" covers that software; it does not prove the install on a Pi.

Installing on a Pi, with `install.sh` or as a flashable image, is covered in
[`usage.md`](usage.md#1-one-time-setup).

## Without the VM: run the app locally

For quick UI/state work you don't need the VM at all:

```bash
python3 -m venv .venv-dev && .venv-dev/bin/pip install -r src/control_app/requirements-dev.txt   # once
bash dev/dev.sh run         # = python dev/run_dev.py (uses .venv-dev when present)
# TV:    http://127.0.0.1:8080/
# phone: http://127.0.0.1:8080/remote
```

It runs the same control app on this machine with fake WiFi/Tailscale and a
simulated captive-portal network (see
[Captive portal (simulated)](#captive-portal-simulated)), listening on
`0.0.0.0:8080`, config in `~/.piellybox-dev`. It does not start
a kiosk Chrome — open the TV page in your own browser; the kiosk / CDP /
xdotool integration is what the VM is for.

Phone pairing ([`architecture.md`](architecture.md#authentication-and-phone-pairing))
is on, as on a box. A browser on this machine at `http://127.0.0.1:8080/…`
counts as the TV's own page (loopback, the app's own address), so `/remote`
there works without pairing. Anything else must pair first or gets
`401 "not paired"`: the remote page from another device or through the VM
tunnel (see [Phone pairing in the dev environment](#phone-pairing-in-the-dev-environment)),
and `curl` writes (`POST`/`PUT`) — add `-H "Origin: http://127.0.0.1:8080"`
to send them as the TV page (only `GET /api/state` is open to local programs).

## The loop (what you'll do 50×)

```
edit on host ──► bash dev/dev.sh deploy ──► verify (VNC / phone UI / CDP)
                     │
                     └── sync + restart guest service + wait for app state
```

One command does the whole "update the content of the VM" step:

```bash
cd ~/playground/piellybox
bash dev/dev.sh deploy      # push source to guest, restart app+Chrome, report state
```

For UI-only tweaks you can skip the restart — the SPA is served from disk on
every request; a browser refresh (`F5` in VNC, or CDP `Page.reload`) picks up
changes after a plain `bash dev/dev.sh sync`. Python changes need `deploy`.

## The VM: Debian trixie (why, and how it's built)

The guest runs **Debian 13 "trixie"**, not Ubuntu. Reason: Raspberry Pi OS 13
is a port of Debian trixie — same apt repos, same package versions, same Python
3.13. So `apt` behavior and package names in the guest are close to what the Pi
will run (tailscale comes from the same Tailscale trixie repo). What the VM
can't test: the ARM kernel/firmware layer (CEC hardware, video decode) and the
installer / production units. Note the guest has openbox and Chrome-for-testing
under a dev X session, whereas the Pi kiosk is a bare Xorg started by `xinit`
with Chromium as the only client (`scripts/kiosk-session.sh`) — that session is
not exercised here either.

Building a fresh guest is scripted — this is the first step of any new
environment:

```bash
bash dev/dev.sh image        # 1. fetch + SHA512-verify stock trixie, then BAKE the golden base
bash dev/dev.sh start        # 2. boot (cloud-init: user, SSH key, X11+openbox, NM) — QEMU stays in the foreground
bash dev/dev.sh provision    # 3. (other terminal) Chrome-for-testing, tailscale, venv (pinned deps), autostart svc, dev config
bash dev/dev.sh tunnel       # 4. phone UI on http://127.0.0.1:18080
bash dev/dev.sh status       # 5. everything green? done.
```

**The golden base (why `image` does more than fetch).** Debian's cloud images
ship **without cloud-init** — unlike Ubuntu's. Without it the `CIDATA` seed ISO
has nothing to consume it, and a fresh boot drops into the interactive
first-boot wizard (timezone → root password): hostname stays `localhost`, no
`ubuntu` user, no SSH. So `image` bakes a one-time **golden base**
(`dev/qemu/trixie-golden.qcow2`) from stock: install `cloud-init` +
`openssh-server`, mask the first-boot wizard, clean instance state → every
fresh overlay boot is then fully automatic (hostname, user, SSH key, packages,
X11+openbox — all driven by the seed). `start.sh` expects the golden base to
carry an 8 GB pre-grown root and creates the guest overlay on top of it without
resizing; note that `build-vm.sh` itself does not grow the stock image.

The stock image stays at `dev/qemu/debian-13-nocloud-amd64.qcow2`; re-running
`image` reuses the golden base if present. To rebuild from scratch: `stop`,
delete `dev/qemu/trixie-golden.qcow2`, re-run `image`. To reset a *guest* only:
`stop`, delete `dev/qemu/piellybox-dev.qcow2`, repeat steps 2–3. `image` and
`provision` are both idempotent.

> **Debugging a stuck boot:** the muxed serial console is the reliable text
> channel (VNC/vision are flaky). `socat -,raw,echo=0 dev/qemu/serial.sock` or
> `python3 dev/qemu/serial_exec.py "uptime"`. A screen frozen on kernel logs in
> VNC usually means the framebuffer console switched to a prompt you can't see —
> check serial before assuming the guest is hung.

## dev.sh — the toolbox

| Command | What it does |
|---|---|
| `bash dev/dev.sh run` | Run the app on **this machine** with fake WiFi/Tailscale — no VM involved |
| `bash dev/dev.sh image` | Fetch + verify stock trixie, bake golden base (cloud-init+ssh) — one-time |
| `bash dev/dev.sh provision` | Fresh-guest setup: Chrome, tailscale, venv, autostart, config |
| `bash dev/dev.sh status` | One screen: VM / app state / Chrome / tunnel / guest disk |
| `bash dev/dev.sh start` / `stop` | Boot (QEMU runs in the foreground) / stop QEMU (KVM handled via `sg kvm`) |
| `bash dev/dev.sh deploy` | **sync + restart service + wait until app answers** |
| `bash dev/dev.sh sync` | Push host source → guest `~/jellybox-deploy/piellybox` only |
| `bash dev/dev.sh test` | pytest on host (uses `.venv-dev` when present), then guest — guest run is skipped if the VM is down |
| `bash dev/dev.sh portal-shots` | recapture the captive-portal screenshots in `docs/screenshots/` from the simulated portal (`dev/portal_shots.py`; needs a Chromium headless shell, or a full Chrome via `CHROME=`; the phone shot is laid out at 390 px through DevTools, as in `return-shots`) |
| `bash dev/dev.sh return-shots` | recapture `menu.png`, `remote-menu.png` and `auto-return.png` in `docs/screenshots/` (`dev/return_shots.py`: Home through the fake cec-client opens the menu over a Jellyfin stand-in, then the stand-in stops answering `/health` and the box returns by itself; same Chromium needs, a full Chrome via `CHROME=` works too) |
| `bash dev/dev.sh screens-shots` | recapture `wifi.png`, `pairing.png`, `status.png`, `remote-dpad.png` and `error.png` in `docs/screenshots/` (`dev/screens_shots.py`; about a minute and a half, as it waits for the app's own 60 s timeout; same Chromium needs) |
| `bash dev/dev.sh phones-shots` | recapture `remote.png`, `phones-tv.png` and `phones-remote.png` in `docs/screenshots/` (`dev/phones_shots.py`: three phones pair with the TV's code, two over the API and one in a phone browser that types a name; then the phone's remote page, its *Phones* list and the TV's *Paired phones* list; same Chromium needs) |
| `bash dev/dev.sh pdf` | regenerate `docs/PiellyBox-README.pdf` from `README.md` (`dev/build_pdf.py`: python-markdown → headless Chromium). Needs `pip install markdown` in `.venv-dev` and a Chromium/Chrome binary (Playwright's headless shell is picked up automatically; override with `CHROME=`). Run it after editing the README — the PDF is never edited by hand |
| `bash dev/dev.sh tunnel [off]` | Manage host `:18080` → guest `:8080` (phone UI) |
| `bash dev/dev.sh logs [-n N]` | Tail the control-app log in the guest |
| `bash dev/dev.sh shot out.png` | Screenshot the TV screen (scrot in guest, pulled to host) |
| `bash dev/dev.sh clean` | Free guest disk (journal, apt/pip caches) — **the 8 GB guest disk fills up** |
| `bash dev/dev.sh shell` | SSH shell into the guest |

The TV screens show the phone-remote address, which the app takes from the
machine it runs on. Screenshots must not carry your real LAN address, so the
dev app (`dev/run_dev.py`, through `shim.install_app`) reports
`PIELLYBOX_FAKE_LAN_IP` instead when it is set; `portal-shots`,
`return-shots` and `screens-shots` set it to `192.0.2.10`. Set it yourself before any other
capture from `dev.sh run`, e.g.
`PIELLYBOX_FAKE_LAN_IP=192.0.2.10 bash dev/dev.sh run`. It has no effect in the
dev VM (`dev.sh shot`), which runs the installed app and shows the guest's QEMU
NAT address. It is an environment variable of the dev runner only: the
installed app never loads the shim and `config.yaml` has no such key.

## First boot of a fresh session

```bash
cd ~/playground/piellybox
bash dev/dev.sh start       # if VM is down (QEMU runs in the foreground — keep this terminal)
bash dev/dev.sh tunnel      # other terminal: phone UI on http://127.0.0.1:18080
bash dev/dev.sh status      # expect: app state ready, chrome up, tunnel up
```

The guest's systemd service `piellybox-dev-gui.service` (installed by
`provision`) starts the control app (`dev/run_dev.py`, fake WiFi/Tailscale)
**and** kiosk Chrome automatically at boot — you never launch them by hand.
The tunnel is a host-side process; it dies when your session ends, hence the
explicit `tunnel` step.

## What to look at, and where

- **TV screen (kiosk)**: VNC on `localhost:5900`, no password. Or
  `bash dev/dev.sh shot /tmp/now.png` for a file you can open.
- **Phone UI**: `http://127.0.0.1:18080/remote?base=http://127.0.0.1:18080`
  (touchpad + virtual keyboard), pairing at `/pair?base=...`. Through the
  tunnel the page is a phone, not the TV: it asks for a pairing code first
  (see [below](#phone-pairing-in-the-dev-environment)).
- **App state**: `bash dev/dev.sh status`, or in the guest
  `curl http://127.0.0.1:8080/api/state` —
  splash → wifi_* → (`portal` →) ts_connecting → `ready`. Through the tunnel
  (`:18080`) `/api/state` answers `401` unless you send a paired token or
  pairing is off; `/health` answers either way.
- **Logs**: `bash dev/dev.sh logs -n 100` (guest `/tmp/jb-app.log`).
- **Chrome/CDP**: guest port 9222, first page target from `/json/list`.

## Phone pairing in the dev environment

The app in the VM runs with pairing on (the default). Through the tunnel the
remote page is treated like any phone, so it opens on *Pair this phone*:

1. Tap *No code on the TV? Show it*: the TV shows a six-digit code.
2. Read it in VNC (`localhost:5900`) or from `bash dev/dev.sh shot /tmp/code.png`.
3. Type it on the remote page. The browser keeps the token as a cookie
   (`piellybox_token`); *Phones* → *Forget* (or *Forget every phone*), or
   restarting with a new config dir, drops it.

Scripts that use `/ws-remote` or the API through the tunnel need that token
too (`Cookie: piellybox_token=…` or `Authorization: Bearer …`; copy it from
the browser's cookies after pairing), or the WebSocket is closed with `4401`
and HTTP calls answer `401`.

For long sessions you can turn pairing off in the dev config instead (the VM
is on your machine only; don't do this on a box on a shared network):

```bash
# in the guest (config in ~/.piellybox-dev), then restart the app
ssh -i dev/qemu/id_ed25519 -p 2222 ubuntu@localhost \
  'cd ~/jellybox-deploy/piellybox && PATH=$PWD/.venv/bin:$PATH \
   PIELLYBOX_CONFIG_DIR=$HOME/.piellybox-dev PIELLYBOX_NO_APPLY=1 \
   bash scripts/piellybox-config pairing off'
bash dev/dev.sh deploy        # or: restart piellybox-dev-gui.service in the guest

# for `bash dev/dev.sh run` on this machine, the same against its config:
PATH=$PWD/.venv-dev/bin:$PATH PIELLYBOX_CONFIG_DIR=$HOME/.piellybox-dev \
  PIELLYBOX_NO_APPLY=1 bash scripts/piellybox-config pairing off
```

`pairing on` (or deleting the `require_pairing` line) turns it back on. The
same-site check stays on either way: requests from other websites are refused.

## Verifying things that "happen on the TV"

The app is headless to you — the proof is what renders. Three techniques:

1. **Screenshot + look**: `bash dev/dev.sh shot /tmp/x.png`, then open it
   (or have vision analyze it). Always do this after any UI/state change.
2. **CDP introspection** (guest): query the live DOM of the kiosk page, e.g.
   read an input's value to prove typing landed:
   ```bash
   ssh -i dev/qemu/id_ed25519 -p 2222 ubuntu@localhost \
     'cd ~/jellybox-deploy/piellybox && .venv/bin/python /tmp/<your-probe>.py'
   ```
   (probe scripts in guest `/tmp/` are throwaway; keep reusable ones on the host.)
3. **Drive it like a phone**: open the remote page in your browser and use it,
   or script the WS directly:
   ```python
   # move mouse / type through the real phone path (tunnel → /ws-remote)
   import json, asyncio, websockets
   async def main():
       async with websockets.connect("ws://127.0.0.1:18080/ws-remote") as ws:
           await ws.send(json.dumps({"type":"key","key":"a","text":"a"}))
   asyncio.run(main())
   ```

## Captive portal (simulated)

`dev/run_dev.py` — so `bash dev/dev.sh run` and the VM alike — simulates a
hotel-style network, so the whole captive-portal flow can be run without
travelling. What the simulation consists of:

| Piece | What it is |
|---|---|
| `PIELLYBOX_FAKE_PORTAL` | comma-separated SSIDs that sit behind a portal. Default `Hotel_Guest`; `""` = none. Each is added to the fake scan as an open network. Needs the fake WiFi (on by default) |
| `GET /dev/portal` | the simulated sign-in page ("Grand Hotel"): a text field, a terms checkbox, a *Connect* button |
| `POST /dev/portal/accept` | what the form posts to (fields `room`, `terms=yes`); the fake network opens up |
| `POST /dev/portal/expire` | the session runs out: the active network is behind the portal again |

While a portal is pending, the fake connectivity check reports `portal` and the
fake tailnet stays down. The real HTTP probe (`connectivity.py`) is not used
with the fake WiFi, and `portal_probe_url` is ignored: "Open sign-in page"
goes to `/dev/portal` on the app itself. Code: `src/control_app/shim.py`,
`dev/fake_portal.py`. Other knobs that matter here: `FAKE_WIFI_CONNECT_S`
(default 4), `FAKE_TS_UP_S` (4), `FAKE_HOME_ONLINE_S` (8), `PIELLYBOX_PORT`
(8080), `PIELLYBOX_CDP_PORT` (9222).

**You need a browser the app can steer.** "Open sign-in page" navigates the
kiosk tab over the Chrome DevTools Protocol, so the TV page must be open in a
Chromium started with `--remote-debugging-port=9222`:

- **Dev VM:** the kiosk Chrome already runs that way. Watch it over VNC
  (`localhost:5900`); the URLs below become `http://127.0.0.1:18080/…` through
  the tunnel.
- **Bare host:** start the app, then a Chromium of your own, e.g.

  ```bash
  bash dev/dev.sh run                    # terminal 1
  chromium --remote-debugging-port=9222 --user-data-dir=/tmp/piellybox-kiosk \
           --app=http://127.0.0.1:8080/  # terminal 2 — this window is "the TV"
  ```

  Without one, everything else still works, but "Open sign-in page" answers
  "Could not open the sign-in page on this screen" (`POST /api/portal/open` →
  502).

**The flow, step by step** (bare host; ports as above):

1. Get to the WiFi picker. A fresh `~/.piellybox-dev` config starts there; if
   the app auto-connected to a known network, choose *Re-pick network* on the
   status screen.
2. Pick **Hotel_Guest**. It is open, so it connects directly; about 4–6 s later
   the TV shows **"This WiFi needs sign-in"** and
   `curl -s http://127.0.0.1:8080/api/state` shows `"state":"portal"`,
   `"connectivity":"portal"`.
3. Open the phone remote in another browser window:
   `http://127.0.0.1:8080/remote` (it is also the QR on the portal screen). It
   shows a *Show sign-in page on TV* button.
4. Choose **Open sign-in page** on the TV (←/→, Enter), or tap the button on
   the remote. The TV window now shows the Grand Hotel page and `/api/state`
   has `"portal_open":true`.
5. Fill it in **from the remote only**: move the pointer onto the text field
   and tap, type a room number with *⌨ Keys*, tap the checkbox, tap *Connect*.
   (Submitting without the room or the checkbox shows the page's own error.)
6. Within a few seconds the TV is back on the PiellyBox status screen without
   any further action, the state is `ts_connecting`, and it reaches `ready`
   once the fake tailnet is up — if `jellyfin_url` in the dev config answers
   `GET /health`; otherwise it ends on the usual error screen after 60 s, as
   it always did in dev.

Variations:

- **Abandon the page:** at step 4, tap *Back to PiellyBox* on the remote, or
  press Home (`{"type":"key","key":"home"}` on `/ws-remote`). The TV returns to
  the "needs sign-in" screen; *Pick another network* leads to the picker.
- **Session expiry:**

  ```bash
  curl -X POST http://127.0.0.1:8080/dev/portal/expire
  ```

  From `ready` the state goes `ready → ts_connecting → portal` in two polls
  (about 5 s); from `ts_connecting` it can take up to ~13 s, because an
  "open" probe answer is reused for 10 s. If the TV window had already been
  handed off to Jellyfin, the control app navigates it back to the PiellyBox
  UI (needs the DevTools connection), which shows the portal screen.
- **No portal at all:** `PIELLYBOX_FAKE_PORTAL="" bash dev/dev.sh run` —
  `Hotel_Guest` is not offered and no portal screen can appear.
- **More than one:** `PIELLYBOX_FAKE_PORTAL="Hotel_Guest,CoffeeShop_Guest"`
  also puts an existing fake network behind the portal.

**Without any browser** (state machine and API only; with pairing on, the
writes carry the TV page's `Origin`, which the app accepts from loopback):

```bash
B=http://127.0.0.1:8080
curl -X POST $B/api/pair -H 'content-type: application/json' -H "Origin: $B" \
     -d '{"ssid":"Hotel_Guest","password":"","remember":false}'   # join it
curl -s $B/api/state                                    # … "state":"portal"
curl -s $B/dev/portal                                   # the sign-in page
curl -X POST $B/dev/portal/accept -d 'room=101&terms=yes'   # sign in
curl -s $B/api/state                                    # ts_connecting → ready
curl -X POST $B/dev/portal/expire                       # session runs out
curl -s $B/api/state                                    # … back to "portal"
```

Unit tests cover the probe classification and the transitions in and out of
`portal`. What the simulation does not cover: a real portal's interception of
the probe URL, real portal pages, and the Pi — none of that has been verified
yet.

## Tests

```bash
.venv-dev/bin/pip install -r src/control_app/requirements-dev.txt   # once: pinned deps + pytest
.venv-dev/bin/python -m pytest tests -q      # from the repo root
bash dev/dev.sh test                         # host (+ guest when the VM is up)
```

Unit tests (`tests/test_core.py`) mock nmcli/tailscale/cec — they run anywhere.
They also cover the generated hotspot config (`apconf.py`) and the image-build
helpers in `scripts/lib/`. `tests/test_robustness.py` covers config
validation, the WiFi-country handling of `install.sh` and `piellybox-config`,
`watchdog.sh`, saved NetworkManager profiles, *remember* off and Tailscale
login problems; the shell scripts run there against stub `nmcli`,
`systemctl`, `curl` and `raspi-config` commands put first on `PATH`
(`watchdog.sh` does one round with `PIELLYBOX_WATCHDOG_ONCE=1`).

The dev shims (`shim.py`) fake `WifiManager.connect(ssid, password, save)`
and `saved_profiles()`: every network joined gets a fake profile for the rest
of the run. On the Pi a network paired with *remember* off gets an in-memory
NetworkManager profile (`connection add save no`): nothing is written to
disk, but `saved_profiles()` lists it until the Pi reboots, so the app treats
the network as known until then. The dev app never reboots, so the shim
keeps it listed.
`tests/test_dev_shim.py` pairs through the dev app both ways.
`tests/test_pins.py` checks that `requirements.txt` and `constraints.txt`
pin the same versions, and `tests/test_build_image.py` runs the image
builder's regulatory-domain step on a fake boot partition.

CI (`.github/workflows/ci.yml`) runs the tests on Python 3.13, `shellcheck`
on `scripts/`, `hw/` and `dev/` (including `dev/qemu/`; severity *warning* and
up, no rule excluded), and checks that every pinned
runtime dependency has an aarch64 CPython 3.13 wheel on PyPI, so a pin bump
cannot break `pip install` on the Pi.
The VM adds the *integration* layer: real Chrome via CDP, real X11 via xdotool,
a systemd service (the dev one, not the production units). If a change touches `pointer.py`, `app.py` WS handlers, or
anything in `static/`, prove it in the VM with technique 1–3 above, not just
unit tests.

## Gotchas (learned the hard way)

- **Guest disk**: 8 GB (overlay on the golden base), but Chrome + caches still eat it. When
  `status` shows >95%, run `bash dev/dev.sh clean`. Symptoms of a full disk:
  pytest dies with `FileNotFoundError: No usable temporary directory`, app
  dies silently (can't write logs).
- **Chrome profile lock**: after a hard stop, kiosk may never appear because of
  stale `Singleton*` files in `~/.config/google-chrome-for-testing/`. The
  autostart script clears them; if you launch Chrome manually, clear them first.
- **Chrome before app = ERR_CONNECTION_REFUSED** on the TV. Fix: CDP
  `Page.reload`, or just `bash dev/dev.sh deploy` (script starts app first and
  polls :8080 before launching Chrome).
- **`pkill -f <pattern>` over SSH kills your own session** (the pattern matches
  the ssh command line). Use bracketed patterns (`[r]un_dev`) or split kill and
  launch into separate commands. Prefer `deploy`, which uses systemd.
- **Tunnel is not part of the VM**: it's a host-side SSH process. After every
  VM stop/start or session end, `bash dev/dev.sh tunnel` again.
- **Don't `rm` the qcow2 while QEMU runs** — state is lost on stop. If you ever
  need to recover: stream `/dev/vda` over SSH (`sudo cat /dev/vda | zstd`) and
  convert with `qemu-img`.

## When the Pi is involved

Software parity is the goal, but these stay Pi-only: `scripts/install.sh`
(whether run from a checkout, piped, or on the first boot of a
`scripts/build_image.sh` image), the production systemd units including the
bare-X kiosk session and the generated-config hotspot — **on a real Pi 4,
`install.sh` from a checkout, the kiosk, Tailscale → Jellyfin and the phone
remote, the hotspot pairing and HDMI sound have run; the image has not** — real HDMI-CEC remote
keys (watch the traffic as in [`hw/cec.md`](../hw/cec.md), extend
`CEC_UI_COMMANDS` in `input_bridge.py`; arrows/Select captured from one real
TV, Back and red from another), Jellyfin playback performance, and client↔AP switching on the
Pi's WiFi chip. The simulated CEC pipeline (`dev/fake-cec.py`,
`dev/fake-cec-live.py`) emits the same TRAFFIC frames `cec-client -t p -d 8`
logs on real hardware, through the real parser, pump and inject path.

## Repository layout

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
                   troubleshooting) · status.md — what has been tested, limits ·
                   architecture.md — state machine + input
                   backends · development.md — dev VM workflow
dev/               dev shim (run_dev.py), QEMU dev VM harness (qemu/), fake
                   CEC, simulated captive portal, screenshot/PDF tooling
tests/             unit tests with mocked nmcli/tailscale/cec-client
.github/           CI (pytest + shellcheck), issue/PR templates, Dependabot
```

## Files map (where things live)

```
host:  ~/playground/piellybox/            ← you edit here
        src/control_app/app.py            FastAPI app, WS handlers (/ws, /ws-remote)
        src/control_app/pointer.py        CDP + xdotool pointer/keyboard sinks; CdpSink.navigate (kiosk → URL)
        src/control_app/connectivity.py   captive-portal HTTP probe (full / portal / limited / none)
        src/control_app/shim.py           the fakes: WiFi, Tailscale, captive portal
        src/control_app/input_bridge.py   CEC parse → inject (TV remote)
        src/control_app/apconf.py         renders hostapd/dnsmasq config from config.yaml (Pi hotspot)
        src/control_app/static/*.html     TV SPA, phone pair page, phone remote UI
        dev/dev.sh                        ← this toolbox
        dev/qemu/start.sh                 VM launcher (VNC 5900, SSH 2222)
        dev/run_dev.py                    dev app launcher (fake WiFi/Tailscale shims; also what the guest runs)
        dev/fake_portal.py                simulated sign-in page (/dev/portal…), mounted by run_dev.py
        scripts/install.sh                Pi installer (checkout or piped) — not run in the VM
        scripts/build_image.sh, lib/      flashable image builder + first-boot unit — not run in the VM
        scripts/kiosk-session.sh          Pi kiosk X session (Chromium only) — not run in the VM

guest: ~/jellybox-deploy/piellybox/       ← deploy target (source + .venv)
        ~/jb-start-all.sh                 autostart script (systemd service)
        /etc/systemd/system/piellybox-dev-gui.service   RemainAfterExit=yes!
        ~/chrome-linux64/chrome           kiosk Chrome, CDP on :9222
```
