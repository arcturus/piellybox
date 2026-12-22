# HDMI-CEC (Pi 4): the TV remote

The TV's own remote drives the Pi over the HDMI cable. No extra hardware.

## How a key press travels

1. The remote talks infrared to the **TV**.
2. With CEC enabled on the TV, the TV sends a CEC *User Control Pressed*
   message (opcode `0x44`) with a standard UI command code to the **active
   source** — the device whose input is on screen — and *User Control
   Released* (`0x45`) when the key is let go. The codes come from the HDMI-CEC
   spec, so they do not depend on the remote or the TV brand.
3. The Pi 4 has a CEC controller on **HDMI0** (`/dev/cec0`; HDMI1 is
   `/dev/cec1`). The control app runs `cec-client -t p -o PiellyBox -d 8`:
   a *playback device* called "PiellyBox" (what TVs forward remote keys to;
   libcec's default type is "recording device"), logging at level 8 =
   TRAFFIC, i.e. the raw frames.
4. Right after starting it, the app sends cec-client's `as` command (Active
   Source). TVs forward keys only to the active source, and registering does
   not make the box one: on a real TV the keys stopped after a reboot until
   the TV's input was switched away and back. **Side effect: when the box
   starts (or cec-client restarts) the TV switches to the box's input.**
5. `CECBackend.parse_line()` (`src/control_app/input_bridge.py`) turns the
   received frames into keys (`CEC_UI_COMMANDS`), and `xdotool` types them into
   the kiosk's X session, so Chromium sees ordinary keystrokes.

## Enable CEC on the TV

The setting has a brand name: Sony **BRAVIA Sync** (older: *Control for
HDMI*), Samsung **Anynet+ (HDMI-CEC)**, LG **SimpLink**, Panasonic **VIERA
Link**, Philips **EasyLink**. Use the Pi's **HDMI0** port (next to USB-C).

## config.txt (`/boot/firmware/config.txt`)

```
# PiellyBox: HDMI-CEC
cec_enable=1
hdmi_hotplug_bounce=200
```

`scripts/install.sh` appends these lines if `cec_enable=1` is not already
there. With the current KMS display driver CEC is provided by the kernel
(`/dev/cec0`) regardless; the lines are harmless.

## Watch the CEC traffic on the Pi

Only one program can hold the adapter, so stop the app first:

```bash
sudo systemctl stop piellybox-control
cec-client -t p -d 8 /dev/cec0     # wait for "waiting for input", type: as  ⏎
# press keys on the TV remote, then Ctrl+C
sudo systemctl start piellybox-control
```

A key press looks like this (TV = logical address 0, the box = 4):

```
TRAFFIC: [   27457]	>> 04:44:01      key pressed, code 01 = Up
TRAFFIC: [   27732]	>> 04:45         key released
```

`>>` is received, `<<` sent. To check the last step on its own, with Jellyfin
on screen: `sudo -u piellybox DISPLAY=:0 xdotool key Down`.

## Key mapping (CEC UI command code → key)

| Code | CEC name | Normalized | Injected (xdotool) |
|---|---|---|---|
| `00` | Select | select | Return |
| `01` `02` `03` `04` | Up, Down, Left, Right | up/down/left/right | Up/Down/Left/Right |
| `09` | Root Menu | home | Home |
| `0D` | Exit | back | Escape |
| `91` | Return (Samsung vendor code) | back | Escape |
| `2B` | Enter | enter | Return |
| `35` | Display Information | info | F1 |
| `44` `46` `45` | Play, Pause, Stop | play/pause/stop | XF86AudioPlay/Pause/Stop |
| `48` `49` | Rewind, Fast forward | rewind/fastforward | XF86AudioRewind/Forward |
| `4B` `4C` | Forward, Backward | next/previous | XF86AudioNext/Prev |
| `20`–`29` | Numbers 0–9 | 0–9 | 0–9 |

Other codes are ignored; add them to `CEC_UI_COMMANDS` as TVs turn out to
send them. Which keys a TV forwards varies: arrows and Select almost always;
Back, Home and the media keys depend on the brand, and some TVs keep keys
(often Home) for their own menus.

## Tested TVs

| TV | Arrows + Select frames | Back | Home | Media keys | Notes |
|---|---|---|---|---|---|
| Sony BRAVIA (software v8.587-1000-1.200-1; model number not recorded) | received (`01`–`04`, `00`); arrows and OK work in Jellyfin (TV display mode), also after a reboot | not seen in the first capture | not tested | not tested | keys reach the box only while it is the active source — the app's `as` at start covers that (the TV switches to the box when it boots) |

Please add a row for your TV (model, which keys arrive, anything odd).

## In Jellyfin

Set Jellyfin's **Display mode** to **TV** (user icon → Settings → Display).
In the default layout the arrow keys only scroll the page and nothing has
focus, so Left/Right and OK seem to do nothing.

## Caveats

- Fallbacks: the phone remote (`http://<pi-ip>:8080/remote`, D-pad under *✚
  Pad*) or any USB keyboard.
- With no network (so no phone remote either) and a TV that forwards no keys,
  the box starts its setup hotspot by itself after 60 s without input
  (`setup_ap.auto_start`), and a phone can set up the WiFi from there. Any CEC
  key that reaches the box restarts that countdown. Not yet verified on
  hardware.
- Back/Home do not return from Jellyfin to the PiellyBox screens (#2).
- The kiosk must run under X11 for `xdotool`; `piellybox-kiosk.service` starts
  a bare Xorg (`xinit`, display `:0`) with Chromium as its only client.
