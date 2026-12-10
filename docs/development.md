# Developing PiellyBox with the dev VM

Everything that runs on software (control app, SPA, state machine, phone remote,
CEC pipeline, Tailscale) runs **for real** in an x86_64 QEMU guest. The only
things you cannot test there are the physical bits: HDMI-CEC hardware, video
decode, and the specific Pi WiFi chip's AP-mode quirks (see `dev/README.md`).

The VM is your integration target for every change. Treat "it works in the VM"
as the definition of done for software work.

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
3.13. So `apt` behavior, service names, and even the tailscale `.deb` in the
guest match what the Pi will run. The only thing the VM can't test is the ARM
kernel/firmware layer (CEC hardware, video decode).

Building a fresh guest is scripted — this is the first step of any new
environment:

```bash
bash dev/dev.sh image        # 1. fetch + SHA512-verify stock trixie, then BAKE the golden base
bash dev/dev.sh start        # 2. boot (cloud-init: user, SSH key, X11+openbox, NM) — fully automatic
bash dev/dev.sh provision    # 3. Chrome-for-testing, venv (pinned deps), autostart svc, dev config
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
X11+openbox — all driven by the seed). The golden base also carries an 8 GB
root (pre-grown), so the old chronic disk-full problem is gone.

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
| `bash dev/dev.sh image` | Fetch + verify stock trixie, bake golden base (cloud-init+ssh) — one-time |
| `bash dev/dev.sh provision` | Fresh-guest setup: Chrome, venv, autostart, config |
| `bash dev/dev.sh status` | One screen: VM / app state / Chrome / tunnel / guest disk |
| `bash dev/dev.sh start` / `stop` | Boot / stop QEMU (KVM handled via `sg kvm`) |
| `bash dev/dev.sh deploy` | **sync + restart service + wait until app answers** |
| `bash dev/dev.sh sync` | Push host source → guest `~/jellybox-deploy/piellybox` only |
| `bash dev/dev.sh test` | pytest on host AND guest (both must pass before you push) |
| `bash dev/dev.sh tunnel [off]` | Manage host `:18080` → guest `:8080` (phone UI) |
| `bash dev/dev.sh logs [-n N]` | Tail the control-app log in the guest |
| `bash dev/dev.sh shot out.png` | Screenshot the TV screen (scrot in guest, pulled to host) |
| `bash dev/dev.sh clean` | Free guest disk — **the VM is 4.8 GB and fills up** |
| `bash dev/dev.sh shell` | SSH shell into the guest |

## First boot of a fresh session

```bash
cd ~/playground/piellybox
bash dev/dev.sh start       # if VM is down (background; ~30 s to boot)
bash dev/dev.sh tunnel      # phone UI on http://127.0.0.1:18080
bash dev/dev.sh status      # expect: app state ready, chrome up, tunnel up
```

The guest's systemd service `piellybox-dev-gui.service` starts the control app
**and** kiosk Chrome automatically at boot — you never launch them by hand.
The tunnel is a host-side process; it dies when your session ends, hence the
explicit `tunnel` step.

## What to look at, and where

- **TV screen (kiosk)**: VNC on `localhost:5900`, no password. Or
  `bash dev/dev.sh shot /tmp/now.png` for a file you can open.
- **Phone UI**: `http://127.0.0.1:18080/remote?base=http://127.0.0.1:18080`
  (touchpad + virtual keyboard), pairing at `/pair?base=...`.
- **App state**: `curl http://127.0.0.1:18080/api/state` —
  splash → wifi_* → ts_connecting → `ready`.
- **Logs**: `bash dev/dev.sh logs -n 100` (guest `/tmp/jb-app.log`).
- **Chrome/CDP**: guest port 9222, first page target from `/json/list`.

## Verifying things that "happen on the TV"

The app is headless to you — the proof is what renders. Three techniques:

1. **Screenshot + look**: `bash dev/dev.sh shot /tmp/x.png`, then open it
   (or have vision analyze it). Always do this after any UI/state change.
2. **CDP introspection** (guest): query the live DOM of the kiosk page, e.g.
   read an input's value to prove typing landed:
   ```bash
   ssh -i dev/qemu/id_ed25519 -p 2222 ubuntu@localhost \
     'cd ~/jellybox-deploy/piellybox && .venv/bin/python /tmp/jb-cdp-probe3.py'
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

## Tests

```bash
bash dev/dev.sh test     # host + guest, both must be green
```

Unit tests (`tests/test_core.py`) mock nmcli/tailscale/cec — they run anywhere.
The VM adds the *integration* layer: real Chrome via CDP, real X11 via xdotool,
real systemd service. If a change touches `pointer.py`, `app.py` WS handlers, or
anything in `static/`, prove it in the VM with technique 1–3 above, not just
unit tests.

## Gotchas (learned the hard way)

- **Guest disk**: 8 GB overlay, but Chrome + caches still eat it. When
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

Software parity is the goal, but these stay Pi-only: real HDMI-CEC remote codes
(`cec-client -s`, extend `CEC_KEY_MAP` in `input_bridge.py`), Jellyfin playback
performance on 2 GB RAM, and client↔AP switching on the Pi's WiFi chip. The
simulated CEC pipeline (`dev/fake-cec.py`) exercises the exact parse→inject path
on the host — use it for bridge changes.

## Files map (where things live)

```
host:  ~/playground/piellybox/            ← you edit here
        src/control_app/app.py            FastAPI app, WS handlers (/ws, /ws-remote)
        src/control_app/pointer.py        CDP + xdotool pointer/keyboard sinks
        src/control_app/input_bridge.py   CEC parse → inject (TV remote)
        src/control_app/static/*.html     TV SPA, phone pair page, phone remote UI
        dev/dev.sh                        ← this toolbox
        dev/qemu/start.sh                 VM launcher (VNC 5900, SSH 2222)
        dev/run_dev.py                    host-side app launcher (with shims)

guest: ~/jellybox-deploy/piellybox/       ← deploy target (source + .venv)
        ~/jb-start-all.sh                 autostart script (systemd service)
        /etc/systemd/system/piellybox-dev-gui.service   RemainAfterExit=yes!
        ~/chrome-linux64/chrome           kiosk Chrome, CDP on :9222
```
