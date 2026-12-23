#!/usr/bin/env python3
"""Capture the phone remote and paired-phones screenshots in docs/screenshots/ (epic #1) from
the dev environment: no Pi, no TV, no real phone.

It starts the dev control app (fake WiFi/Tailscale) and two headless
Chromium instances, one standing in for the kiosk and one for a phone, then
walks the real flow:

  1. the TV page picks an open network; with no Jellyfin to reach, the box
     stays on its status screen
  2. two phones pair over the API with the code the TV page fetches (one
     with a Pixel's User-Agent, one with an iPhone's)
  3. the phone browser (opened at `piellybox.local`, mapped to 127.0.0.1, so it
     is not the TV's page) types the TV's code and a name and pairs
                                           -> remote.png        (phone)
     then opens *Phones*                   -> phones-remote.png (phone)
  4. the TV page opens *Paired phones*     -> phones-tv.png     (TV)

    dev/dev.sh phones-shots            # or: python dev/phones_shots.py [outdir]

Needs the dev venv and a Chromium (see dev/return_shots.py).
"""
from __future__ import annotations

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

from portal_shots import PHONE_SIZE, TV_SIZE, Kiosk, find_chrome, wait_for  # noqa: E402
from return_shots import headless, viewport  # noqa: E402

APP_PORT = int(os.environ.get("SHOTS_APP_PORT", "8098"))
CDP_PORT = int(os.environ.get("SHOTS_CDP_PORT", "9339"))
PHONE_CDP_PORT = int(os.environ.get("SHOTS_PHONE_CDP_PORT", "9340"))
BASE = f"http://127.0.0.1:{APP_PORT}"
SSID = "CoffeeShop_Guest"           # an open network in the dev shim's scan
PIXEL = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36")
IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")


def state() -> dict:
    with urllib.request.urlopen(BASE + "/api/state", timeout=5) as r:
        return json.loads(r.read())


async def tv_code(kiosk: Kiosk) -> str:
    """The code on the TV, fetched by the TV's own page (kiosk only)."""
    res = await kiosk.call("Runtime.evaluate", returnByValue=True, awaitPromise=True,
                           expression="fetch('/api/auth/code').then(r=>r.json()).then(j=>j.code)")
    return res["result"]["value"]


def pair(code: str, ua: str, name: str = "") -> None:
    """A phone pairs: POST /api/auth/pair with the code, as remote.html does."""
    host = f"piellybox.local:{APP_PORT}"
    req = urllib.request.Request(
        BASE + "/api/auth/pair", method="POST",
        data=json.dumps({"code": code, "name": name}).encode(),
        headers={"Content-Type": "application/json", "Host": host,
                 "Origin": "http://" + host, "User-Agent": ua})
    urllib.request.urlopen(req, timeout=5).read()


async def run(out: Path, chrome: str, tmp: Path) -> None:
    kiosk = Kiosk(CDP_PORT)
    await kiosk.connect()
    await viewport(kiosk, TV_SIZE)
    await kiosk.call("Page.reload")
    await kiosk.wait_js("the WiFi picker", "!!document.querySelector('#wifi.active')")
    await kiosk.js(f"wsSend({{type:'connect', ssid:{json.dumps(SSID)}}})")
    await kiosk.wait_js("the status screen", "!!document.querySelector('#status.active')",
                        timeout=60)

    pair(await tv_code(kiosk), PIXEL)
    pair(await tv_code(kiosk), IPHONE, "Kitchen iPad")

    phone_chrome = subprocess.Popen(
        [chrome, *headless(chrome), "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
         "--host-resolver-rules=MAP piellybox.local 127.0.0.1",
         f"--remote-debugging-port={PHONE_CDP_PORT}", f"--user-data-dir={tmp}/phone-profile",
         f"--window-size={PHONE_SIZE[0]},{PHONE_SIZE[1]}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        phone = Kiosk(PHONE_CDP_PORT)
        await phone.connect()
        await viewport(phone, PHONE_SIZE)
        await phone.call("Page.navigate", url=f"http://piellybox.local:{APP_PORT}/remote")
        await phone.wait_js("the pairing form", "pairbox.classList.contains('open')")
        code = await tv_code(kiosk)
        await phone.js(f"paircode.value={json.dumps(code)};"
                       "document.getElementById('pairname').value='Living room phone';"
                       "pairform.requestSubmit(); true")
        await phone.wait_js("the live remote", "conn.classList.contains('ok')")
        await asyncio.sleep(1.0)
        await phone.shot(out / "remote.png")
        await phone.js("document.getElementById('phones').click(); true")
        await phone.wait_js("the phone list", "phonelist.querySelectorAll('.phone').length===3")
        await asyncio.sleep(1.0)
        await phone.shot(out / "phones-remote.png")
        await phone.ws.close()
    finally:
        os.killpg(phone_chrome.pid, signal.SIGTERM)
        phone_chrome.wait(timeout=5)

    await kiosk.js("document.querySelector('[data-act=phones]').click(); true")
    await kiosk.wait_js("the TV's phone list",
                        "document.querySelectorAll('#phonerows .btn').length===5")
    await kiosk.js("phonesMove(1); true")     # as ↓ on the TV remote
    await asyncio.sleep(1.0)
    await kiosk.shot(out / "phones-tv.png")


def main() -> None:
    out = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "docs/screenshots"
    out.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome()
    procs: list[subprocess.Popen] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
        tmp = Path(tmpname)
        (tmp / "config").mkdir()
        # a Jellyfin nobody answers for: the box stays on its status screen
        (tmp / "config/config.yaml").write_text("jellyfin_url: http://192.0.2.1:8096\n")
        env = dict(os.environ, PIELLYBOX_CONFIG_DIR=str(tmp / "config"),
                   PIELLYBOX_PORT=str(APP_PORT), PIELLYBOX_CDP_PORT=str(CDP_PORT),
                   PIELLYBOX_NO_AUTOCONNECT="1", PIELLYBOX_FAKE_PORTAL="",
                   FAKE_WIFI_CONNECT_S="1", FAKE_TS_UP_S="2", FAKE_HOME_ONLINE_S="3")
        try:
            log = open(tmp / "app.log", "w")
            procs.append(subprocess.Popen(
                [sys.executable, str(ROOT / "dev/run_dev.py")], env=env,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True))
            wait_for("the dev control app", lambda: state()["state"])
            procs.append(subprocess.Popen(
                [chrome, *headless(chrome), "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                 f"--remote-debugging-port={CDP_PORT}", f"--user-data-dir={tmp}/kiosk-profile",
                 f"--window-size={TV_SIZE[0]},{TV_SIZE[1]}", BASE + "/"],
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
