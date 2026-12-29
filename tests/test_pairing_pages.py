"""Pairing in the real pages (epic #1): remote.html, pair.html and the TV's
index.html, in headless Chrome, against the real app served by uvicorn.

Run (from the repo root):  python -m pytest tests -q

The managers are test_portal's fakes (nothing shells out). Chrome maps the
name `piellybox.local` to 127.0.0.1, so a page opened as
http://piellybox.local:<port>/ is a phone: loopback underneath, but its Host
and Origin are not the TV's, exactly like a request tunnelled in. It has to be
one of the box's own names: the pairing routes (and, with pairing off, every
API route) refuse any other Host (DNS rebinding). Skipped without a
Chrome/Chromium binary (set PIELLYBOX_CHROME to point at one).
"""
import asyncio
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "control_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import auth  # noqa: E402
import state as S  # noqa: E402
from test_portal import A  # noqa: E402,F401 — fixture
from test_remote_page import CHROME, Cdp, _free_port, needs_chrome  # noqa: E402
from wifi import WifiAp  # noqa: E402

pytestmark = needs_chrome


@pytest.fixture(scope="module")
def chrome():
    port = _free_port()
    profile = tempfile.mkdtemp(prefix="piellybox-chrome-")
    args = [CHROME, "--headless=new", f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            "--host-resolver-rules=MAP piellybox.local 127.0.0.1",
            "--window-size=400,800", "about:blank"]
    if sys.platform.startswith("linux"):
        args.insert(1, "--no-sandbox")
    err = tempfile.TemporaryFile()
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=err)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1)
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    err.seek(0)
                    pytest.fail("headless Chrome did not come up:\n"
                                + err.read().decode(errors="replace")[-2000:])
                time.sleep(0.2)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        err.close()
        shutil.rmtree(profile, ignore_errors=True)


@pytest.fixture
def server(A, monkeypatch):
    """The app on a free port (no lifespan: no poller, no CDP watcher)."""
    import uvicorn
    port = _free_port()
    monkeypatch.setattr(A, "PORT", port)
    cfg = uvicorn.Config(A.app, host="127.0.0.1", port=port, lifespan="off",
                         log_level="warning", ws="websockets-sansio")
    srv = uvicorn.Server(cfg)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(200):
        if srv.started:
            break
        time.sleep(0.02)
    yield port
    srv.should_exit = True
    t.join(timeout=5)


async def open_page(c, url, ready="document.readyState==='complete'"):
    await c.call("Page.enable")
    await c.call("Network.enable")
    await c.call("Network.clearBrowserCookies")
    await c.call("Page.navigate", url=url)
    await until(c, ready)


async def until(c, expr, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if await c.js(expr):
                return
        except AssertionError:
            pass       # page between documents
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out waiting for {expr}: " + str(await c.js(
        "document.body ? document.body.innerText.slice(0,400) : ''")))


def test_remote_pairs_with_the_code_and_keeps_working(A, chrome, server):
    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://piellybox.local:{server}/remote")
            await until(c, "pairbox.classList.contains('open')")
            assert await c.js("conn.textContent") == "not paired"
            # a wrong code
            code = A.pairing.current()[0]
            wrong = "000000" if code != "000000" else "111111"
            await c.js(f"paircode.value='{wrong}'; pairgo.click(); true")
            await until(c, "pairst.className==='bad'")
            assert "wrong" in await c.js("pairst.textContent")
            # the code from the TV, typed with a space as the TV shows it
            await c.js(f"paircode.value='{code[:3]} {code[3:]}'; pairgo.click(); true")
            await until(c, "!pairbox.classList.contains('open') && conn.textContent==='● live'")
            assert A.auth_store.count() == 1
            # the existing controls reach the app over the paired socket
            got = []

            async def adispatch(action, *a, **k):
                got.append(action)
                return True
            A.pointer.adispatch = adispatch
            await c.js("lbtn.click(); true")
            for _ in range(100):
                if got:
                    break
                await asyncio.sleep(0.05)
            assert got == ["click"]
            # reloading (or a reboot of the box: the token is on disk) asks nothing
            await c.call("Page.reload")
            await until(c, "conn.textContent==='● live'")
            assert not await c.js("pairbox.classList.contains('open')")
            # forgotten (TV or piellybox-config): the next connection is refused
            # and the page says so instead of reconnecting for ever
            A.auth_store.revoke_all()
            await c.js("ws.close(); true")
            await until(c, "pairbox.classList.contains('open')")
            assert "forgot" in await c.js("pairwhy.textContent")
    asyncio.run(run())


