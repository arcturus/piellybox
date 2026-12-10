# HDMI-CEC enablement (Pi 4)

The TV's own remote drives the Pi over the HDMI cable. No extra hardware.

## config.txt (`/boot/firmware/config.txt`)

```
# Enable CEC and give the Pi control of the display power/standby
hdmi_cec=1
cec_enable=1
# Let the Pi turn the TV off/on via CEC (optional, handy for "power down")
hdmi_hotplug_bounce=200
# Disable BT to save a little power on battery
dtoverlay=disable-bt
```

> Newer Raspberry Pi OS (bookworm+) uses `cec_enable=1` in config.txt. The old
> `hdmi_cec=` knob is legacy — keep both; the new one wins.

## Verify on the Pi

```bash
sudo apt install libcec6 cec-utils
cec-adapter -n 1        # should list your TV (Raspberry Pi as CEC device)
cec-client -s           # interactive: type 'power 1' etc.
```

While `cec-client` is running, press buttons on the **TV remote**. You'll see
lines like:

```
[<0.0>] Key pressed: 0x46 (up)
```

That's exactly what `CECBackend.parse_line()` maps — up/down/left/right/
select/back → Chromium keystrokes via xdotool (X11 kiosk).

## Button mapping (typical TV remote, CEC 0x4x block)

| CEC code | Meaning   | PiellyBox action          |
|----------|-----------|--------------------------|
| 0x46     | up        | list up                  |
| 0x47     | down      | list down                |
| 0x48     | right     | (reserved / next)        |
| 0x49     | left      | (reserved / prev)        |
| 0x4B     | select    | activate / enter         |
| 0x4A     | back/home | status screen / back     |

Some remotes send `play`/`pause` or numeric keys too — extend
`CEC_KEY_MAP` in `input_bridge.py` as you discover your TV's codes.

## Caveats
- CEC quality varies by TV brand; a few (older Samsung/LG) are flaky. Fallback:
  any USB keyboard, or the later WebRemote backend (the "second project").
- The kiosk must run under X11 for xdotool injection. Raspberry Pi OS desktop
  (not Lite) gives you that out of the box; Chromium --kiosk hides the rest.
