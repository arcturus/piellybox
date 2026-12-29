"""Return from Jellyfin to the PiellyBox screens (epic #2): the return key
(CEC, with long-press detection), the PiellyBox menu and "Back to Jellyfin",
the phone remote's button, auto-return when the box leaves `ready`, the
kiosk.* settings and piellybox-config.

Run (from the repo root):  python -m pytest tests -q
CEC, Chrome's DevTools connection and xdotool are fakes; the page tests run
the real index.html / remote.html in headless Chrome against the real app
(skipped without a Chrome/Chromium binary, see test_remote_page.py).
"""
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "control_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import input_bridge as IB  # noqa: E402
import state as S  # noqa: E402
from input_bridge import CECBackend, InputBridge, KeyEvent, LongPress  # noqa: E402
from test_portal import A  # noqa: E402,F401 — fixture

JF = "http://jellyfin.home.ts.net:8096/web/index.html"
UI = "http://127.0.0.1:8080/"


def frame(code=None):
    """A cec-client TRAFFIC line: pressed with `code`, or a release."""
    if code is None:
        return "TRAFFIC: [ 1]\t>> 04:45"
    return f"TRAFFIC: [ 1]\t>> 04:44:{code:02x}"


# ---------------------------------------------------------------------------
# CEC: colour keys, keys never typed into the page
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("code, name", [(0x71, "blue"), (0x72, "red"),
                                        (0x73, "green"), (0x74, "yellow")])
def test_cec_colour_keys_are_parsed(code, name):
    assert CECBackend.parse_line(frame(code)) == KeyEvent(name, True)


@pytest.mark.parametrize("name", ["red", "green", "yellow", "blue", "back_long", ""])
def test_keys_without_a_keystroke_never_reach_xdotool(monkeypatch, name):
    calls = []
    monkeypatch.setattr(IB.subprocess, "run", lambda *a, **k: calls.append(a))
    IB.inject_xdotool(KeyEvent(name, True))
    assert calls == []


def test_back_and_home_still_reach_xdotool(monkeypatch):
    calls = []
    monkeypatch.setattr(IB.subprocess, "run", lambda cmd, **k: calls.append(cmd))
    IB.inject_xdotool(KeyEvent("back"))
    IB.inject_xdotool(KeyEvent("home"))
    assert [c[-1] for c in calls] == ["Escape", "Home"]


# ---------------------------------------------------------------------------
# LongPress: short vs long Back from CEC pressed/released frames
# ---------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def feed(lines, clock, steps, hold=1.0):
    """Run cec-client lines through LongPress; steps[i] = seconds before line i."""
    out = []
    lp = LongPress("back", out.append, hold=hold, clock=clock)
    for line, dt in zip(lines, steps):
        clock.t += dt
        ev = CECBackend.parse_line(line)
        if ev is not None:
            lp(ev)
    return out


def test_short_back_goes_on_as_back_at_release():
    out = feed([frame(0x0D), frame()], Clock(), [0, 0.3])
    assert out == [KeyEvent("back")]


def test_long_back_goes_on_as_back_long_at_release():
    out = feed([frame(0x0D), frame()], Clock(), [0, 1.2])
    assert out == [KeyEvent("back_long")]


def test_held_back_waits_for_the_release():
    out = []
    clock = Clock()
    lp = LongPress("back", out.append, clock=clock)
    lp(CECBackend.parse_line(frame(0x0D)))
    assert out == []                      # nothing until the key is let go


def test_repeated_pressed_frames_fire_the_long_press_once_and_early():
    # TVs that repeat 0x44 while the key is held: fire at the repeat past the
    # threshold, swallow the later repeats and the release
    lines = [frame(0x0D)] * 5 + [frame()]
    out = feed(lines, Clock(), [0, 0.4, 0.4, 0.4, 0.4, 0.4])
    assert out == [KeyEvent("back_long")]


def test_repeats_within_the_threshold_are_one_short_back():
    out = feed([frame(0x0D), frame(0x0D), frame()], Clock(), [0, 0.3, 0.2])
    assert out == [KeyEvent("back")]