def test_remote_qr_with_the_code_pairs_without_typing(A, chrome, server):
    async def run():
        async with Cdp(chrome) as c:
            code = A.pairing.current()[0]
            await open_page(c, f"http://piellybox.local:{server}/remote#code={code}")
            await until(c, "conn.textContent==='● live'")
            assert not await c.js("pairbox.classList.contains('open')")
            assert await c.js("location.hash") == ""     # the code is not kept in the URL
            assert A.auth_store.count() == 1
    asyncio.run(run())


def test_never_paired_phone_on_the_hotspot_scans_and_sets_up(A, chrome, server):
    A.wifi.last_scan = [WifiAp("Home", 80, True)]
    A.wifi.ap = True

    async def run():
        async with Cdp(chrome) as c:
            code = A.pairing.current()[0]
            await open_page(c, f"http://piellybox.local:{server}/pair#code={code}")
            await until(c, "document.getElementById('setup').style.display==='block'"
                           " && !document.getElementById('go').disabled")
            assert await c.js("ssidSel.value") == "Home"
            await c.js("passInp.value='pw'; goBtn.click(); true")
            await until(c, "st.className==='status ok'")
    asyncio.run(run())
    assert "Home" in A.cfg.known_networks


def test_pair_page_without_a_code_asks_for_it(A, chrome, server):
    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://piellybox.local:{server}/pair")
            await until(c, "document.getElementById('pairing').style.display==='block'")
            assert await c.js("document.getElementById('setup').style.display") == "none"
            code = A.pairing.current()[0]
            await c.js(f"codeInp.value='{code}'; document.getElementById('pairgo').click(); true")
            await until(c, "document.getElementById('setup').style.display==='block'")
    asyncio.run(run())


def test_pairing_off_needs_no_code(A, chrome, server):
    A.cfg.require_pairing = False

    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://piellybox.local:{server}/remote")
            await until(c, "conn.textContent==='● live'")
            assert not await c.js("pairbox.classList.contains('open')")
    asyncio.run(run())


def test_tv_shows_the_code_and_a_new_one_once_used(A, chrome, server):
    A.sm.cur = S.MachineState(state=S.State.WIFI_NEEDED, ap_on=True)

    async def run():
        async with Cdp(chrome) as c:
            # the kiosk: http://127.0.0.1:<app port>/, no token
            await open_page(c, f"http://127.0.0.1:{server}/")
            # the hotspot screen asks for a fresh code when it comes up
            await until(c, "document.querySelector('#pairing [data-code]').textContent.length===7")
            first = A.pairing.current()[0]
            want = f"{first[:3]} {first[3:]}"
            await until(c, f"document.querySelector('#pairing [data-code]').textContent==={want!r}")
            assert await c.js("document.getElementById('pair-qr').src.includes('/api/qr/pair?for=setup')")
            # a phone uses it: the TV shows the next one
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: urllib.request.urlopen(
                urllib.request.Request(
                    f"http://127.0.0.1:{server}/api/auth/pair", method="POST",
                    data=('{"code":"%s"}' % first).encode(),
                    headers={"Content-Type": "application/json",
                             "Host": f"piellybox.local:{server}"})).read())
            await until(c, f"(t=>t.length===7 && t!=={want!r})"
                           "(document.querySelector('#pairing [data-code]').textContent)")
            assert await c.js("document.getElementById('toast').textContent") == "Phone paired."
    asyncio.run(run())


def test_tv_page_opened_on_an_unpaired_device_says_what_it_is(A, chrome, server):
    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://piellybox.local:{server}/")
            await until(c, "document.getElementById('splash-msg').textContent.includes('/remote')")
    asyncio.run(run())


def _lock_pairing(A):
    code = A.pairing.current()[0]
    wrong = "000000" if code != "000000" else "111111"
    for n in range(3):                       # attackers on the LAN, again and again
        A.pairing.locked_until = 0.0
        for i in range(auth.MAX_FAILS):
            A.pairing.attempt(wrong, f"192.0.2.{n * 50 + i + 1}")
    assert A.pairing.retry_after() > 0


def test_tv_hotspot_screen_clears_a_pairing_lockout(A, chrome, server):
    A.sm.cur = S.MachineState(state=S.State.WIFI_NEEDED, ap_on=True)
    _lock_pairing(A)

    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "/^[0-9]{3} [0-9]{3}$/.test("
                           "document.querySelector('#pairing [data-code]').textContent)")
    asyncio.run(run())
    assert A.pairing.retry_after() == 0 and A.pairing.lockouts == 0


