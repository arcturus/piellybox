"""Phone remote page (static/remote.html): typing with the phone's own
keyboard (issue #19).

Run (from the repo root):  python -m pytest tests -q

The browser tests drive the real page in headless Chrome over CDP: the page's
global `send` is replaced by a recorder, then the test types, composes (IME),
pastes and presses Backspace/Enter, and checks the WebSocket messages the page
would have sent. A second step replays those messages through the app's
CdpSink into a form in the same Chrome and checks what the "TV" field ends up
with. They are skipped when no Chrome/Chromium binary is found (set
PIELLYBOX_CHROME to point at one).
"""
import asyncio
import functools
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "control_app" / "static"
sys.path.insert(0, str(ROOT / "src" / "control_app"))

from pointer import CDP_KEYS, CdpSink


# -- the page itself ----------------------------------------------------------
def test_type_field_opens_the_phone_keyboard_without_autocorrect():
    html = (STATIC / "remote.html").read_text(encoding="utf-8")
    assert '<input id="typer" type="text"' in html
    for attr in ('autocomplete="off"', 'autocapitalize="none"',
                 'autocorrect="off"', 'spellcheck="false"', 'enterkeyhint="send"'):
        assert attr in html
    # the existing controls are still there
    for el in ('id="kbtn"', 'id="pbtn2"', 'id="pad"', 'id="dpad"'):
        assert el in html


# -- the app routes the page's key messages to the keyboard path --------------
@pytest.fixture
def app_mod(tmp_path, monkeypatch):
    import config as C
    import input_bridge
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr(input_bridge.CECBackend, "start", lambda self, inject: None)
    import app as mod
    calls = []

    async def akey(key, text="", pressed=True, mods=()):
        calls.append((key, text))
        return True
    monkeypatch.setattr(mod.pointer, "akey", akey)
    mod._akey_calls = calls
    return mod


@pytest.mark.parametrize("msg, expected", [
    ({"type": "key", "key": "a", "text": "a"}, ("a", "a")),
    ({"type": "key", "key": " ", "text": " "}, (" ", " ")),
    ({"type": "key", "key": "Unidentified", "text": "."}, ("Unidentified", ".")),
    ({"type": "key", "key": "Unidentified", "text": "é"}, ("Unidentified", "é")),
    ({"type": "key", "key": "Unidentified", "text": "😀"}, ("Unidentified", "😀")),
    ({"type": "key", "key": "Backspace"}, ("Backspace", "")),
    ({"type": "key", "key": "Enter"}, ("Enter", "")),
])
def test_typed_characters_reach_the_keyboard_path(app_mod, msg, expected):
    raw = json.dumps(msg)
    assert asyncio.run(app_mod._remote_event(json.loads(raw), raw)) is True
    assert app_mod._akey_calls == [expected]


# -- headless Chrome ------------------------------------------------------------
def _chrome() -> str | None:
    cands = [os.environ.get("PIELLYBOX_CHROME", ""),
             "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
             "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    cands += [shutil.which(n) or "" for n in
              ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")]
    return next((c for c in cands if c and os.path.exists(c)), None)


CHROME = _chrome()
needs_chrome = pytest.mark.skipif(CHROME is None, reason="no Chrome/Chromium binary")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def browser():
    """(page url of remote.html, CDP port) with the static dir on a local server."""
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    handler = functools.partial(Quiet, directory=str(STATIC))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = _free_port()
    profile = tempfile.mkdtemp(prefix="piellybox-chrome-")
    url = f"http://127.0.0.1:{httpd.server_address[1]}/remote.html"
    args = [CHROME, "--headless=new", f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            "--window-size=400,800", "about:blank"]
    if sys.platform.startswith("linux"):
        # CI containers often can't set up Chrome's sandbox; it only loads
        # our own static page here
        args.insert(1, "--no-sandbox")
    err = tempfile.TemporaryFile()
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=err)
    try:
        # a cold Chrome on a busy CI runner can take well over 10 s
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1)
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    err.seek(0)
                    tail = err.read().decode(errors="replace")[-2000:]
                    pytest.fail(f"headless Chrome did not come up on port {port} "
                                f"(exit={proc.poll()}):\n{tail}")
                time.sleep(0.2)
        yield url, port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        httpd.shutdown()
        err.close()
        shutil.rmtree(profile, ignore_errors=True)


