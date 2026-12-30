# CLAUDE.md

PiellyBox: a Raspberry Pi 4 that boots into a Chromium kiosk, gets onto WiFi
(known network, TV-remote picker, or phone pairing via its own hotspot), gets
past captive portals, joins the home tailnet and opens Jellyfin fullscreen.
Inputs are only the TV remote (HDMI-CEC) and a phone browser. Start with
`README.md`; the design is in `docs/architecture.md`, the dev loop in
`docs/development.md`, the end-user guide in `docs/usage.md`.

## Commands

```bash
python3 -m venv .venv-dev && .venv-dev/bin/pip install -r src/control_app/requirements-dev.txt  # once
.venv-dev/bin/python -m pytest tests -q   # from the repo root; mocks nmcli/tailscale/cec-client
bash dev/dev.sh run      # app locally, fake WiFi/Tailscale + simulated captive portal, :8080
                         # TV: http://127.0.0.1:8080/   phone: /remote   pairing: /pair
bash dev/dev.sh deploy   # push to the QEMU dev VM, restart app + kiosk Chrome (see docs/development.md)
bash dev/dev.sh pdf      # regenerate docs/PiellyBox-README.pdf after editing README.md
```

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
    hostapd/dnsmasq config from `config.yaml`), `jellyfin.py` (health check +
    Chromium rule for the optional `jellyfin_address` pin), `config.py`,
    `shim.py` (dev fakes).
  - `static/` — `index.html` (TV SPA), `remote.html` (phone), `pair.html`.
- `scripts/install.sh` — the **only** install procedure (checkout, piped, or
  run by the flashable image's first boot via `build_image.sh` + `lib/`).
- `scripts/piellybox-config` — host CLI for the config file.
- `services/` — systemd units; `dev/` — dev shim, QEMU VM harness, fake CEC,
  fake portal, screenshot/PDF tooling; `hw/` — hardware notes and `check.sh`, the
  read-only security check to run on a real box (`tests/test_hw_check.py`).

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
  portals were only tested against the simulated one. Don't claim otherwise; update README "Future work / not
  implemented" when that changes.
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

## Open epics (GitHub issues)

All still open except #2; "merged" means the main work landed and hardware
checks or follow-ups remain.

- #1 auth for API / remote / pairing — merged (PRs #31, #37); left: TLS;
  pairing by code and staying paired after a reboot work on a real Pi; not
  verified there: the per-address limit, per-phone list/revoke and `Host`
  allowlist.
- #2 return from Jellyfin to the PiellyBox screens — closed (PR #33); the
  default return key (Home) is kept by a Panasonic TV, where `red`
  works; auto-return works on a real Pi too.
- #3 captive portals — merged (PR #5); awaiting real-network verification.
- #4 per-device hotspot passphrase — merged (PR #27); QR join (Android)
  and different passphrases on two installs work on a real Pi; iOS open.
- #14 never stranded (hotspot auto-start, pairing retry) — merged (PR #27);
  auto-start and wrong password work on a real Pi; iOS pairing open.
- #15 playback on the Pi — HDMI sound done (PR #20), fresh install
  included; no scans during playback, codec table open.
- #16 field robustness — merged (PR #24).
- #17 secrets and privileges — merged (PRs #26, #30, #32); the upgrade to
  the `piellybox-kiosk` user has run on one Pi.
- #18 v0.1 release — license, SECURITY.md, CI, versioned install done;
  owner settings, a hardware pass on `main` and the tag open.
- #19 phone's own keyboard on the remote — merged (PR #22); real phones and
  password managers not checked.
