"""Simulated captive portal for the dev harness (never installed on the Pi).

Mounted on the dev control app by dev/run_dev.py:

  GET  /dev/portal          the "hotel WiFi" sign-in page
  POST /dev/portal/accept   submit the form -> the fake network opens up
  POST /dev/portal/expire   the session runs out -> behind the portal again

Which networks are behind the portal is PIELLYBOX_FAKE_PORTAL (see shim.py).
"""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

import shim

_STYLE = """
<style>
  *{box-sizing:border-box}
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
    background:linear-gradient(160deg,#eef3f8,#d9e4ef);color:#1c2733;
    font-family:Georgia,'Times New Roman',serif}
  .card{background:#fff;width:min(90vw,104vh);padding:5vh 5vw;border-radius:1.4vh;
    box-shadow:0 2vh 6vh rgba(20,40,70,.18);border-top:1vh solid #1f4e79}
  .brand{letter-spacing:.3em;font-size:2.2vh;color:#1f4e79;text-transform:uppercase}
  h1{font-size:5vh;margin:1.5vh 0 1vh;font-weight:normal}
  p{font-size:2.6vh;color:#4a5a6a;margin:0 0 3vh;font-family:system-ui,sans-serif}
  label{display:block;font:2.4vh system-ui,sans-serif;color:#4a5a6a;margin-bottom:1vh}
  input[type=text]{width:100%;font:3vh system-ui,sans-serif;padding:1.6vh 1.4vw;
    border:.25vh solid #b8c6d4;border-radius:.8vh;margin-bottom:3vh}
  input[type=text]:focus{outline:none;border-color:#1f4e79}
  .terms{display:flex;align-items:center;gap:1.2vw;margin-bottom:4vh}
  .terms input{width:3.4vh;height:3.4vh}
  .terms label{margin:0}
  button{font:600 3vh system-ui,sans-serif;color:#fff;background:#1f4e79;border:0;
    border-radius:.8vh;padding:1.8vh 4vw;cursor:pointer}
  .err{color:#b3261e;font:2.4vh system-ui,sans-serif;margin-bottom:2vh}
  .ok{color:#1b7f4b}
  .fine{font-size:2vh;color:#8494a4;margin-top:3vh}
</style>
"""

_PAGE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Grand Hotel — Guest WiFi</title>%(style)s</head><body>
<form class=card method=post action=/dev/portal/accept>
  <div class=brand>Grand Hotel</div>
  <h1>Welcome to Guest WiFi</h1>
  <p>Please sign in to use the internet.</p>
  %(error)s
  <label for=room>Room number or last name</label>
  <input type=text id=room name=room autocomplete=off value="%(room)s">
  <div class=terms>
    <input type=checkbox id=terms name=terms value=yes>
    <label for=terms>I accept the terms of use</label>
  </div>
  <button type=submit id=go>Connect</button>
  <div class=fine>Simulated captive portal — PiellyBox dev environment</div>
</form></body></html>"""

_DONE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<title>Grand Hotel — Connected</title>%(style)s</head><body>
<div class=card>
  <div class=brand>Grand Hotel</div>
  <h1 class=ok>You are connected</h1>
  <p>Enjoy your stay.</p>
  <div class=fine>Simulated captive portal — PiellyBox dev environment</div>
</div></body></html>"""


def _page(error: str = "", room: str = "") -> str:
    import html

    err = f'<div class=err>{html.escape(error)}</div>' if error else ""
    return _PAGE % {"style": _STYLE, "error": err, "room": html.escape(room, quote=True)}


def mount(app: FastAPI) -> None:
    @app.get("/dev/portal", response_class=HTMLResponse)
    async def portal_page() -> str:
        if not shim.portal_pending():
            return _DONE % {"style": _STYLE}
        return _page()

    @app.post("/dev/portal/accept", response_class=HTMLResponse)
    async def portal_accept(request: Request) -> str:
        # urlencoded form parsed by hand: python-multipart is not a dependency
        from urllib.parse import parse_qs

        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        room = (form.get("room") or [""])[0].strip()
        if not room:
            return _page("Please enter your room number or last name.")
        if (form.get("terms") or [""])[0] != "yes":
            return _page("Please accept the terms of use.", room)
        shim.portal_accept()
        return _DONE % {"style": _STYLE}

    @app.post("/dev/portal/expire")
    async def portal_expire() -> JSONResponse:
        shim.portal_expire()
        return JSONResponse({"ok": True, "pending": shim.portal_pending()})