class Cdp:
    """Minimal CDP client on the first page target."""

    def __init__(self, port):
        self.port, self.ws, self.n = port, None, 0

    async def __aenter__(self):
        import websockets
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list") as r:
            page = next(t for t in json.load(r) if t["type"] == "page")
        self.ws = await websockets.connect(page["webSocketDebuggerUrl"], max_size=None)
        return self

    async def __aexit__(self, *exc):
        await self.ws.close()

    async def call(self, method, **params):
        self.n += 1
        await self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=10))
            if msg.get("id") == self.n:
                assert "error" not in msg, msg
                return msg["result"]

    async def js(self, expr):
        res = await self.call("Runtime.evaluate", expression=expr,
                              returnByValue=True, awaitPromise=True)
        assert "exceptionDetails" not in res, res
        return res["result"].get("value")

    async def key(self, key, text="", code=None, vk=0):
        down = {"type": "keyDown" if text else "rawKeyDown", "key": key,
                "code": code or key, "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk}
        if text:
            down.update(text=text, unmodifiedText=text)
        await self.call("Input.dispatchKeyEvent", **down)
        await self.call("Input.dispatchKeyEvent", **dict(down, type="keyUp"))

    async def sent(self):
        """Messages recorded since the last call (lets pending timers run)."""
        await asyncio.sleep(0.05)
        return await self.js("window.__sent.splice(0)")


def K(ch):
    plain = len(ch) == 1 and (ch.isascii() and ch.isalnum() or ch == " ")
    return {"type": "key", "key": ch if plain else "Unidentified", "text": ch}


BS = {"type": "key", "key": "Backspace"}
ENTER = {"type": "key", "key": "Enter"}


async def _open_remote(c, url):
    await c.call("Page.enable")
    await c.call("Emulation.setFocusEmulationEnabled", enabled=True)
    await c.call("Page.navigate", url=url)
    for _ in range(100):
        if await c.js("document.readyState==='complete' && typeof typerEnter==='function'"):
            break
        await asyncio.sleep(0.05)
    # record instead of sending over the (absent) WebSocket
    await c.js("window.__sent=[]; window.send=m=>window.__sent.push(m); true")


@needs_chrome
def test_phone_keyboard_typing_sends_characters(browser):
    url, port = browser

    async def run():
        async with Cdp(port) as c:
            await _open_remote(c, url)
            await c.js("typer.focus(); document.activeElement.id")

            # keys typed one by one
            await c.key("H", "H", "KeyH", 72)
            await c.key("i", "i", "KeyI", 73)
            assert await c.sent() == [K("H"), K("i")]
            assert await c.js("typer.value") == ""          # emptied for more typing

            # committed text (keyboard suggestion, dictation): each character
            await c.call("Input.insertText", text=" wörld 😀")
            assert await c.sent() == [K(ch) for ch in " wörld 😀"]
            assert (await c.js("typer.placeholder")).endswith("Hi wörld 😀")

            # IME composition: nothing goes out until the text is committed
            await c.call("Input.imeSetComposition", text="ni", selectionStart=2, selectionEnd=2)
            assert await c.sent() == []
            assert await c.js("typer.value") == "ni"
            await c.call("Input.insertText", text="你")
            assert await c.sent() == [K("你")]
            assert await c.js("typer.value") == ""

            # paste / password-manager fill: the inserted characters, in order
            await c.js("typer.value='pa$$ #1.%&\\'(';"
                       "typer.dispatchEvent(new InputEvent('input',"
                       "{inputType:'insertFromPaste',bubbles:true})); true")
            assert await c.sent() == [K(ch) for ch in "pa$$ #1.%&'("]

            # Backspace on the empty field, then Enter (once, no form submit on top)
            await c.key("Backspace", code="Backspace", vk=8)
            assert await c.sent() == [BS]
            await c.key("Enter", "\r", "Enter", 13)
            assert await c.sent() == [ENTER]
            assert await c.js("typer.placeholder") == "Type here → TV"

            # the bar's own buttons
            await c.js("tbs.click(); tent.click(); true")
            assert await c.sent() == [BS, ENTER]

            # 🔒: a password field; the echo shows dots
            await c.js("tpw.click(); true")
            assert await c.js("typer.type") == "password"
            await c.call("Input.insertText", text="x%")
            assert await c.sent() == [K("x"), K("%")]
            assert await c.js("typer.placeholder") == "sent: ••"
            await c.js("tpw.click(); true")
            assert await c.js("typer.type") == "text"
            assert await c.js("typer.placeholder") == "sent: x%"
    asyncio.run(run())


@needs_chrome
def test_existing_controls_still_send(browser):
    url, port = browser

    async def run():
        async with Cdp(port) as c:
            await _open_remote(c, url)
            tap = ("(el=>{for(const t of ['pointerdown','pointerup'])"
                   "el.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true}))})")
            # ⌨ Keys panel: letters keep their key, punctuation is Unidentified
            await c.js("kbtn.click(); true")
            await c.js(f"for(const b of kb.querySelectorAll('.key'))"
                       f" if(['a','.','#'].includes(b.textContent)) {tap}(b); true")
            assert await c.sent() == [K("a"), K("."), K("#")]
            await c.js(f"{tap}([...kb.querySelectorAll('.key')].find(b=>b.textContent==='⌫')); true")
            assert await c.sent() == [BS]
            # D-pad
            await c.js(f"{tap}(document.getElementById('dup')); true")
            assert await c.sent() == [{"type": "key", "key": "ArrowUp"}]
            # touchpad tap = click
            await c.js(f"{tap}(pad); true")
            assert await c.sent() == [{"type": "click", "button": "left"}]
    asyncio.run(run())


TAP = ("(el=>{for(const t of ['pointerdown','pointerup'])"
       "el.dispatchEvent(new PointerEvent(t,{bubbles:true,cancelable:true}))})")


@needs_chrome
@pytest.mark.parametrize("action, then", [
    (f"{TAP}(document.getElementById('ddown'))", [{"type": "key", "key": "ArrowDown"}]),
    (f"{TAP}(pad)", [{"type": "click", "button": "left"}]),
    ("lbtn.click()", [{"type": "click", "button": "left"}]),
    ("pad.dispatchEvent(new WheelEvent('wheel',{deltaY:120,cancelable:true}))",
     [{"type": "wheel", "dy": 120}]),
    ("tbs.click()", [BS]),
    (f"kbtn.click(); {TAP}([...kb.querySelectorAll('.key')].find(b=>b.textContent==='a'))",
     [K("a")]),
    (f"kbtn.click(); {TAP}([...kb.querySelectorAll('.key')].find(b=>b.textContent==='⌫'))",
     [BS]),
])
def test_word_still_composing_goes_out_before_other_controls(browser, action, then):
    """Gboard leaves a typed word composing; the D-pad, touchpad, buttons and
    ⌨ Keys keep the field focused, so they must send that word first (else it
    lands later in whatever TV field has focus by then)."""
    url, port = browser

    async def run():
        async with Cdp(port) as c:
            await _open_remote(c, url)
            await c.js("typer.focus(); true")
            await c.call("Input.imeSetComposition", text="user",
                         selectionStart=4, selectionEnd=4)
            assert await c.sent() == []
            await c.js(f"{action}; true")
            assert await c.sent() == [K(ch) for ch in "user"] + then
            assert await c.js("typer.value") == ""
            # the composition is over: nothing is sent twice, typing goes on
            await c.call("Input.insertText", text="x")
            assert await c.sent() == [K("x")]
            assert await c.js("typer.value") == ""
    asyncio.run(run())


@needs_chrome
def test_messages_type_into_the_tv_field_through_cdp(browser):
    """What the page sends, replayed the way app.py routes it (CdpSink.key),
    ends up as the exact text in a focused field, and Enter submits its form."""
    _, port = browser
    text = "Hi wörld 😀 pa$$ #1.%&'(/-_@:!?\"`{|}~"
    msgs = [K(ch) for ch in text] + [K("x"), BS, ENTER]
    page = ("data:text/html,<form id=f><input id=i name=i></form><script>"
            "f.onsubmit=e=>{e.preventDefault();window.got=i.value}</script>")

    async def run():
        async with Cdp(port) as c:
            await c.call("Emulation.setFocusEmulationEnabled", enabled=True)
            await c.call("Page.navigate", url=page)
            for _ in range(100):
                if await c.js("!!window.i && document.readyState==='complete'"):
                    break
                await asyncio.sleep(0.05)
            await c.js("i.focus(); true")
            sink = CdpSink(port=port)
            try:
                for m in msgs:
                    key, typed = m["key"], m.get("text", "")
                    assert key in CDP_KEYS or typed     # app.py's keyboard-path test
                    assert await sink.key(key, text=typed)
            finally:
                await sink.close()
            await asyncio.sleep(0.1)
            assert await c.js("i.value") == text
            assert await c.js("window.got") == text
    asyncio.run(run())
