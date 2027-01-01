# CLAUDE.md

PiellyBox: a Raspberry Pi 4 that boots into a Chromium kiosk, gets onto WiFi
(known network, TV-remote picker, or phone pairing via its own hotspot), gets
past captive portals, joins the home tailnet and opens Jellyfin fullscreen.
Inputs are only the TV remote (HDMI-CEC) and a phone browser. Start with
`README.md`; the design is in `docs/architecture.md`, the dev loop in
`docs/development.md`, the end-user guide in `docs/usage.md`, what has been
tested and the known limits in `docs/status.md`.

## Commands

```bash
python3 -m venv .venv-dev && .venv-dev/bin/pip install -r src/control_app/requirements-dev.txt  # once
.venv-dev/bin/python -m pytest tests -q   # from the repo root; mocks nmcli/tailscale/cec-client
.venv-dev/bin/python -m pytest tests/test_auth.py -q -k forget   # one file / one topic while iterating
.venv-dev/bin/pip install shellcheck-py==0.12.0.1                 # once; CI's version, then:
.venv-dev/bin/shellcheck --severity=warning scripts/*.sh scripts/lib/*.sh scripts/piellybox-config dev/*.sh dev/qemu/*.sh hw/*.sh
bash dev/dev.sh run      # app locally, fake WiFi/Tailscale + simulated captive portal, :8080
                         # TV: http://127.0.0.1:8080/   phone: /remote   pairing: /pair
bash dev/dev.sh deploy   # push to the QEMU dev VM, restart app + kiosk Chrome (see docs/development.md)
bash dev/dev.sh pdf      # regenerate docs/PiellyBox-README.pdf after editing README.md
```

- `pytest`, `shellcheck` and `dev.sh run` work on macOS and Linux; the VM
  commands (`start`, `deploy`, `shot`, …) need Linux with KVM. Neither runs
  `install.sh` or the production units: only a Pi does.
- `tests/test_pairing_pages.py` and `tests/test_remote_page.py` drive the real
  pages in headless Chrome and are skipped without one (`PIELLYBOX_CHROME`
  points at a binary). After a change in `static/`, check they really ran.
- `dev.sh run` keeps its config in `~/.piellybox-dev` (`PIELLYBOX_CONFIG_DIR`),
  never `/etc/piellybox`; `PIELLYBOX_PORT` changes the port. The other knobs
  are listed at the top of `dev/run_dev.py`.
- CI runs pytest on Python 3.13 (what the Pi has), shellcheck as above, and
  checks that every pinned runtime dependency has an aarch64 cp313 wheel.

## Layout

- `src/control_app/` — FastAPI control app (`app.py` wires everything).
  - `state.py` — the state machine. `transition(state, observation)` is a
    **pure function**; the 3 s poller in `app.py` supplies observations and
    does the side effects. Keep it pure and unit-test new transitions there.
    States are exactly: `splash wifi_scan wifi_needed wifi_connecting portal
    ts_connecting ready error`.
  - `wifi.py` (nmcli + hotspot units), `tailscale.py` (tailscale CLI),
    `connectivity.py` (captive-portal probe), `input_bridge.py` (CEC →
    xdotool), `pointer.py` (phone remote → CDP, xdotool fallback;
    `CdpSink.navigate` drives the kiosk tab), `apconf.py` (renders
    hostapd/dnsmasq config from `config.yaml`), `auth.py` (pairing codes,
    device tokens), `jellyfin.py` (health check +
    Chromium rule for the optional `jellyfin_address` pin), `config.py`,
    `shim.py` (dev fakes).
  - `static/` — `index.html` (TV SPA), `remote.html` (phone), `pair.html`.