def test_tv_pair_a_phone_button_clears_a_pairing_lockout(A, chrome, server):
    A.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel")
    _lock_pairing(A)

    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "document.getElementById('status').classList.contains('active')")
            # a phone asking for the code does not clear it ...
            await c.js("onPair({show:5}); true")
            await until(c, "/wait/.test(document.querySelector('#pp-note').parentNode"
                           ".querySelector('[data-code]').textContent)")
            assert A.pairing.retry_after() > 0
            await c.js("closePairPanel(); true")
            # ... someone at the TV pressing *Pair a phone* does
            await c.js("document.querySelector('[data-act=pairphone]').click(); true")
            await until(c, "/^[0-9]{3} [0-9]{3}$/.test(document.querySelector('#pp-note')"
                           ".parentNode.querySelector('[data-code]').textContent)")
    asyncio.run(run())
    assert A.pairing.retry_after() == 0
    code = A.pairing.current()[0]
    assert A.pairing.attempt(code) == "ok"


def test_remote_forgets_every_paired_phone_itself_included(A, chrome, server):
    other = A.auth_store.issue("lost phone")

    async def run():
        async with Cdp(chrome) as c:
            code = A.pairing.current()[0]
            await open_page(c, f"http://piellybox.local:{server}/remote#code={code}")
            await until(c, "conn.textContent==='● live'")
            assert A.auth_store.count() == 2
            await c.js("window.confirm=()=>true; document.getElementById('forget').click(); true")
            # the socket's 4401 close can open the pairing form first, with
            # the generic text; the forget reply then replaces it
            await until(c, "pairbox.classList.contains('open')"
                           " && pairwhy.textContent.includes('forgot every paired phone')")
            # ... and a close event (or a poll's 401) that comes in after the
            # reply does not put the generic text back
            await c.js("ws.onclose({code:4401}); true")
            assert "forgot every paired phone" in await c.js("pairwhy.textContent")
    asyncio.run(run())
    assert A.auth_store.count() == 0 and not A.auth_store.valid(other)


def test_remote_hides_forget_when_pairing_is_off(A, chrome, server):
    A.cfg.require_pairing = False

    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://piellybox.local:{server}/remote")
            await until(c, "conn.textContent==='● live'")
            assert await c.js("document.getElementById('phones').style.display") == "none"
    asyncio.run(run())


def test_remote_lists_the_phones_and_forgets_one(A, chrome, server):
    lost = A.auth_store.issue("Mozilla/5.0 (Linux; Android 14; Pixel 8) Chrome/126.0 Mobile Safari/537.36")
    A.auth_store.issue("", "<b>Kitchen</b> tablet")

    async def run():
        async with Cdp(chrome) as c:
            code = A.pairing.current()[0]
            await open_page(c, f"http://piellybox.local:{server}/remote#code={code}")
            await until(c, "conn.textContent==='● live'")
            await c.js("document.getElementById('phones').click(); true")
            await until(c, "phonelist.querySelectorAll('.phone').length===3")
            names = await c.js("[...phonelist.querySelectorAll('.phone b')].map(b=>b.textContent).join('|')")
            assert names.split("|")[0] == "Chrome on Pixel 8"
            assert "<b>Kitchen</b> tablet" in names          # text, not HTML
            assert await c.js("phonelist.querySelectorAll('.phone b b').length") == 0
            assert await c.js("phonelist.querySelectorAll('.me').length") == 1
            await c.js("window.confirm=()=>true; phonelist.querySelector('.phone button').click(); true")
            await until(c, "phonelist.querySelectorAll('.phone').length===2")
            assert not await c.js("pairbox.classList.contains('open')")
    asyncio.run(run())
    assert not A.auth_store.valid(lost) and A.auth_store.count() == 2


def test_tv_lists_the_phones_and_forgets_one_with_the_remote_keys(A, chrome, server):
    A.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel")
    first = A.auth_store.issue("", "First phone")
    second = A.auth_store.issue("", "Second phone")

    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "document.getElementById('status').classList.contains('active')")
            await c.js("document.querySelector('[data-act=phones]').click(); true")
            await until(c, "document.getElementById('phonespanel').classList.contains('show')")
            rows = await c.js("[...document.querySelectorAll('#phonerows .btn')].map(b=>b.textContent).join('|')")
            assert rows.startswith("Forget First phone") and "Forget Second phone" in rows
            assert "Forget every phone" in rows and rows.endswith("Close")
            key = ("document.dispatchEvent(new KeyboardEvent('keydown',{key:%r})); true")
            await c.js("window.confirm=()=>true; true")
            await c.js(key % "ArrowDown")          # the second phone
            await c.js(key % "Enter")
            await until(c, "document.querySelectorAll('#phonerows .btn').length===3")
            await c.js(key % "Escape")
            await until(c, "!document.getElementById('phonespanel').classList.contains('show')")
    asyncio.run(run())
    assert A.auth_store.valid(first) and not A.auth_store.valid(second)


