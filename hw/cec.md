# HDMI-CEC enablement (Pi 4)

The TV's own remote drives the Pi over the HDMI cable. No extra hardware.

## config.txt (`/boot/firmware/config.txt`)

```
# PiellyBox: HDMI-CEC
cec_enable=1
hdmi_hotplug_bounce=200
```

> `scripts/install.sh` appends exactly these two lines (plus the comment) if
> `cec_enable=1` is not already there; the first boot of a
> `scripts/build_image.sh` image runs that same installer. Nothing else in
> config.txt is touched.

## Verify on the Pi

```bash
sudo apt install cec-utils   # already installed by install.sh
cec-client -d 8              # what the control app runs; debug level shows key presses
```

(The control app, when running, already has its own `cec-client -d 8` open.)
While `cec-client` is running, press buttons on the **TV remote**. The app
expects lines like:

```
DEBUG:   [   12345]	key pressed: up (1)
```

`CECBackend.parse_line()` matches the key *name* in such lines and injects a
keystroke into the X11 kiosk via `xdotool`. **This mapping has not been
verified on real hardware yet** (nor has the rest of the Pi install path) —
check what your TV actually prints.

## Button mapping (by cec-client key name)

| cec-client key name   | Normalized | Injected key | PiellyBox action              |
|-----------------------|------------|--------------|-------------------------------|
| up                    | up         | Up           | list up                       |
| down                  | down       | Down         | list down                     |
| left / right          | left/right | Left / Right | (not used by the PiellyBox UI) |
| select, enter         | select/enter | Return     | activate / retry              |
| exit, return (samsung)| back       | Escape       | leave re-pick / cancel pairing |
| root menu             | home       | Home         | (not used by the PiellyBox UI) |
| display information   | info       | F1           | (not used by the PiellyBox UI) |

Other key names are ignored — extend `CEC_NAME_MAP` in `input_bridge.py` as
you discover what your TV's remote sends.

## Caveats
- CEC quality varies by TV brand. Fallback: any USB keyboard, or the phone
  remote at `http://<pi-ip>:8080/remote` (no authentication — same network only).
- Back/Home does not return from Jellyfin to the PiellyBox UI (not implemented;
  see "Future work / not implemented" in the [README](../README.md)).
- The kiosk must run under X11 for xdotool injection. No desktop is needed for
  that: on Raspberry Pi OS Lite, `piellybox-kiosk.service` starts a bare Xorg
  (`xinit`, display `:0`) with Chromium as its only client, and `install.sh`
  installs the X packages and `xdotool`.