def test_other_keys_pass_straight_through_with_their_releases():
    out = feed([frame(0x01), frame(), frame(0x00), frame()], Clock(), [0, 0.1, 0.1, 0.1])
    assert out == [KeyEvent("up"), KeyEvent("", False), KeyEvent("select"), KeyEvent("", False)]


def test_a_lost_release_is_a_short_back_before_the_next_key():
    out = feed([frame(0x0D), frame(0x02)], Clock(), [0, 5.0])
    assert out == [KeyEvent("back"), KeyEvent("down")]


@pytest.mark.parametrize("held, want", [(0.3, "back"), (1.2, "back_long")])
def test_named_debug_release_lines_end_the_held_back(held, want):
    # libcec's DEBUG text (cec-client -d 16) names the released key
    lines = ["DEBUG:   [   1]\tkey pressed: exit (d)",
             "DEBUG:   [   2]\tkey released: exit (d)"]
    assert feed(lines, Clock(), [0, held]) == [KeyEvent(want)]


def test_bridge_without_a_long_key_hands_frames_over_unchanged():
    got = []

    class Fake:
        name = "fake"

        def start(self, inject):
            for line in (frame(0x0D), frame()):
                inject(CECBackend.parse_line(line))

        def stop(self):
            pass
    InputBridge(sink=got.append).set_backend(Fake())
    assert got == [KeyEvent("back"), KeyEvent("", False)]


def test_bridge_with_a_long_key_feeds_the_sink_through_longpress():
    got = []
    clock = Clock()

    class Fake:
        name = "fake"

        def start(self, inject):
            self.inject = inject

        def stop(self):
            pass
    fake = Fake()
    bridge = InputBridge(sink=got.append, long_key="back")
    bridge.set_backend(fake)
    lp = fake.inject
    assert isinstance(lp, LongPress)
    lp.clock = clock
    for line, dt in ((frame(0x0D), 0), (frame(), 1.5), (frame(0x0D), 1), (frame(), 0.2)):
        clock.t += dt
        lp(CECBackend.parse_line(line))
    assert got == [KeyEvent("back_long"), KeyEvent("back")]


# ---------------------------------------------------------------------------
# return_action: the pure decision
# ---------------------------------------------------------------------------
R, T, E = S.State.READY, S.State.TS_CONNECTING, S.State.ERROR


@pytest.mark.parametrize("key, portal, url, state, menu, rk, want", [
    # Jellyfin on screen: the return key opens the menu, whatever the state
    ("home", False, JF, R, False, "home", "menu"),
    ("home", False, JF, T, False, "home", "menu"),
    ("red", False, JF, R, False, "red", "menu"),
    ("back_long", False, JF, R, False, "back_long", "menu"),
    # Back is never the return key: Jellyfin needs it
    ("back", False, JF, R, False, "home", None),
    ("back", False, JF, R, False, "back_long", None),
    # a key that is not the return key goes to the page
    ("home", False, JF, R, False, "red", None),
    ("up", False, JF, R, False, "home", None),
    # on the PiellyBox page, ready: the menu <-> Jellyfin
    ("home", False, UI, R, True, "home", "jellyfin"),
    ("home", False, UI, R, False, "home", "menu"),     # during "Launching Jellyfin…"
    # on the PiellyBox page, not ready: it is already explaining the problem
    ("home", False, UI, T, False, "home", None),
    ("home", False, UI, E, True, "home", None),
    # Chrome not answering: let the key through
    ("home", False, None, R, False, "home", None),
    # a sign-in page: Home or the return key leave it
    ("home", True, "http://hotel.test/login", S.State.PORTAL, False, "red", "close_portal"),
    ("red", True, "http://hotel.test/login", S.State.PORTAL, False, "red", "close_portal"),
    ("back", True, "http://hotel.test/login", S.State.PORTAL, False, "home", None),
])
def test_return_action(A, key, portal, url, state, menu, rk, want):
    assert A.return_action(key, portal_open=portal, url=url, state=state,
                           menu_open=menu, return_key=rk) == want


