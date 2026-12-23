#!/usr/bin/env python3
"""Capture the captive-portal screenshots in docs/screenshots/ from the dev
environment — no Pi, no real hotel network.

It starts the dev control app (fake WiFi/Tailscale, simulated portal) and a
headless Chromium standing in for the kiosk, then walks the real flow:

  1. pick the portal network            -> portal-detected.png  (TV)
  2. open the sign-in page on the TV,
     fill it in THROUGH the phone-remote
     channel (/ws-remote: click + type) -> portal-page.png      (TV)
     what the phone shows meanwhile     -> portal-remote.png    (phone)
  3. submit; the box notices the
     network opened up and comes back   -> portal-cleared.png   (TV)

    dev/dev.sh portal-shots            # or: python dev/portal_shots.py [outdir]

Needs the dev venv (fastapi, uvicorn, websockets) and a Chromium headless
shell (Playwright's is found automatically; or set CHROME=/path, a full Chrome works too).
"""
from __future__ import annotations

import asyncio
import base64
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parent.parent
APP_PORT = int(os.environ.get("SHOTS_APP_PORT", "8095"))
CDP_PORT = int(os.environ.get("SHOTS_CDP_PORT", "9335"))
PHONE_CDP_PORT = int(os.environ.get("SHOTS_PHONE_CDP_PORT", "9336"))
BASE = f"http://127.0.0.1:{APP_PORT}"
TV_SIZE = (1024, 768)      # same as the other captures in docs/screenshots
PHONE_SIZE = (390, 780)
SSID = "Hotel_Guest"


def find_chrome() -> str:
    env = os.environ.get("CHROME")
    if env:
        return env
    cache = Path.home() / ".cache/ms-playwright"
    hits = sorted(
        glob.glob(str(cache / "chromium_headless_shell-*/chrome-*/chrome-headless-shell")),
        key=lambda p: int(re.search(r"-(\d+)/", p).group(1)),
    )
    if hits:
        return hits[-1]
    for name in ("chrome-headless-shell", "chromium", "chromium-browser", "google-chrome"):
        path = shutil.which(name)
        if path:
            return path
    sys.exit("no Chromium found — install one or set CHROME=/path/to/chrome-headless-shell")


def headless(chrome: str) -> list[str]:
    """A full Chrome or Chromium needs --headless; the headless shell already is."""
    return [] if "headless-shell" in Path(chrome).name else ["--headless=new"]


def http(path: str, data: bytes | None = None, method: str | None = None):
    req = urllib.request.Request(BASE + path, data=data, method=method or ("POST" if data is not None else "GET"))
    with urllib.request.urlopen(req, timeout=5) as r:
        body = r.read()
    try:
        return json.loads(body)
    except ValueError:
        return body


def wait_for(what: str, pred, timeout: float = 30.0, step: float = 0.3):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = pred()
            if last:
                return last
        except Exception as e:  # noqa: BLE001 - still starting up
            last = e
        time.sleep(step)
    sys.exit(f"timed out waiting for {what} (last: {last!r})")


def state() -> dict:
    return http("/api/state")


