# PiellyBox

PiellyBox turns a Raspberry Pi into a travel box for your own
[Jellyfin](https://jellyfin.org) media server. Plug it into any TV or
projector, get it onto the WiFi, and your library at home opens fullscreen.

It reaches home through [Tailscale](https://tailscale.com), a private network
between your own devices, so your server doesn't have to be open to the
internet.
There is no keyboard or mouse: the TV's own remote drives it over the HDMI
cable (HDMI-CEC), and your phone does the typing.

- **Starts by itself.** Known WiFi → home → Jellyfin, with nothing to press.
- **Sets up new WiFi from your phone.** Scan a QR code on the TV and type the
  password on your phone.
- **Handles hotel and café sign-in pages.** It shows the page on the TV and you
  fill it in from your phone. (Tried only on a simulated one so far.)
- **Says what is wrong.** When it can't reach home, the TV names the step that
  failed.

[What you need](#what-you-need) · [Install](#install) ·
[Walkthrough](#walkthrough) · [Project status](#project-status) ·
[Documentation](#documentation)

## What you need

- A **Raspberry Pi 4** with its power supply (5 V / 3 A USB-C) and a microSD card. Other models
  have not been tried.
- **Raspberry Pi OS Lite (64-bit), Debian 13 "trixie"**. No desktop needed.
- A **Jellyfin server** you already run, on your Tailscale network.
  PiellyBox is only the player.
- A **Tailscale account**, and an auth key for the box from its admin console.
- A **TV or projector with HDMI**. If its remote doesn't reach the box, your
  phone can stand in for it.
- A **phone** with a browser.

## Install

Allow roughly half an hour to an hour, most of it downloads (an estimate).

1. Write Raspberry Pi OS Lite to the card with
   [Raspberry Pi Imager](https://www.raspberrypi.com/software/). In its
   settings, turn on SSH and give it your WiFi (or use an Ethernet cable).
2. Boot the Pi, connect over SSH, and run the installer:

```bash
sudo apt install -y git
git clone --branch v0.1.0 https://github.com/arcturus/piellybox
cd piellybox
sudo ./scripts/install.sh
```

3. Tell it where home is. This asks for your Jellyfin address, the server's
   name in Tailscale, the auth key and your WiFi country:

```bash
sudo piellybox-config setup
```

4. Connect the Pi to the TV (the HDMI0 port), turn HDMI-CEC on in the TV's
   settings, and restart it with `sudo reboot`.

The TV shows the PiellyBox screen, then Jellyfin's login page. You log in once;
after that, on any WiFi it knows, powering it on is all it takes.

The [usage guide](docs/usage.md#1-one-time-setup) covers the other ways to
install (without a checkout, or as a ready-to-flash SD card image), what the
installer changes, and upgrades.

## Walkthrough

These are captures of the real app in the development environment, with
simulated WiFi, Tailscale and hotel network. They are not photos of a TV.

### Getting online

At power-on the box looks for a network it knows. If there is none, you pick
one with the arrows and OK on the TV remote.

| Looking for a network | Choosing one |
|---|---|
| ![Splash screen: Looking for a network](docs/screenshots/splash.png) | ![WiFi picker listing networks with signal bars and padlocks](docs/screenshots/wifi.png) |

A new network with a password is set up from your phone. The box starts its own
hotspot and the TV shows two QR codes: the first joins the hotspot, the second
opens a page where you type the password. This also starts by itself after 60
seconds with no network and nothing pressed, so a TV remote is not required.

![Phone setup screen with two QR codes, the hotspot password and a pairing code](docs/screenshots/pairing.png)

### Reaching home

The status screen shows each step as it comes up. Once all four are green, the
box opens Jellyfin. If one is stuck for 60 seconds, the TV says which, and OK
tries again.

| Connecting | Something is wrong |
|---|---|
| ![Status screen: WiFi and Tailscale up, home node and Jellyfin still down](docs/screenshots/status.png) | ![Error screen: Can't reach home, step: home node offline](docs/screenshots/error.png) |

| All green | Jellyfin |
|---|---|
| ![Launching Jellyfin](docs/screenshots/ready.png) | ![Jellyfin's login page, fullscreen](docs/screenshots/kiosk.png) |

Your Jellyfin login is kept across restarts. **Home** on the TV remote brings
the status screen back as a menu, to change network or server. Some TVs keep
that key for themselves; you can
[choose another](docs/usage.md#getting-back-to-the-piellybox-menu-from-jellyfin).

### Hotel and café WiFi

When a network wants you to sign in on a web page first, the box says so. Open
the page on the TV and fill it in with the phone remote.

| The network needs sign-in | Its page, on the TV |
|---|---|
| ![This WiFi needs sign-in, with three choices and a QR code for the phone remote](docs/screenshots/portal-detected.png) | ![A simulated hotel sign-in page](docs/screenshots/portal-page.png) |

While the page is open, the phone has a *Back to PiellyBox* button to leave it.
After you sign in, the box notices and carries on by itself.

| On the phone | After signing in |
|---|---|
| <img src="docs/screenshots/portal-remote.png" alt="Phone remote with the Back to PiellyBox bar" width="260"> | ![Status screen, continuing to Tailscale and Jellyfin](docs/screenshots/portal-cleared.png) |

### Your phone as a remote

Open `http://<pi-address>:8080/remote` on the same network, or scan the QR code
under *Pair a phone* on the TV. A phone pairs once, with a code the TV shows.
It then works as a touchpad and keyboard, or as arrow keys.

| Touchpad and typing | Arrow keys |
|---|---|
| <img src="docs/screenshots/remote.png" alt="Phone remote with touchpad and text field" width="260"> | <img src="docs/screenshots/remote-dpad.png" alt="Phone remote with arrow keys, OK, Back and Home" width="260"> |

For the arrow keys, set Jellyfin's *Display mode* to **TV**.

## Project status

It works on a real Raspberry Pi 4: install, WiFi setup from an Android phone,
Jellyfin over Tailscale, sound, the phone remote, and the remotes of two TVs.
The first release is
[v0.1.0](https://github.com/arcturus/piellybox/releases/tag/v0.1.0). Before you
rely on it:

- **No encryption.** The box only obeys paired phones, but it talks to them over
  plain HTTP, so someone able to watch the WiFi traffic, as on an open hotel
  network, could copy a phone's access. See [`SECURITY.md`](SECURITY.md).
- **Not yet tried on real hardware:** real hotel sign-in pages, iPhones, installing
  without a checkout, the SD card image, and other Pi models.
- **Not supported:** WiFi that needs a user name as well as a password
  (802.1X), and networks that block VPNs.

[docs/status.md](docs/status.md) lists what has been tested and the known
limits. If you try something that isn't there, please
[open an issue](https://github.com/arcturus/piellybox/issues) and say how it
went.

## Documentation

- [Usage guide](docs/usage.md): setup, settings, everyday use, troubleshooting
- [Status and limits](docs/status.md): what has been tested, what is missing
- [HDMI-CEC notes](hw/cec.md): which TV remote keys work, and how to check yours
- [Architecture](docs/architecture.md): how it is built, and every setting
- [Development](docs/development.md): running it without a Pi, tests, repository
  layout

## Contributing

You don't need a Pi to work on it: the app runs on Linux and macOS with
simulated WiFi and Tailscale (Python 3.11 or newer).

```bash
python3 -m venv .venv-dev
.venv-dev/bin/pip install -r src/control_app/requirements-dev.txt
.venv-dev/bin/python -m pytest tests -q   # the tests
bash dev/dev.sh run                       # the app, until you press Ctrl+C
```

With the app running, the TV screen is at <http://127.0.0.1:8080> and the phone
remote at <http://127.0.0.1:8080/remote>.

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for issues and pull requests, and
[`SECURITY.md`](SECURITY.md) to report a security problem privately.

## License

[GPL-3.0-or-later](LICENSE). Copyright © 2026 Francisco Jordano and
contributors.

PiellyBox is an independent project, not affiliated with, endorsed by or
sponsored by the Jellyfin project or Raspberry Pi Ltd. Raspberry Pi is a
trademark of Raspberry Pi Ltd.
