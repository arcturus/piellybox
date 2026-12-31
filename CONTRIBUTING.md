# Contributing to PiellyBox

Thanks for wanting to help. PiellyBox is a small project kept by one person;
issues, hardware reports and pull requests are all welcome. Be kind and
assume good faith.

Start with the [README](README.md); the design is in
[`docs/architecture.md`](docs/architecture.md) and the dev loop in
[`docs/development.md`](docs/development.md).

## Reporting problems

- **Bugs:** open an issue with the *Bug report* template. The most useful
  things are the Pi model, the OS release (`cat /etc/os-release`), the TV
  make/model if the remote or picture is involved, what the Diagnostics
  screen shows, and the control app's log:
  `journalctl -u piellybox-control -b --no-pager | tail -n 200`
  (check it for WiFi passwords or auth keys before posting — see
  [`SECURITY.md`](SECURITY.md)).
- **"It works / doesn't work on my hardware"** reports are just as useful:
  only a Pi 4 has been tested so far (see [`docs/status.md`](docs/status.md)).
- **Security problems:** do not open a public issue; see
  [`SECURITY.md`](SECURITY.md).

## Setting up

You don't need a Pi for most work. The app and its tests run on any machine
with Python 3.11 or newer:

```bash
python3 -m venv .venv-dev
.venv-dev/bin/pip install -r src/control_app/requirements-dev.txt
.venv-dev/bin/python -m pytest tests -q   # from the repo root
bash dev/dev.sh run                       # the app with fake WiFi/Tailscale on :8080
```

`pytest` and `dev/dev.sh run` work anywhere. The QEMU dev VM (`dev/dev.sh
deploy`, used for kiosk/Chromium work) needs **Linux with KVM** — see
[`docs/development.md`](docs/development.md). Changes to `install.sh`, the
systemd units, HDMI-CEC, WiFi hardware or sound can only really be checked on
a Pi.

## Pull requests

- Keep a PR to one change, with tests for every behaviour change. Anything
  that shells out (`nmcli`, `tailscale`, `cec-client`, `sudo`, …) is mocked in
  `tests/`.
- CI runs the tests and `shellcheck` on every PR; both must pass.
- Say in the PR what you tested and **what you could not test** (most
  contributors have no Pi, TV or spare phone at hand — that's fine, just say
  so; the PR template has a place for it).
- Python dependencies are pinned in `src/control_app/requirements.txt` and
  `constraints.txt`. Change a pin only on purpose, and update both files.
- Don't edit `docs/PiellyBox-README.pdf` by hand; it is generated from the
  README with `bash dev/dev.sh pdf`.
- By contributing you agree that your contribution is licensed under the
  project's license, GPL-3.0-or-later ([`LICENSE`](LICENSE)).

## Rules of the house

These are the project's design rules (also in [`CLAUDE.md`](CLAUDE.md), for AI
coding assistants; keep the two in step).

- **One config file**: `/etc/piellybox/config.yaml` (template
  `config/config.example.yaml`) is the single source of truth. Never add
  hand-edited system config files; generate them from it (as `apconf.py`
  does). A new key must be documented in the config table in
  `docs/architecture.md` and, if user-settable, supported by
  `piellybox-config`.
- **One installer**: change `scripts/install.sh`, not a parallel path.
  Commands the unprivileged `piellybox` user runs with `sudo -n` must also be
  allowed in the sudoers file `install.sh` writes — keep that list minimal.
- **Docs state current behaviour plainly**, including what is not done or not
  verified on real hardware. Don't claim otherwise; when that changes, update
  `docs/status.md` and the README's short "Project status".
- **The README stays short**: what it is, install, walkthrough, status. Detail
  goes in `docs/`, with a link.
- Keep the README, `docs/*.md` and code comments in step with the code in the
  same change.
- Screenshots in `docs/screenshots/` are real captures (dev VM or
  `dev/dev.sh portal-shots`), not mock-ups.
- Pi-specific commands are thin wrappers, mocked in `tests/`; anything that
  shells out needs a test with the command mocked.
- The state machine in `src/control_app/state.py` is a pure function; keep it
  pure and unit-test new transitions there.
- The control API needs a paired device (issue #1; `require_pairing`, on
  by default): only the TV's own page (`_from_kiosk`: loopback + own origin
  + own `Host`) goes without a token. A new route is covered by `_deny` in
  `src/control_app/app.py` (default: kiosk or token, same-site only) — use
  that, don't add ad-hoc auth beside it; never add it to the open or
  pairing lists, and don't trust loopback alone, without flagging it.
  Actions only the TV may take go in `_KIOSK_API` (the `_from_kiosk`
  check). The tailnet is trusted like the LAN: no exemption for Tailscale
  addresses. HTML pages carry no-framing headers (`_no_framing`). Keep
  `docs/architecture.md`'s route table and the tests in
  `tests/test_auth.py` in step.