class Kiosk:
    """Minimal DevTools client for the stand-in kiosk tab."""

    def __init__(self, port: int):
        self.port = port
        self.ws = None
        self._id = 0

    async def connect(self) -> None:
        def target():
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=3) as r:
                for t in json.loads(r.read()):
                    if t.get("type") == "page":
                        return t["webSocketDebuggerUrl"]
        url = wait_for("the kiosk's DevTools port", target)
        self.ws = await websockets.connect(url, max_size=None)

    async def call(self, method: str, **params):
        self._id += 1
        rid = self._id
        await self.ws.send(json.dumps({"id": rid, "method": method, "params": params}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    async def js(self, expr: str):
        res = await self.call("Runtime.evaluate", expression=expr, returnByValue=True)
        return res.get("result", {}).get("value")

    async def wait_js(self, what: str, expr: str, timeout: float = 20.0):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if await self.js(expr):
                    return
            except Exception:  # noqa: BLE001 - mid-navigation
                pass
            await asyncio.sleep(0.3)
        sys.exit(f"timed out waiting for {what}")

    async def center(self, selector: str) -> tuple[float, float]:
        box = await self.js(
            f"(()=>{{const r=document.querySelector({selector!r}).getBoundingClientRect();"
            "return [r.left+r.width/2, r.top+r.height/2]})()"
        )
        return float(box[0]), float(box[1])

    async def shot(self, path: Path) -> None:
        res = await self.call("Page.captureScreenshot", format="png")
        path.write_bytes(base64.b64decode(res["data"]))
        print(f">> {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}")


async def phone_shot(chrome: str, tmp: Path, path: Path) -> None:
    """The phone remote in a browser of its own, laid out at exactly
    PHONE_SIZE. A full Chrome's window has a minimum width above 390 px, so
    --window-size alone would lay the page out wider and crop it; the
    device-metrics override sets the page size itself."""
    proc = subprocess.Popen(
        [chrome, *headless(chrome), "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
         f"--remote-debugging-port={PHONE_CDP_PORT}", f"--user-data-dir={tmp}/phone-profile",
         f"--window-size={PHONE_SIZE[0]},{PHONE_SIZE[1]}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        phone = Kiosk(PHONE_CDP_PORT)
        await phone.connect()
        await phone.call("Emulation.setDeviceMetricsOverride", width=PHONE_SIZE[0], height=PHONE_SIZE[1],
                         deviceScaleFactor=1, mobile=True)
        await phone.call("Page.navigate", url=f"{BASE}/remote")
        await phone.wait_js("the remote's Back to PiellyBox bar",
                            "document.querySelector('#conn').classList.contains('ok')"
                            " && document.querySelector('#statebar').style.display==='flex'"
                            " && document.querySelector('#pbtn').textContent==='Back to PiellyBox'")
        await asyncio.sleep(1.0)  # fonts
        await phone.shot(path)
        await phone.ws.close()
    finally:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=5)


async def remote_send(ws, msg: dict) -> dict:
    """One phone-remote message and its {ok, via} reply."""
    await ws.send(json.dumps(msg))
    return json.loads(await asyncio.wait_for(ws.recv(), 10))


async def run(out: Path, chrome: str, tmp: Path) -> None:
    kiosk = Kiosk(CDP_PORT)
    await kiosk.connect()
    # exactly TV_SIZE: a full Chrome's window has its own frame, so
    # --window-size alone gives a shorter page
    await kiosk.call("Emulation.setDeviceMetricsOverride", width=TV_SIZE[0], height=TV_SIZE[1],
                     deviceScaleFactor=1, mobile=False)
    await kiosk.wait_js("the TV page", "document.readyState==='complete' && !!document.querySelector('#app')")

    # 1. choose the portal network exactly as the TV page does
    async with websockets.connect(f"ws://127.0.0.1:{APP_PORT}/ws", origin=BASE) as tv:
        await tv.send(json.dumps({"type": "connect", "ssid": SSID}))
        wait_for("the portal state", lambda: state()["state"] == "portal")
    await kiosk.wait_js("the portal screen", "!!document.querySelector('#portal.active')")
    await asyncio.sleep(1.5)  # QR image + fonts
    await kiosk.shot(out / "portal-detected.png")

    # 2. the phone opens the sign-in page on the TV and fills it in
    async with websockets.connect(f"ws://127.0.0.1:{APP_PORT}/ws-remote", origin=BASE) as phone:
        r = await remote_send(phone, {"type": "portal", "action": "open"})
        if not r.get("ok"):
            sys.exit(f"the app could not open the sign-in page: {r}")
        await kiosk.wait_js("the sign-in page", "location.pathname==='/dev/portal' && !!document.querySelector('#room')")

        x, y = await kiosk.center("#room")
        await remote_send(phone, {"type": "click", "x": x, "y": y})
        for ch in "412":
            await remote_send(phone, {"type": "key", "key": "", "text": ch})
        tx, ty = await kiosk.center("#terms")
        await remote_send(phone, {"type": "click", "x": tx, "y": ty})
        await kiosk.wait_js("the form to be filled in",
                            "document.querySelector('#room').value==='412' && document.querySelector('#terms').checked")
        x, y = await kiosk.center("#go")
        # "move" is relative (a finger drag): from the checkbox to the button
        # (just off the label, so the pointer dot does not hide it)
        await remote_send(phone, {"type": "move", "x": x - tx + 62, "y": y - ty + 14})
        await asyncio.sleep(0.6)
        await kiosk.shot(out / "portal-page.png")

        # what the phone shows while the TV is on the sign-in page
        await phone_shot(chrome, tmp, out / "portal-remote.png")

        # 3. submit: the network opens up, the box brings its own UI back
        await remote_send(phone, {"type": "click", "x": x, "y": y})
    wait_for("the portal to clear", lambda: state()["state"] != "portal")
    await kiosk.wait_js("the PiellyBox UI to come back",
                        "location.pathname==='/' && !!document.querySelector('#status.active')")
    await asyncio.sleep(1.0)
    await kiosk.shot(out / "portal-cleared.png")


def main() -> None:
    out = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "docs/screenshots"
    out.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome()
    procs: list[subprocess.Popen] = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
        tmp = Path(tmpname)
        env = dict(
            os.environ,
            PIELLYBOX_CONFIG_DIR=str(tmp / "config"),
            PIELLYBOX_PORT=str(APP_PORT),
            PIELLYBOX_CDP_PORT=str(CDP_PORT),
            PIELLYBOX_NO_AUTOCONNECT="1",
            PIELLYBOX_FAKE_LAN_IP="192.0.2.10",   # not this machine's LAN address
            PIELLYBOX_FAKE_PORTAL=SSID,
            FAKE_WIFI_CONNECT_S="1",
            FAKE_TS_UP_S="3",
            FAKE_HOME_ONLINE_S="600",   # stay on the status screen for the last shot
        )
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
