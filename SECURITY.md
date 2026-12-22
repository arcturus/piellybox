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

- **The control API has no authentication** ([#1]). The control app listens
  on `0.0.0.0:8080`. Anyone on the same network (the WiFi the box joined, its
  setup hotspot, or your tailnet) can open the phone remote (`/remote`) and
  the pairing page (`/pair`), move the pointer and type in the kiosk, make
  the box join another WiFi network, change the Jellyfin address it opens,
  submit a Tailscale auth key (moving the box to another tailnet), and read
  its settings, including the setup hotspot's passphrase. This is on purpose
  for now, so a phone connects without a pairing step.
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
- **Secrets can end up in the system log, and the sudo rules are broad**
  ([#17]). The app runs as the unprivileged `piellybox` user and makes network
  changes with `sudo -n`. WiFi passwords and the Tailscale auth key are passed
  on the command line, and sudo logs commands by default, so they can appear
  in plain text in the journal / auth log. The sudoers file `install.sh`
  writes uses wildcards (for example for `tailscale up` and `nmcli`), so any
  process running as `piellybox` — which includes the kiosk's Chromium — can
  run those commands with arguments of its choosing, which can amount to
  root.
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
