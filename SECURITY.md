# Security policy

PiellyBox is a hobby project at an early stage (no release yet). This page
says plainly how safe it is today, and how to tell the maintainer about a
problem without making it public first.

## Use it on networks you trust

Today a PiellyBox is only as safe as the network it is on. By default only
the TV's own page and phones paired with a code shown on the TV can control
it ([#1]), but the control app speaks plain HTTP: anyone who can watch the
network's traffic can copy a paired phone's token, and with pairing turned
off anyone who can reach the box (WiFi, setup hotspot, tailnet) can drive it.
The tailnet is trusted like the LAN: a device on it gets no more and no less
than one on the WiFi. Use it at home, on a hotel or café network only if you
accept that other guests watching the traffic could drive it, and do not put
it on a network you don't control if that worries you.

## Threat model as it is today

These are known, deliberate or not-yet-fixed weaknesses. Reports that only
restate them are not needed, but ideas or fixes for them are welcome in the
linked issues.

- **Phone pairing over plain HTTP** ([#1]). The control app listens on
  `0.0.0.0:8080`. Only the TV's own page (loopback, the UI's own origin and
  `Host`) and devices that paired with a short-lived, single-use code shown
  on the TV can use it; requests from other websites are refused. The
  remaining limits: there is **no TLS**, so the code and the long-lived
  device tokens cross the network in clear and anyone who can watch the
  traffic (an open WiFi, or anyone with the network's WPA2 passphrase) can
  copy a token and drive the box; a paired device can do everything the TV
  can except see the hotspot passphrase, and any paired device can list and
  revoke the others (one at a time or all at once, as can the TV's status
  screen and `sudo piellybox-config forget-phone <id>` /
  `forget-phones`); wrong codes slow down the address that sends them, but
  someone with many addresses (or one address for about 20 minutes) can
  still lock pairing for everyone until someone at the TV presses *Pair a
  phone* (or the hotspot or sign-in screen comes up), which ends the
  lockout; and `require_pairing: false` in the config file
  (`sudo piellybox-config pairing off`) brings back the open behaviour of
  earlier versions, where anyone on the network (WiFi, hotspot, tailnet)
  could drive the box. The pairing routes (and, with pairing off, the
  whole API) answer only requests addressed to the box by IP address or by
  one of its own names, so a web page that re-points its own name at the
  box (DNS rebinding) is refused: it cannot spend wrong codes from a LAN
  phone's address or get a token. Pages are sent with `X-Frame-Options: DENY` and
  `Content-Security-Policy: frame-ancestors 'none'`, so another site cannot
  frame them (clickjacking). The kiosk's Chromium shows pages PiellyBox does
  not control (captive-portal sign-in pages, Jellyfin); they do not get the
  TV page's access, but the setup does not isolate them further. On a
  real Pi, pairing one phone with the code has worked; the refusals above
  have only run in tests. Details:
  [`docs/architecture.md`](docs/architecture.md#authentication-and-phone-pairing).
- **The setup hotspot's passphrase is only a WPA2 passphrase** ([#4]).
  There is no shared default any more: every box makes its own random one at
  install (12 characters, about 59 bits; a box upgraded from the old shared
  default gets a new one on its next `install.sh` run, and the control app
  makes one if the config has none), and the control API gives it only to
  the TV's own page, not to other callers. Whoever learns it — by seeing the
  TV, or from the config file — can join the hotspot while it is up and
  reach the pairing page (with pairing off, the whole API); the WiFi
  password typed on the pairing page travels over plain HTTP inside that
  WPA2 network. On a real Pi, two installs got different
  passphrases. The hotspot
  now also starts by itself when the box has no network and nobody has
  pressed anything for a minute, so it is up more often than before. An empty
  passphrase makes the hotspot open. New one:
  `sudo piellybox-config new-ap-passphrase`.
- **Secrets and sudo rules** ([#17]). The app runs as the unprivileged
  `piellybox` user and makes network changes with `sudo -n`. WiFi passwords
  and the Tailscale auth key are no longer passed on a command line: the app
  hands them to two root-owned wrapper scripts on standard input, and the
  wrappers give them to `nmcli` / `tailscale` in a short-lived root-only file
  (see the privileges part of [`docs/architecture.md`](docs/architecture.md)).
  The sudoers file `install.sh` writes has no wildcards: besides the exact
  hotspot `systemctl` lines and `nmcli radio wifi on`, it allows only the
  wrappers, which refuse any operation, option or extra argument the app does
  not use (no `tailscale up --ssh`, no other tailnet settings, no
  `passwd-file` of the caller's choosing). It also turns off sudo's logging of
  the `piellybox` user's allowed commands. The code root runs —
  `/opt/piellybox` (the venv, `src/`, `scripts/`), used by the hotspot and
  watchdog units, the kiosk unit's first step and `piellybox-config` — is
  owned by root and not writable by the service users; they write only the
  config (`/etc/piellybox`, the app's user) and their own homes in
  `/var/lib`. The kiosk (Xorg + Chromium) runs as its own user,
  `piellybox-kiosk`, with no sudo rules and no access to the config; the
  control app's user may use its display (for TV-remote keys) and, like any
  local process, drive its Chromium through DevTools on `127.0.0.1:9222`. A
  compromised Chromium (code running as `piellybox-kiosk`) is a local
  process: like any local user, it can send the requests the TV page sends
  and so has the TV page's access to the API ([#1]). The hotspot unit, which `piellybox` may start, reads
  and writes nothing in `/etc/piellybox` as root: it saves a missing hotspot
  passphrase as `piellybox` and runs `apconf.py` as root on a copy of the
  config in its own root-only directory (earlier versions ran it as root on
  `/etc/piellybox`, which let `piellybox` take over root's `/run/piellybox`
  files through a symbolic link, and so get root; `install.sh` brings the new
  unit).
  The config writer (the control app's, and `piellybox-config`'s, which runs
  with `sudo`) writes `config.yaml` and `paired-phones.json` through a new
  file with a random name that it creates itself (never an existing name or
  symbolic link the `piellybox` user put in `/etc/piellybox`), sets its owner
  and mode on the open file, and renames it into place (earlier versions
  wrote through `config.yaml.tmp`, which let `piellybox` get root through an
  admin's next `sudo piellybox-config set …`).
  **Still open:** the
  wrappers let `piellybox` join a WiFi network, delete a WiFi profile, take
  Tailscale down or up, and log a box that is not logged in into a tailnet
  with a key of its choosing. Boxes installed before these changes get them
  (new sudoers file, root-owned code, kiosk user, Chromium profile moved with
  the Jellyfin login) when `install.sh` is run again; passwords already
  logged stay until the old logs rotate out. The upgrade has run on one real
  Pi (login and sound survived); the restrictions themselves were not probed
  there.
- **Secrets in the config file.** `/etc/piellybox/config.yaml` holds the
  Tailscale auth key until it has been used (it is then cleared) and saved
  WiFi passwords. Protect the SD card and SSH access accordingly; with the
  flashable image, `piellybox.yaml` on the boot partition holds the same
  values until the first boot succeeds.
- **Chromium's DevTools port** (`9222`) is how the control app drives the TV
  page. Chromium listens on `127.0.0.1` only (its default;
  `kiosk-session.sh` also passes `--remote-debugging-address=127.0.0.1`), so
  it is not reachable from the network — checked on a desktop Chrome, not
  yet on a Pi. On loopback DevTools has no authentication: any local
  process, of any user, can drive the kiosk and everything it can do (see
  [`docs/architecture.md`](docs/architecture.md)).

None of this has had an outside security review.

## Supported versions

There are no releases yet. Only the current `main` branch is looked at;
fixes land there.

## Reporting a vulnerability

Please report security problems **privately**, not in a public issue:

- Use GitHub's private vulnerability reporting: the **Report a
  vulnerability** button under this repository's **Security** tab
  (`https://github.com/arcturus/piellybox/security/advisories/new`).
  *This has to be enabled by the repository owner in the repository
  settings; until it is, the button does not appear.* If it is missing, open
  a public issue that only asks for a private contact, without any details.

Include what you found, how to reproduce it, which version (commit) and
hardware/OS, and what an attacker would need (same WiFi, the hotspot, the
tailnet, physical access…).

This is maintained by one person in spare time: expect an acknowledgement
within a couple of weeks, not hours. Once a fix is out, you will be credited
in the advisory unless you prefer not to be.

[#1]: https://github.com/arcturus/piellybox/issues/1
[#4]: https://github.com/arcturus/piellybox/issues/4
[#17]: https://github.com/arcturus/piellybox/issues/17