# ---------------------------------------------------------------------------
# app level: keys, menu, Back to Jellyfin, API, phone, snapshot
# ---------------------------------------------------------------------------
@pytest.fixture
def K(A, monkeypatch):
    monkeypatch.setattr(A, "_menu_open", False)
    monkeypatch.setattr(A, "_not_ready_since", None)
    return A


@pytest.fixture
def injected(K, monkeypatch):
    got = []
    monkeypatch.setattr(K.input_bridge, "inject_xdotool", got.append)
    return got


def ready(A, url=JF):
    A.sm.cur = S.MachineState(state=S.State.READY, ssid="Home")
    A.pointer.cdp.url = url


def press(A, ev, settle=lambda: True):
    """Press a key as the CEC pump does (a thread) and let the loop run."""
    async def run():
        A._loop = asyncio.get_running_loop()
        await asyncio.to_thread(A._key_sink, ev)
        for _ in range(200):
            await asyncio.sleep(0.005)
            if settle():
                break
    asyncio.run(run())


def test_home_on_jellyfin_brings_up_the_menu(K, injected):
    ready(K)
    press(K, KeyEvent("home"), lambda: K._menu_open)
    assert injected == []                    # not typed into Jellyfin
    assert K._menu_open is True and K.pointer.cdp.urls == [K.HOME_URL]


def test_back_on_jellyfin_stays_a_back_for_jellyfin(K, injected):
    ready(K)
    press(K, KeyEvent("back"))
    assert injected == [KeyEvent("back")]
    assert K._menu_open is False and K.pointer.cdp.urls == []


@pytest.mark.parametrize("name", ["up", "down", "left", "right", "select", "play"])
def test_other_keys_reach_jellyfin(K, injected, name):
    ready(K)
    K._key_sink(KeyEvent(name))
    assert injected == [KeyEvent(name)] and K.pointer.cdp.urls == []


def test_home_on_the_menu_goes_back_to_jellyfin(K, injected):
    ready(K, UI)
    K._menu_open = True
    press(K, KeyEvent("home"), lambda: not K._menu_open)
    assert injected == [] and K._menu_open is False
    assert K.pointer.cdp.urls == []          # the TV page hands off itself


def test_home_while_launching_keeps_the_piellybox_screen(K, injected):
    ready(K, UI)
    press(K, KeyEvent("home"), lambda: K._menu_open)
    assert K._menu_open is True and K.pointer.cdp.urls == []


def test_home_passes_through_while_piellybox_shows_a_problem(K, injected):
    K.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    K.pointer.cdp.url = UI
    K._key_sink(KeyEvent("home"))
    assert injected == [KeyEvent("home")] and K._menu_open is False


def test_home_release_frames_do_nothing(K, injected):
    ready(K)
    K._key_sink(KeyEvent("home", pressed=False))
    assert K._menu_open is False and K.pointer.cdp.urls == []


def test_colour_return_key(K, injected):
    K.cfg.kiosk_return_key = "red"
    ready(K)
    K._key_sink(KeyEvent("home"))               # Home is a plain key now
    assert injected == [KeyEvent("home")]
    press(K, KeyEvent("red"), lambda: K._menu_open)
    assert K._menu_open is True and K.pointer.cdp.urls == [K.HOME_URL]


def test_long_back_return_key(K, injected):
    K.cfg.kiosk_return_key = "back_long"
    ready(K)
    press(K, KeyEvent("back"))
    assert injected == [KeyEvent("back")] and K._menu_open is False
    press(K, KeyEvent("back_long"), lambda: K._menu_open)
    assert K._menu_open is True and K.pointer.cdp.urls == [K.HOME_URL]


def phone_key(A, name, settle=lambda: True):
    """Tap a D-pad key on the phone remote (what /ws-remote does with it)."""
    async def run():
        A._loop = asyncio.get_running_loop()
        msg = {"type": "key", "key": name, "pressed": True}
        await A._remote_event(msg, json.dumps(msg))
        for _ in range(200):
            await asyncio.sleep(0.005)
            if settle():
                break
    asyncio.run(run())


