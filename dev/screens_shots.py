#!/usr/bin/env python3
"""Capture the main TV screens (and the phone's D-pad) for docs/screenshots/
from the dev environment — no Pi, no TV.

It starts the dev control app (fake WiFi/Tailscale) and a headless Chromium
standing in for the kiosk, then walks the real flow:

  1. no known network: the picker                     -> wifi.png
  2. a secured network picked: phone setup            -> pairing.png
  3. an open network joined, Tailscale up, the home
     node offline: the status screen                  -> status.png
     the phone remote's D-pad                         -> remote-dpad.png (phone)
  4. 60 s later the box gives up waiting              -> error.png

    dev/dev.sh screens-shots           # or: python dev/screens_shots.py [outdir]

Takes about a minute and a half (step 4 is the app's real 60 s).
Diagnostics is a browser dialog, which cannot be captured this way. Needs the
same as dev/return_shots.py. The hotspot passphrase shown is a made-up one.
"""
import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "dev"))

from portal_shots import PHONE_SIZE, TV_SIZE, Kiosk, find_chrome, headless, wait_for  # noqa: E402

APP_PORT = int(os.environ.get("SHOTS_APP_PORT", "8080"))   # shown on the setup screen
CDP_PORT = int(os.environ.get("SHOTS_CDP_PORT", "9341"))
PHONE_CDP_PORT = int(os.environ.get("SHOTS_PHONE_CDP_PORT", "9342"))
BASE = f"http://127.0.0.1:{APP_PORT}"
OPEN_SSID, SECURED_SSID = "CoffeeShop_Guest", "BT-8F3A"    # in the dev shim's scan


def state() -> dict:
    with urllib.request.urlopen(BASE + "/api/state", timeout=5) as r:
        return json.loads(r.read())


async def size(tab: Kiosk, wh: tuple[int, int]) -> None:
    await tab.call("Emulation.setDeviceMetricsOverride", width=wh[0], height=wh[1],
                   deviceScaleFactor=1, mobile=False)


async def dpad_shot(chrome: str, tmp: Path, path: Path) -> None:
    proc = subprocess.Popen(
        [chrome, *headless(chrome), "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
         f"--remote-debugging-port={PHONE_CDP_PORT}", f"--user-data-dir={tmp}/phone-profile",
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        phone = Kiosk(PHONE_CDP_PORT)
        await phone.connect()
        await size(phone, PHONE_SIZE)
        await phone.call("Page.navigate", url=f"{BASE}/remote")
        await phone.wait_js("the live remote", "conn.classList.contains('ok')")
        await phone.js("setDpad(true); true")
        await asyncio.sleep(3.5)            # a state poll, so the bars are right
        await phone.shot(path)
        await phone.ws.close()
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=5)


async def run(out: Path, chrome: str, tmp: Path) -> None:
    tv = Kiosk(CDP_PORT)
    await tv.connect()
    await size(tv, TV_SIZE)
    await tv.call("Page.reload")

    await tv.wait_js("the WiFi picker",
                     "!!document.querySelector('#wifi.active') && nets.length>0")
    await asyncio.sleep(1.5)
    await tv.shot(out / "wifi.png")

    await tv.js(f"wsSend({{type:'connect', ssid:{json.dumps(SECURED_SSID)}}})")
    await tv.wait_js("the phone setup screen", "!!state.ap_on")
    await asyncio.sleep(2.5)                # the QR codes and the code load
    await tv.shot(out / "pairing.png")
    await tv.js("goHome(); true")           # as Back on the TV remote
    await tv.wait_js("the WiFi picker again",
                     "!state.ap_on && !!document.querySelector('#wifi.active')")

    await tv.js(f"wsSend({{type:'connect', ssid:{json.dumps(OPEN_SSID)}}})")
    await tv.wait_js("the status screen with Tailscale up",
                     "!!document.querySelector('#status.active') && !!state.ts_up && !!state.ts_ip")
    await asyncio.sleep(1.5)
    await tv.shot(out / "status.png")
    await dpad_shot(chrome, tmp, out / "remote-dpad.png")

    await tv.wait_js("the error screen", "!!document.querySelector('#error.active')", timeout=90)
    await asyncio.sleep(1.0)
    await tv.shot(out / "error.png")


def main() -> None:
    out = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "docs/screenshots"
    out.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome()
    procs: list[subprocess.Popen] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
        tmp = Path(tmpname)
        (tmp / "config").mkdir()
        (tmp / "config/config.yaml").write_text(
            "jellyfin_url: http://jellyfin.example:8096\n"
            "tailscale:\n  home_node: jellyfin\n"
            "setup_ap:\n  passphrase: k7wq-3hzp-c9ma\n")
        env = dict(os.environ, PIELLYBOX_CONFIG_DIR=str(tmp / "config"),
                   PIELLYBOX_PORT=str(APP_PORT), PIELLYBOX_CDP_PORT=str(CDP_PORT),
                   PIELLYBOX_NO_AUTOCONNECT="1", PIELLYBOX_FAKE_PORTAL="",
                   PIELLYBOX_FAKE_LAN_IP="192.0.2.10",   # not this machine's LAN address
                   FAKE_WIFI_CONNECT_S="1", FAKE_TS_UP_S="2", FAKE_HOME_ONLINE_S="9999")
        try:
            log = open(tmp / "app.log", "w")
            procs.append(subprocess.Popen(
                [sys.executable, str(ROOT / "dev/run_dev.py")], env=env,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True))
            wait_for("the dev control app", lambda: state()["state"])
            procs.append(subprocess.Popen(
                [chrome, *headless(chrome), "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                 f"--remote-debugging-port={CDP_PORT}", f"--user-data-dir={tmp}/kiosk-profile",
                 BASE + "/"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
            asyncio.run(run(out, chrome, tmp))
        except SystemExit:
            sys.stderr.write((tmp / "app.log").read_text()[-3000:])
            raise
        finally:
            for p in reversed(procs):
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            for p in procs:
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)


if __name__ == "__main__":
    main()
