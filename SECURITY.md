# Security policy

PiellyBox is a hobby project at an early stage (no release yet). This page
says plainly how safe it is today, and how to tell the maintainer about a
problem without making it public first.

## Use it on networks you trust

Today a PiellyBox is only as safe as the network it is on. Anyone who can
reach it over the network can control it. Use it at home, on a hotel or café
network only if you accept that other guests could drive it, and do not put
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
  can except see the hotspot passphrase; tokens are revoked all at once
  (`sudo piellybox-config forget-phones`, *Forget phones* on any paired
  phone's remote page, or the TV's status screen), not one by one; wrong
  codes lock pairing for everyone, so someone on the network can block
  pairing until someone at the TV presses *Pair a phone* (or the hotspot or
  sign-in screen comes up), which ends the lockout; and
  `require_pairing: false` in the config file
  (`sudo piellybox-config pairing off`) brings back the open behaviour of
  earlier versions, where anyone on the network (WiFi, hotspot, tailnet)
  could drive the box. The kiosk's Chromium shows pages PiellyBox does not
  control (captive-portal sign-in pages, Jellyfin); they do not get the
  TV page's access, but the setup does not isolate them further. Not yet
  verified on a real Pi or phone. Details:
  [`docs/architecture.md`](docs/architecture.md#authentication-and-phone-pairing).
- **The setup hotspot's passphrase is only a WPA2 passphrase** ([#4]).
  Every box makes its own random one at install (12 characters, about 59
  bits; a box upgraded from the old shared default gets a new one on its next
  `install.sh` run), and the control API gives it only to the TV's own page,
  not to other callers. Whoever learns it — by seeing the TV, or from the
  config file — can join the hotspot while it is up and reach the
  unauthenticated API and pairing page; the WiFi password typed on the
  pairing page travels over plain HTTP inside that WPA2 network. The hotspot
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
  compromised Chromium can still use the unauthenticated API ([#1]) like
  anyone on the network. The hotspot unit, which `piellybox` may start, reads
  and writes nothing in `/etc/piellybox` as root: it saves a missing hotspot
  passphrase as `piellybox` and runs `apconf.py` as root on a copy of the
  config in its own root-only directory (earlier versions ran it as root on
  `/etc/piellybox`, which let `piellybox` take over root's `/run/piellybox`
  files through a symbolic link, and so get root; `install.sh` brings the new
  unit).
  **Still open:** the config writer, also used by `piellybox-config` run
  with `sudo`, writes a temporary file in `/etc/piellybox` without refusing
  a symbolic link the `piellybox` user could have put there, so `piellybox`
  can still get root through an admin's next `sudo piellybox-config set …`;
  and the
  wrappers let `piellybox` join a WiFi network, delete a WiFi profile, take
  Tailscale down or up, and log a box that is not logged in into a tailnet
  with a key of its choosing. Boxes installed before these changes get them
  (new sudoers file, root-owned code, kiosk user, Chromium profile moved with
  the Jellyfin login) when `install.sh` is run again; passwords already
  logged stay until the old logs rotate out. Not yet verified on a real Pi.
- **Secrets in the config file.** `/etc/piellybox/config.yaml` holds the
  Tailscale auth key until it has been used (it is then cleared) and saved
  WiFi passwords. Protect the SD card and SSH access accordingly; with the
  flashable image, `piellybox.yaml` on the boot partition holds the same
  values until the first boot succeeds.
- The kiosk's Chromium DevTools port (`9222`) is used by the control app to
  drive the TV page. Chromium binds it to localhost; it is not meant to be
  reachable from the network.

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