@pytest.mark.parametrize("rk", ["home", "back_long", "red"])
def test_phone_home_switches_whatever_the_tv_return_key(K, injected, rk):
    # return_key is about what the TV passes on; the phone always has a Home
    K.cfg.kiosk_return_key = rk
    ready(K)
    phone_key(K, "home", lambda: K._menu_open)
    assert K._menu_open is True and K.pointer.cdp.urls == [K.HOME_URL]
    K.pointer.cdp.url = UI
    phone_key(K, "home", lambda: not K._menu_open)
    assert K._menu_open is False and injected == []


def test_phone_home_with_nothing_to_switch_is_a_home(K, injected):
    K.cfg.kiosk_return_key = "back_long"
    K.sm.cur = S.MachineState(state=S.State.ERROR, ssid="Home")
    K.pointer.cdp.url = UI
    phone_key(K, "home")
    assert injected == [KeyEvent("home")]


def test_long_back_with_nothing_to_switch_is_a_back(K, injected):
    K.cfg.kiosk_return_key = "back_long"
    K.sm.cur = S.MachineState(state=S.State.ERROR, ssid="Home")
    K.pointer.cdp.url = UI
    K._key_sink(KeyEvent("back_long"))
    assert injected == [KeyEvent("back")]


def test_cec_frames_end_to_end_through_the_app_sink(K, injected):
    # the real parser + LongPress + the app's sink, with fake frames and clock
    K.cfg.kiosk_return_key = "back_long"
    ready(K)
    clock = Clock()
    lp = LongPress("back", K._key_sink, clock=clock)

    async def run():
        K._loop = asyncio.get_running_loop()
        for line, dt in ((frame(0x0D), 0), (frame(), 0.2),      # short: Back
                         (frame(0x0D), 1), (frame(), 1.5)):     # long: the menu
            clock.t += dt
            await asyncio.to_thread(lp, CECBackend.parse_line(line))
        for _ in range(200):
            await asyncio.sleep(0.005)
            if K._menu_open:
                break
    asyncio.run(run())
    assert injected == [KeyEvent("back")]
    assert K._menu_open is True and K.pointer.cdp.urls == [K.HOME_URL]


def test_menu_keeps_the_flag_off_when_the_kiosk_cannot_be_navigated(K):
    ready(K)
    K.pointer.cdp.ok = False
    assert asyncio.run(K.kiosk_menu()) is False
    assert K._menu_open is False


def test_menu_fails_when_chrome_does_not_answer(K):
    # current_url() is None on any DevTools error: the TV may well still be
    # on Jellyfin, so no success and no menu flag
    ready(K, url=None)
    assert asyncio.run(K.kiosk_menu()) is False
    assert K._menu_open is False and K.pointer.cdp.urls == []
    r = asyncio.run(K.api_kiosk_menu())
    assert r.status_code == 502 and body(r) == {"ok": False, "menu_open": False}


@pytest.mark.parametrize("state", [S.State.TS_CONNECTING, S.State.WIFI_NEEDED,
                                   S.State.ERROR])
def test_menu_outside_ready_leaves_the_flag_off(K, state):
    # the PiellyBox screen already says what is wrong; once the box is back
    # in ready the TV page must hand off to Jellyfin by itself
    K.sm.cur = S.MachineState(state=state)
    K.pointer.cdp.url = UI
    assert asyncio.run(K.kiosk_menu()) is True
    assert K._menu_open is False and K.pointer.cdp.urls == []
    K.pointer.cdp.url = JF                       # still on Jellyfin: go home
    assert asyncio.run(K.kiosk_menu()) is True
    assert K._menu_open is False and K.pointer.cdp.urls == [K.HOME_URL]
    ready(K, UI)
    assert asyncio.run(K.api_state())["menu_open"] is False