def test_tv_phone_list_scrolls_to_the_selected_row(A, chrome, server):
    # a box can hold many records (a phone gets one per address it paired
    # at): moving down with the TV remote keeps the selected row on screen
    A.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel")
    for i in range(12):
        A.auth_store.issue("", "Phone %d" % i)
    inside = ("(()=>{const b=document.querySelectorAll('#phonerows .btn')[%d]"
              ".getBoundingClientRect();return b.top>=0&&b.bottom<=innerHeight})()")

    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "document.getElementById('status').classList.contains('active')")
            await c.js("document.querySelector('[data-act=phones]').click(); true")
            await until(c, "document.querySelectorAll('#phonerows .btn').length===14")
            last = 13                              # "Close"
            assert await c.js(inside % last) is False
            key = "document.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown'})); true"
            for _ in range(last):
                await c.js(key)
            assert await c.js("document.querySelectorAll('#phonerows .btn')[13].classList.contains('sel')")
            assert await c.js(inside % last) is True
            assert "paired " in await c.js("document.querySelector('#phonerows .when').textContent")
    asyncio.run(run())


# the status screen's / menu's buttons: which one is selected, and the row
# (by its top edge) of each
SEL = "[...actBtns('status')].findIndex(b=>b.classList.contains('sel'))"
TOPS = "[...actBtns('status')].map(b=>Math.round(b.getBoundingClientRect().top))"
KEY = "document.dispatchEvent(new KeyboardEvent('keydown',{key:'%s'})); true"


@pytest.mark.parametrize("menu", [True, False], ids=["menu", "status"])
def test_tv_action_buttons_follow_left_and_right(A, chrome, server, monkeypatch, menu):
    # seen on a real TV: the buttons sit side by side, but only up/down moved
    monkeypatch.setattr(A, "_menu_open", menu)
    A.sm.cur = S.MachineState(state=S.State.READY if menu else S.State.TS_CONNECTING,
                              ssid="Hotel")

    async def run():
        async with Cdp(chrome) as c:
            await c.call("Emulation.setDeviceMetricsOverride", width=1024, height=768,
                         deviceScaleFactor=1, mobile=False)
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "document.getElementById('status').classList.contains('active')")
            await until(c, SEL + "===0")
            n = await c.js("actBtns('status').length")
            seen = []
            for _ in range(n):
                await c.js(KEY % "ArrowRight")
                seen.append(await c.js(SEL))
            assert seen == [*range(1, n), 0]        # every button, then round
            await c.js(KEY % "ArrowLeft")
            assert await c.js(SEL) == n - 1
    asyncio.run(run())


def test_tv_action_buttons_up_and_down_change_row(A, chrome, server, monkeypatch):
    monkeypatch.setattr(A, "_menu_open", True)
    A.sm.cur = S.MachineState(state=S.State.READY, ssid="Hotel")

    async def run():
        async with Cdp(chrome) as c:
            await c.call("Emulation.setDeviceMetricsOverride", width=1024, height=768,
                         deviceScaleFactor=1, mobile=False)
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "document.getElementById('status').classList.contains('active')")
            await until(c, SEL + "===0")
            tops = await c.js(TOPS)
            second = next(i for i, t in enumerate(tops) if t > tops[0])   # wrapped
            await c.js(KEY % "ArrowDown")
            assert await c.js(SEL) == second        # the button just below
            await c.js(KEY % "ArrowUp")
            assert await c.js(SEL) == 0
    asyncio.run(run())


def test_tv_action_buttons_in_one_row_still_follow_up_and_down(A, chrome, server, monkeypatch):
    monkeypatch.setattr(A, "_menu_open", True)
    A.sm.cur = S.MachineState(state=S.State.READY, ssid="Hotel")

    async def run():
        async with Cdp(chrome) as c:
            await c.call("Emulation.setDeviceMetricsOverride", width=3000, height=768,
                         deviceScaleFactor=1, mobile=False)
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "document.getElementById('status').classList.contains('active')")
            await until(c, SEL + "===0")
            assert len(set(await c.js(TOPS))) == 1
            await c.js(KEY % "ArrowDown")
            assert await c.js(SEL) == 1
            await c.js(KEY % "ArrowUp")
            assert await c.js(SEL) == 0
    asyncio.run(run())