- `scripts/install.sh` — the **only** install procedure (checkout, piped, or
  run by the flashable image's first boot via `build_image.sh` + `lib/`).
- `scripts/piellybox-config` — host CLI for the config file;
  `kiosk-session.sh` — the kiosk's X session (Chromium only); `watchdog.sh` —
  restarts tailscaled, reconnects WiFi; `lib/piellybox-nm.sh` and
  `lib/piellybox-ts.sh` — the root wrappers for WiFi and Tailscale changes.
- `services/` — systemd units; `dev/` — dev shim, QEMU VM harness, fake CEC,
  fake portal, screenshot/PDF tooling; `hw/` — hardware notes and `check.sh`, the
  read-only security check to run on a real box (`tests/test_hw_check.py`).

## On the Pi

- Code and venv: `/opt/piellybox`, root-owned, read-only to the services.
- Two users: `piellybox` runs the control app, owns `/etc/piellybox` and has
  the only sudo rules; `piellybox-kiosk` runs Xorg + Chromium, has no sudo
  rules and cannot read the config. Don't blur the two.
- As root the app may only start/stop the two hotspot units, run `nmcli radio
  wifi on`, and call the two wrappers in `/usr/local/lib/piellybox/`, which
  check every argument; all other WiFi and Tailscale changes go through those.
  Secrets go to them on standard input, never on a command line or in a log.
- Logs: `journalctl -u piellybox-control -b` (also `-kiosk`, `-watchdog`).

## Easy to break

- `app.py` calls the managers that `shim.py` fakes: change a signature in
  `wifi.py` or `tailscale.py` and the shim must follow (`tests/test_dev_shim.py`).
- While connected, WiFi reads use nmcli's cached list (`--rescan no`): a scan
  takes the radio off-channel and disturbs playback.
- `watchdog.sh` reads `wifi_busy` from `/api/state` to stay out of a network
  switch; that route is open to local programs for this reason.
- Config is parsed with only `true`/`false` as booleans, so `wifi_country: NO`
  stays Norway. Error messages about secret settings name the key, never the
  value.
- A dependency pin lives in both `requirements.txt` and `constraints.txt`
  (`tests/test_pins.py`).

## Rules of the house

Human contributors get these rules, plus setup, issue and PR guidance, from
`CONTRIBUTING.md`; keep the two copies in step.

- **One config file**: `/etc/piellybox/config.yaml` (template
  `config/config.example.yaml`) is the single source of truth. Never add
  hand-edited system config files; generate them from it (as `apconf.py`
  does). A new key must be documented in the config table in
  `docs/architecture.md` and, if user-settable, supported by `piellybox-config`.
- **One installer**: change `install.sh`, not a parallel path. Commands the
  unprivileged `piellybox` user runs with `sudo -n` must also be allowed in
  the sudoers file `install.sh` writes — keep that list minimal.
- **Docs state current behaviour plainly**, including what is not done or not
  verified. On a real Pi 4: `install.sh` from a checkout, the kiosk, Tailscale
  → Jellyfin, the phone remote, CEC arrows and OK on two TVs (Back on
  one), HDMI sound (PipeWire, also on a fresh install), hotspot pairing with
  Android (join QR, auto-start, wrong password and retry, a passphrase that
  differs between two installs), the upgrade to root-owned code and the `piellybox-kiosk` user,
  phone pairing with a code and the return key (`red`, phone Home) have run;
  not the image, the piped install, CEC media keys or other TVs, an iPhone,
  the hotspot's *network not found* message and unused-hotspot stops, nor the PR #37 auth changes (per-address pairing
  limit, per-phone list and revoke, `Host` check on pairing and with pairing off); captive
  portals were only tested against the simulated one. Don't claim otherwise; when that
  changes, update `docs/status.md` and the README's short "Project status".
- **The README stays short**: what it is, install, walkthrough, status. Detail
  goes in `docs/`, with a link.
- Keep README, `docs/*.md` and code comments in step with the code in the
  same change. The README PDF is generated (`dev/dev.sh pdf`), never edited.
- Screenshots in `docs/screenshots/` are real captures (dev VM or
  `dev/dev.sh screens-shots`, `portal-shots`, …), not mock-ups.
- Pi-specific commands are thin wrappers, mocked in `tests/`; anything that
  shells out needs a test with the command mocked.
- The control API needs a paired device (epic #1; `require_pairing`, on by
  default): only the TV's own page (`_from_kiosk`: loopback + own origin +
  own `Host`) goes without a token. A new route is covered by `_deny` in
  `app.py` (default: kiosk or token, same-site only) — use that, don't add
  ad-hoc auth beside it; never add it to the open or pairing lists, and
  don't trust loopback alone, without flagging it. Actions only the TV may
  take go in `_KIOSK_API` (the `_from_kiosk` check). The tailnet is trusted
  like the LAN: no exemption for Tailscale addresses. HTML pages carry
  no-framing headers (`_no_framing`). Keep `docs/architecture.md`'s route
  table and the tests in `tests/test_auth.py` in step.

For a new release, change the version in the install commands in `README.md`
and `docs/usage.md`, and regenerate the PDF, before tagging.

## Epics (GitHub issues)

As of 2027-01-01; `gh issue list` has the current state. Issue comments can be
older than the hardware list above.

Open:

- #3 captive portals — merged (PR #5); left: a real Pi and a real portal
  network. Known risks: guest networks that isolate the phone from the box,
  and tailnets that override local DNS (the probe then misses the portal).
- #48 after v0.1.0 — left: on a real Pi, installing from the tag, the piped
  install and the image; then a prebuilt image on a release.

Closed, with what was still unchecked or left out:

- #1 auth (PRs #31, #37) — TLS is a documented limit, not implemented; the
  PR #37 changes and port 9222 being unreachable from other machines are not
  checked on a Pi.
- #2 return from Jellyfin (PR #33) — a Panasonic TV keeps the default return
  key (Home); `red` works there.
- #4 hotspot passphrase and #14 never stranded (PR #27) — iPhone pairing.
- #15 playback (PR #20) — codec table, HDMI1.
- #16 field robustness (PR #24) — its exit criteria on a real Pi.
- #17 secrets and privileges (PRs #26, #30, #32) — `hw/check.sh` has not been
  run on a Pi.
- #18 v0.1 release (PRs #23, #30, #46) — `v0.1.0` is out; the rest moved to #48.
- #19 phone's own keyboard (PR #22) — real phones, password managers.
