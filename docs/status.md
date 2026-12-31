# Status and limits

What has run on real hardware, what has not, and what PiellyBox does not do.
The short version is in the [README](../README.md#project-status).

## What has been tested

| Hardware / OS | Status |
|---|---|
| Raspberry Pi 4 + Raspberry Pi OS Lite 64-bit (trixie) | tested: `install.sh` from a checkout, kiosk, Tailscale → Jellyfin, phone remote, phone pairing with the TV's code, WiFi setup from an Android phone over the box's hotspot, HDMI sound |
| Raspberry Pi 5 | not tried yet; the display may need extra setup |
| Other Raspberry Pi models (Pi 3, Zero 2 W, …) | unknown — never run |
| Raspberry Pi OS bookworm, 32-bit, or with a desktop | unknown — never run |
| TVs over HDMI-CEC | arrows and OK work on a Sony and a Panasonic, Back on the Panasonic; the Panasonic keeps Home for itself, so there the red key opens the menu ([`hw/cec.md`](../hw/cec.md)); media keys and other TVs unknown |
| Flashable image (`build_image.sh`) and the piped install | not yet run on real hardware |
| Develop workflow | tests: Python 3.11+ (CI runs them on Linux); `dev/dev.sh run` needs no Pi; the QEMU dev VM needs Linux + KVM |

If you run it on something not listed, an issue saying how it went is welcome
(see [`CONTRIBUTING.md`](../CONTRIBUTING.md)).

## Known limits and future work

Current behaviour, and what would change it:

- **Phone pairing, but no encryption.** Phones pair once with a code shown on
  the TV and then hold a token; everything else on the network (and on the
  tailnet) is refused, as are requests from other websites. The control app
  speaks plain HTTP, so the token crosses the network in clear: someone who
  can watch the WiFi traffic (an open hotel network) could copy it. A paired
  phone can do everything the TV can. Pairing with the code works on
  a real Pi, and the phone stays paired after a reboot; the limit on wrong
  codes and forgetting a phone have only run in tests. *Future:* TLS.
- **Back from Jellyfin: the default key does not work on every TV.** Home
  (CEC *Root Menu*) on the TV remote, or a button on the phone remote, brings
  up the PiellyBox menu over Jellyfin and goes back again; Back stays
  Jellyfin's. Some TVs keep Home for themselves: on a Panasonic,
  `sudo piellybox-config set return_key red` makes the red key do it. Whether
  a Sony BRAVIA passes Home on is unknown. When the connection drops for 15 s
  while Jellyfin is on screen, the TV shows the PiellyBox screen that explains
  it, and Jellyfin comes back with the connection
  ([`usage.md`](usage.md#getting-back-to-the-piellybox-menu-from-jellyfin)).
  All of this has worked on a real Pi. Playback is not paused first (leaving
  Jellyfin stops it). *Future:* more TVs.
- **Captive-portal WiFi: handled for plain web sign-in pages, not yet
  verified on a real one.** The box detects a network that needs a
  click-through page (hotels, cafés), shows that page on the TV and continues
  on its own once it has been completed with the phone remote
  ([`usage.md`](usage.md#wifi-with-a-sign-in-page-captive-portals)). So
  far this has only run against the dev environment's simulated portal — not
  on a real captive-portal network, and not on a real Pi. Not supported:
  WPA-Enterprise / 802.1X networks; portals that need an app; networks that
  block VPNs (sign-in works, Tailscale still fails, and the box shows the
  normal "Can't reach home" error); accepting terms automatically; MAC
  cloning. The sign-in page is shown through Chromium's DevTools connection;
  without it the page cannot be opened. *Future:* verification on real
  networks.
- **WiFi setup from a phone: checked with Android, not yet with an iPhone.**
  Each box makes its own random hotspot passphrase at install (a box upgraded from the old shared default gets a new one); the TV shows it
  with a WiFi-join QR code, and only the TV's own page can read it from the
  API. With no network and no input for 60 s the hotspot starts by itself, and
  an unused one stops after 10 minutes (after 2 when it started by itself on a
  box that knows a network, e.g. after a power cut, so the box gets back on
  the router soon). On a real Pi, with an Android phone: joining by the QR
  code, the hotspot starting by itself, the *wrong password* message and
  trying again have worked, and a second install got a different passphrase.
  The *network not found* message and the 2- and 10-minute stops have only
  run in tests and the dev environment.
- **Partly verified on real hardware.** The [table above](#what-has-been-tested)
  lists what has run on a real Pi. Not yet run on one: the media keys, the
  flashable image and its first boot, the piped install, real captive portals, and
  [`hw/check.sh`](../hw/check.sh), the security check meant for it. The dev VM
  does not exercise `install.sh` or the production units.