def test_menu_while_a_sign_in_page_is_open_closes_it(K):
    K._portal_open = True
    K.sm.cur = S.MachineState(state=S.State.PORTAL, ssid="Hotel")
    assert asyncio.run(K.kiosk_menu()) is True
    assert K._portal_open is False and K.pointer.cdp.urls == [K.HOME_URL]


def test_jellyfin_only_when_ready(K):
    K._menu_open = True
    K.sm.cur = S.MachineState(state=S.State.TS_CONNECTING)
    assert asyncio.run(K.kiosk_jellyfin()) is False and K._menu_open is True
    ready(K, UI)
    assert asyncio.run(K.kiosk_jellyfin()) is True and K._menu_open is False


def test_menu_publishes_the_flag_to_the_tv_page(K):
    ready(K)

    async def run():
        q = K.sm.subscribe()
        await K.kiosk_menu()
        return K._snap(q.get_nowait())
    snap = asyncio.run(run())
    assert snap["menu_open"] is True and snap["return_key"] == "home"


def test_snapshot_carries_the_menu_flag_and_the_return_key(K):
    K.cfg.kiosk_return_key = "blue"
    snap = asyncio.run(K.api_state())
    assert snap["menu_open"] is False and snap["return_key"] == "blue"


def test_tv_actions_jellyfin_and_menu(K):
    ready(K, UI)
    assert asyncio.run(K.handle_action('{"type":"menu"}')) is None
    assert K._menu_open is True
    assert asyncio.run(K.handle_action('{"type":"jellyfin"}')) is None
    assert K._menu_open is False


def test_tv_action_jellyfin_outside_ready_replies_with_a_notice(K):
    K.sm.cur = S.MachineState(state=S.State.ERROR)
    reply = asyncio.run(K.handle_action('{"type":"jellyfin"}'))
    assert reply and "notice" in reply


def test_repick_from_the_menu_ends_it(K):
    ready(K, UI)
    K._menu_open = True

    async def run():
        await K.handle_action('{"type":"rescan"}')
    asyncio.run(run())
    assert K._menu_open is False and K.sm.cur.state == S.State.WIFI_NEEDED


def test_phone_remote_menu_and_back_to_jellyfin(K):
    ready(K)
    ev = K._remote_event
    assert asyncio.run(ev({"type": "kiosk", "action": "menu"}, "")) is True
    assert K._menu_open is True and K.pointer.cdp.urls == [K.HOME_URL]
    K.pointer.cdp.url = UI
    assert asyncio.run(ev({"type": "kiosk", "action": "jellyfin"}, "")) is True
    assert K._menu_open is False


def test_phone_remote_back_to_jellyfin_fails_outside_ready(K):
    K.sm.cur = S.MachineState(state=S.State.ERROR)
    assert asyncio.run(K._remote_event({"type": "kiosk", "action": "jellyfin"}, "")) is False


def test_phone_remote_home_key_opens_the_menu(K, injected):
    ready(K)

    async def run():
        K._loop = asyncio.get_running_loop()
        raw = '{"type":"key","key":"home"}'
        ok = await K._remote_event(json.loads(raw), raw)
        for _ in range(200):
            if K._menu_open:
                break
            await asyncio.sleep(0.005)
        return ok
    assert asyncio.run(run()) is True
    assert injected == [] and K._menu_open is True


def body(resp):
    return json.loads(resp.body)


def test_kiosk_routes_are_registered(K):
    posts = {r.path for r in K.app.routes if "POST" in getattr(r, "methods", ())}
    assert {"/api/kiosk/menu", "/api/kiosk/jellyfin"} <= posts


def test_api_kiosk_menu(K):
    ready(K)
    r = asyncio.run(K.api_kiosk_menu())
    assert r.status_code == 200 and body(r) == {"ok": True, "menu_open": True}
    K._menu_open = False
    K.pointer.cdp.ok = False
    r = asyncio.run(K.api_kiosk_menu())
    assert r.status_code == 502 and body(r) == {"ok": False, "menu_open": False}


