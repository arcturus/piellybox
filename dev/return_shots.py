#!/usr/bin/env python3
"""Capture the "back from Jellyfin" screenshots in docs/screenshots/ (epic #2)
from the dev environment — no Pi, no TV, no real Jellyfin.

It starts the dev control app (fake WiFi/Tailscale, the fake cec-client fed
from a FIFO), a tiny stand-in for Jellyfin (a page plus GET /health) and a
headless Chromium standing in for the kiosk, then walks the real flow:

  1. the TV page picks an open network; the box reaches `ready` and the
     page hands off to the Jellyfin stand-in, as after a boot
     what the phone remote shows now       -> remote-menu.png  (phone)
  2. the TV remote's Home key (CEC Root Menu through the fake cec-client
     and the real input bridge) opens the
     PiellyBox menu over Jellyfin           -> menu.png         (TV)
  3. Home again: back to Jellyfin; then the stand-in's /health starts
     failing (the home server is "off"); after kiosk.auto_return seconds
     the box brings its own screen back   -> auto-return.png  (TV)

    dev/dev.sh return-shots            # or: python dev/return_shots.py [outdir]

The stand-in is reached the way a pinned server is on the Pi: jellyfin_url
names a host nobody resolves and jellyfin_address (config.yaml) maps it to
127.0.0.1, for the /health check and, through --host-resolver-rules, for
Chromium. The phone page is opened from 127.0.0.1, which the access rule
(epic #1) counts as the box's own page: no pairing step is needed, and
require_pairing stays at its default (on).

Needs the dev venv (fastapi, uvicorn, websockets) and a Chromium headless
shell (Playwright's is found automatically; or set CHROME=/path — a full
Chrome or Chromium works too, it is started with --headless).
"""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "dev"))
sys.path.insert(0, str(ROOT / "src/control_app"))

from portal_shots import PHONE_SIZE, TV_SIZE, Kiosk, find_chrome, wait_for  # noqa: E402
import jellyfin  # noqa: E402

APP_PORT = int(os.environ.get("SHOTS_APP_PORT", "8097"))
CDP_PORT = int(os.environ.get("SHOTS_CDP_PORT", "9337"))
PHONE_CDP_PORT = int(os.environ.get("SHOTS_PHONE_CDP_PORT", "9338"))
JF_PORT = int(os.environ.get("SHOTS_JF_PORT", "8197"))
BASE = f"http://127.0.0.1:{APP_PORT}"
SSID = "CoffeeShop_Guest"           # an open network in the dev shim's scan
JF_URL = f"http://jellyfin.example:{JF_PORT}"
AUTO_RETURN_S = 15                  # kiosk.auto_return, the default


def state() -> dict:
    # a local program (no browser headers) may read the state, as the
    # watchdog does
    with urllib.request.urlopen(BASE + "/api/state", timeout=5) as r:
        return json.loads(r.read())


class StandIn(http.server.BaseHTTPRequestHandler):
    """Jellyfin stand-in: a plain page, and /health while `healthy`."""

    healthy = True

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/health"):
            code, body = (200, b"Healthy") if StandIn.healthy else (503, b"Unhealthy")
            ctype = "text/plain"
        else:
            code, ctype = 200, "text/html; charset=utf-8"
            body = (b"<!doctype html><title>Jellyfin stand-in</title>"
                    b"<body style='background:#101010;color:#ccc;font:5vh sans-serif;"
                    b"display:flex;align-items:center;justify-content:center;height:90vh'>"
                    b"Jellyfin (dev stand-in)</body>")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def headless(chrome: str) -> list[str]:
    """A full Chrome/Chromium (e.g. CHROME=/Applications/Google Chrome.app/...)
    needs --headless; the headless shell is headless already."""
    return [] if "headless-shell" in Path(chrome).name else ["--headless=new"]


async def viewport(tab: Kiosk, size: tuple[int, int]) -> None:
    """Exactly this page size: a full Chrome's window has a minimum width and
    its own frame, so --window-size alone does not give it."""
    await tab.call("Emulation.setDeviceMetricsOverride", width=size[0], height=size[1],
                   deviceScaleFactor=1, mobile=False)


def press(fifo: Path, key: str) -> None:
    """One TV-remote key through the fake cec-client (dev/cec-emitter.sh)."""
    with open(fifo, "w") as f:
        f.write(key + "\n")


ON_JELLYFIN = f"location.port==='{JF_PORT}'"
ON_MENU = ("location.port==='%d' && !!document.querySelector('#status.active')"
           " && !document.querySelector('#btn-jf').classList.contains('hide')" % APP_PORT)