def test_api_kiosk_jellyfin(K):
    K._menu_open = True
    K.sm.cur = S.MachineState(state=S.State.TS_CONNECTING)
    r = asyncio.run(K.api_kiosk_jellyfin())
    assert r.status_code == 409 and body(r)["ok"] is False
    ready(K, UI)
    r = asyncio.run(K.api_kiosk_jellyfin())
    assert r.status_code == 200 and body(r) == {"ok": True, "menu_open": False}


def request(path, host="127.0.0.1", headers=None):
    from starlette.requests import Request
    headers = {"Host": "127.0.0.1:8080", **(headers or {})}
    return Request({
        "type": "http", "method": "POST", "path": path, "query_string": b"",
        "client": (host, 50000),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    })


@pytest.mark.parametrize("path", ["/api/kiosk/menu", "/api/kiosk/jellyfin"])
def test_kiosk_api_needs_the_kiosk_or_a_paired_phone(K, path):
    assert K.cfg.require_pairing is True
    # the TV's own page
    assert K._deny(request(path, headers={"Origin": "http://127.0.0.1:8080"})) is None
    # a phone on the LAN, not paired
    phone = {"Host": "192.0.2.10:8080", "Origin": "http://192.0.2.10:8080"}
    r = K._deny(request(path, host="192.0.2.20", headers=phone))
    assert r is not None and r.status_code == 401
    # paired
    tok = K.auth_store.issue("phone")
    r = K._deny(request(path, host="192.0.2.20",
                        headers={**phone, "Authorization": f"Bearer {tok}"}))
    assert r is None
    # another site
    r = K._deny(request(path, headers={"Origin": "http://evil.example.com"}))
    assert r is not None and r.status_code == 403


# ---------------------------------------------------------------------------
# auto-return: the box leaves `ready` while Jellyfin is on screen
# ---------------------------------------------------------------------------
@pytest.fixture
def mono(K, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(K.time, "monotonic", clock)
    return clock


def tick(A):
    return asyncio.run(A._auto_return_tick())


def test_auto_return_after_the_configured_time(K, mono):
    assert K.cfg.kiosk_auto_return == 15
    ready(K)
    assert tick(K) is False
    K.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, error_step="link lost")
    assert tick(K) is False                      # starts the clock
    mono.t += 14
    assert tick(K) is False and K.pointer.cdp.urls == []
    mono.t += 1
    assert tick(K) is True and K.pointer.cdp.urls == [K.HOME_URL]
    # not the menu: back in ready, the TV page hands off to Jellyfin again
    assert K._menu_open is False


@pytest.mark.parametrize("state", [S.State.WIFI_NEEDED, S.State.ERROR,
                                   S.State.WIFI_CONNECTING, S.State.SPLASH])
def test_auto_return_from_any_state_but_ready(K, mono, state):
    K.pointer.cdp.url = JF
    K.sm.cur = S.MachineState(state=state)
    tick(K)
    mono.t += 20
    assert tick(K) is True


def test_a_short_blip_leaves_jellyfin_alone(K, mono):
    # one failed 3 s poll: ready -> ts_connecting -> ready
    ready(K)
    for state in (S.State.TS_CONNECTING, S.State.TS_CONNECTING, S.State.READY):
        K.sm.cur = S.MachineState(state=state)
        tick(K)
        mono.t += 3
    # the next drop starts a fresh count
    K.sm.cur = S.MachineState(state=S.State.TS_CONNECTING)
    tick(K)
    mono.t += 10
    assert tick(K) is False and K.pointer.cdp.urls == []


def test_auto_return_off(K, mono):
    K.cfg.kiosk_auto_return = 0
    K.pointer.cdp.url = JF
    K.sm.cur = S.MachineState(state=S.State.ERROR)
    tick(K)
    mono.t += 3600
    assert tick(K) is False and K.pointer.cdp.urls == []


@pytest.mark.parametrize("url", [UI, None, "about:blank"])
def test_auto_return_only_from_jellyfin(K, mono, url):
    K.pointer.cdp.url = url
    K.sm.cur = S.MachineState(state=S.State.ERROR)
    tick(K)
    mono.t += 60
    assert tick(K) is False and K.pointer.cdp.urls == []


def test_auto_return_leaves_the_portal_state_to_the_portal_keeper(K, mono):
    K.pointer.cdp.url = JF
    K.sm.cur = S.MachineState(state=S.State.PORTAL, connectivity="portal")
    tick(K)
    mono.t += 60
    assert tick(K) is False and K.pointer.cdp.urls == []


def test_auto_return_never_over_an_open_sign_in_page(K, mono):
    K._portal_open = True
    K.pointer.cdp.url = "http://hotel.test/login"
    K.sm.cur = S.MachineState(state=S.State.TS_CONNECTING)
    tick(K)
    mono.t += 60
    assert tick(K) is False and K.pointer.cdp.urls == []


def test_keeper_loop_runs_the_auto_return(K, mono, monkeypatch):
    K.pointer.cdp.url = JF
    K.sm.cur = S.MachineState(state=S.State.ERROR)
    K._not_ready_since = mono.t - 100
    from test_portal import run_keeper
    run_keeper(K, monkeypatch)
    assert K.pointer.cdp.urls == [K.HOME_URL]


# ---------------------------------------------------------------------------
# config.yaml: kiosk.return_key, kiosk.auto_return
# ---------------------------------------------------------------------------
@pytest.fixture
def C(tmp_path, monkeypatch):
    import config as C
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    return C


def test_config_kiosk_defaults(C):
    c = C.Config.load()
    assert c.kiosk_return_key == "home" and c.kiosk_auto_return == 15


def test_config_kiosk_values(C):
    C.CONFIG_PATH.write_text("kiosk:\n  return_key: Back_Long\n  auto_return: 0\n")
    c = C.Config.load()
    assert c.kiosk_return_key == "back_long" and c.kiosk_auto_return == 0 and c.errors == []


def test_config_kiosk_bad_values_fall_back_and_are_reported(C):
    C.CONFIG_PATH.write_text("kiosk:\n  return_key: menu\n  auto_return: soon\n")
    c = C.Config.load()
    assert c.kiosk_return_key == "home" and c.kiosk_auto_return == 15
    assert len(c.errors) == 2 and all(e.startswith("kiosk.") for e in c.errors)


def test_config_kiosk_survives_a_save(C):
    C.CONFIG_PATH.write_text("kiosk:\n  return_key: red\n")
    c = C.Config.load()
    c.save()
    c2 = C.Config.load()
    assert c2.kiosk_return_key == "red" and c2.kiosk_auto_return == 15


def test_config_example_documents_the_kiosk_keys(C):
    import shutil
    shutil.copy(ROOT / "config/config.example.yaml", C.CONFIG_PATH)
    c = C.Config.load()
    assert c.errors == [] and c.kiosk_return_key == "home" and c.kiosk_auto_return == 15


def test_return_keys_agree_everywhere():
    import config as C
    assert C.RETURN_KEYS == IB.RETURN_KEYS
    import ast
    cli = (ROOT / "scripts/piellybox-config").read_text()
    line = next(ln for ln in cli.splitlines() if ln.startswith("RETURN_KEYS = "))
    assert ast.literal_eval(line.split("=", 1)[1].strip()) == IB.RETURN_KEYS
    arch = (ROOT / "docs/architecture.md").read_text()
    assert "`kiosk.return_key`" in arch and "`kiosk.auto_return`" in arch


def _pbconfig(tmp_path, *args):
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (fake / "systemctl").write_text("#!/bin/sh\nexit 1\n")
    for f in fake.iterdir():
        f.chmod(0o755)
    cfg = tmp_path / "cfg"
    cfg.mkdir(exist_ok=True)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}",
           "PIELLYBOX_CONFIG_DIR": str(cfg)}
    p = subprocess.run(["bash", str(ROOT / "scripts/piellybox-config"), *args],
                       env=env, capture_output=True, text=True, timeout=60)
    return p, cfg