async def run(out: Path, chrome: str, tmp: Path, fifo: Path) -> None:
    kiosk = Kiosk(CDP_PORT)
    await kiosk.connect()
    await viewport(kiosk, TV_SIZE)
    await kiosk.call("Page.reload")
    await kiosk.wait_js("the TV page", "document.readyState==='complete' && !!document.querySelector('#app')")

    # 1. pick the network on the TV page itself (its own WebSocket)
    await kiosk.wait_js("the WiFi picker", "!!document.querySelector('#wifi.active')")
    await kiosk.js(f"wsSend({{type:'connect', ssid:{json.dumps(SSID)}}})")
    wait_for("the ready state", lambda: state()["state"] == "ready", timeout=60)
    await kiosk.wait_js("the hand-off to Jellyfin", ON_JELLYFIN)

    # the phone remote, in a browser of its own, while Jellyfin is on the TV
    phone_chrome = subprocess.Popen(
        [chrome, *headless(chrome), "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
         f"--remote-debugging-port={PHONE_CDP_PORT}", f"--user-data-dir={tmp}/phone-profile",
         f"--window-size={PHONE_SIZE[0]},{PHONE_SIZE[1]}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        phone = Kiosk(PHONE_CDP_PORT)
        await phone.connect()
        await viewport(phone, PHONE_SIZE)
        await phone.call("Page.navigate", url=f"{BASE}/remote")
        await phone.wait_js("the remote's TV button",
                            "document.querySelector('#conn').classList.contains('ok')"
                            " && document.querySelector('#tvbar').classList.contains('show')")
        await asyncio.sleep(1.0)
        await phone.shot(out / "remote-menu.png")
        await phone.ws.close()
    finally:
        os.killpg(phone_chrome.pid, signal.SIGTERM)
        phone_chrome.wait(timeout=5)

    # 2. Home on the TV remote: the PiellyBox menu over Jellyfin
    press(fifo, "home")
    await kiosk.wait_js("the PiellyBox menu", ON_MENU)
    wait_for("menu_open in the state", lambda: state().get("menu_open"))
    await asyncio.sleep(1.5)  # fonts, dots
    await kiosk.shot(out / "menu.png")

    # 3. Home again goes back to Jellyfin; then the home server goes away
    press(fifo, "home")
    await kiosk.wait_js("the way back to Jellyfin", ON_JELLYFIN)
    StandIn.healthy = False
    wait_for("the box to leave ready", lambda: state()["state"] != "ready", timeout=20)
    await kiosk.wait_js("the auto-return", f"location.port==='{APP_PORT}' && !!document.querySelector('.screen.active')",
                        timeout=AUTO_RETURN_S + 15)
    await asyncio.sleep(1.5)
    await kiosk.shot(out / "auto-return.png")


def main() -> None:
    out = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "docs/screenshots"
    out.mkdir(parents=True, exist_ok=True)
    chrome = find_chrome()
    procs: list[subprocess.Popen] = []
    jf = http.server.ThreadingHTTPServer(("127.0.0.1", JF_PORT), StandIn)
    threading.Thread(target=jf.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpname:
        tmp = Path(tmpname)
        (tmp / "config").mkdir()
        (tmp / "config/config.yaml").write_text(
            f"jellyfin_url: {JF_URL}\n"
            "jellyfin_address: 127.0.0.1\n"
            f"kiosk:\n  return_key: home\n  auto_return: {AUTO_RETURN_S}\n")
        fifo = tmp / "cec-in"
        os.mkfifo(fifo)
        env = dict(
            os.environ,
            PIELLYBOX_CONFIG_DIR=str(tmp / "config"),
            PIELLYBOX_PORT=str(APP_PORT),
            PIELLYBOX_CDP_PORT=str(CDP_PORT),
            PIELLYBOX_NO_AUTOCONNECT="1",
            PIELLYBOX_FAKE_LAN_IP="192.0.2.10",   # not this machine's LAN address
            PIELLYBOX_FAKE_PORTAL="",
            PIELLYBOX_CEC_CMD=str(ROOT / "dev/cec-emitter.sh"),
            PIELLYBOX_CEC_FIFO=str(fifo),
            FAKE_WIFI_CONNECT_S="1",
            FAKE_TS_UP_S="2",
            FAKE_HOME_ONLINE_S="3",
        )
        try:
            log = open(tmp / "app.log", "w")
            procs.append(subprocess.Popen(
                [sys.executable, str(ROOT / "dev/run_dev.py")], env=env,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True))
            wait_for("the dev control app", lambda: state()["state"])
            procs.append(subprocess.Popen(
                [chrome, *headless(chrome), "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
                 f"--host-resolver-rules={jellyfin.host_resolver_rule(JF_URL, '127.0.0.1')}",
                 f"--remote-debugging-port={CDP_PORT}", f"--user-data-dir={tmp}/kiosk-profile",
                 f"--window-size={TV_SIZE[0]},{TV_SIZE[1]}", BASE + "/"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True))
            asyncio.run(run(out, chrome, tmp, fifo))
        except SystemExit:
            sys.stderr.write((tmp / "app.log").read_text()[-3000:])
            raise
        finally:
            jf.shutdown()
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