def test_piellybox_config_return_key_and_auto_return(tmp_path):
    import yaml
    p, cfg = _pbconfig(tmp_path, "get", "return_key")
    assert p.stdout.strip() == "home", p.stderr
    p, cfg = _pbconfig(tmp_path, "set", "return_key", "Yellow")
    assert p.returncode == 0, p.stderr
    p, cfg = _pbconfig(tmp_path, "set", "auto_return", "30")
    assert p.returncode == 0, p.stderr
    raw = yaml.safe_load((cfg / "config.yaml").read_text())
    assert raw["kiosk"] == {"return_key": "yellow", "auto_return": 30}
    p, _ = _pbconfig(tmp_path, "show")
    assert "return_key    : yellow" in p.stdout and "auto_return   : 30 s" in p.stdout


@pytest.mark.parametrize("key, value", [("return_key", "menu"), ("return_key", "back"),
                                        ("auto_return", "-1"), ("auto_return", "soon")])
def test_piellybox_config_rejects_bad_kiosk_values(tmp_path, key, value):
    p, cfg = _pbconfig(tmp_path, "set", key, value)
    assert p.returncode != 0 and not (cfg / "config.yaml").exists()


# ---------------------------------------------------------------------------
# the real pages in headless Chrome
# ---------------------------------------------------------------------------
from test_remote_page import Cdp, needs_chrome  # noqa: E402
from test_pairing_pages import chrome, open_page, server, until  # noqa: E402,F401


@needs_chrome
def test_tv_menu_stays_up_and_back_returns_to_jellyfin(K, chrome, server):
    jf = f"http://127.0.0.1:{server}/health"
    K.sm.cur = S.MachineState(state=S.State.READY, ssid="Home", jellyfin_url=jf,
                              ts_up=True, home_online=True, jellyfin_reachable=True)
    K._menu_open = True

    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "document.getElementById('status').classList.contains('active')")
            # "Back to Jellyfin" is shown, first, and selected
            assert await c.js("!document.getElementById('btn-jf').classList.contains('hide')")
            assert await c.js("document.querySelector('#status .btn.sel').id") == "btn-jf"
            assert "Home (Root Menu)" in await c.js(
                "document.getElementById('status-hint').textContent")
            # no hand-off on its own
            await asyncio.sleep(2.0)
            assert await c.js("location.pathname") == "/"
            # Back (Escape, what the TV remote's Back types) -> Jellyfin
            await c.key("Escape", code="Escape", vk=27)
            await until(c, "location.pathname==='/health'")
    asyncio.run(run())
    assert K._menu_open is False


@needs_chrome
def test_tv_status_screen_while_connecting_has_no_back_to_jellyfin(K, chrome, server):
    K.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")

    async def run():
        async with Cdp(chrome) as c:
            await open_page(c, f"http://127.0.0.1:{server}/")
            await until(c, "document.getElementById('status').classList.contains('active')")
            assert await c.js("document.getElementById('btn-jf').classList.contains('hide')")
            assert await c.js("document.querySelector('#status .btn.sel').dataset.act") == "repick"
    asyncio.run(run())


@needs_chrome
def test_phone_remote_switches_the_tv_between_jellyfin_and_the_menu(K, chrome, server):
    K.cfg.require_pairing = False
    K.sm.cur = S.MachineState(state=S.State.READY, ssid="Home")
    K.pointer.cdp.url = JF

    async def run():
        async with Cdp(chrome) as c:
            # pairing off: only a name of the box's own gets in
            await open_page(c, f"http://piellybox.local:{server}/remote")
            await until(c, "conn.textContent==='● live' && tvbar.classList.contains('show')")
            assert "PiellyBox menu" in await c.js("tvbtn.textContent")
            await c.js("tvbtn.click(); true")
            await until(c, "tvbtn.textContent.includes('Back to Jellyfin')")
            assert K._menu_open is True and K.pointer.cdp.urls == [K.HOME_URL]
            K.pointer.cdp.url = f"http://127.0.0.1:{server}/"
            await c.js("tvbtn.click(); true")
            await until(c, "tvbtn.textContent.includes('PiellyBox menu')")
            assert K._menu_open is False
    asyncio.run(run())
