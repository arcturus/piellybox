"""Captive-portal support (issue #3): probe, PORTAL state, kiosk navigation,
dev simulation.

Run (from the repo root):  python -m pytest tests -q
No network, nmcli, tailscale or Chrome needed: the probe talks to a local
http.server, everything else runs against fakes.
"""
import asyncio
import http.server
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# make the control_app dir importable regardless of where pytest is run from
sys.path.insert(0, str(ROOT / "src" / "control_app"))

import connectivity as conn
import state as S


# ---------------------------------------------------------------------------
# connectivity.classify (pure)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status, body, expected", [
    (204, b"", "full"),
    (204, b"ignored", "full"),
    (200, b"", "full"),                    # some probe targets answer 200 empty
    (200, b" \r\n\t ", "full"),            # whitespace only is still empty
    (200, b"<html>Sign in</html>", "portal"),
    (301, b"", "portal"),
    (302, b"", "portal"),
    (307, b"", "portal"),
    (511, b"", "portal"),                  # Network Authentication Required
    (403, b"", "limited"),
    (404, b"", "limited"),
    (500, b"", "limited"),
])
def test_classify(status, body, expected):
    assert conn.classify(status, body) == expected

def test_classify_body_is_optional():
    assert conn.classify(204) == "full" and conn.classify(200) == "full"


# ---------------------------------------------------------------------------
# connectivity.probe against a local server
# ---------------------------------------------------------------------------
class _ProbeHandler(http.server.BaseHTTPRequestHandler):
    hits: list[str] = []

    def do_GET(self):  # noqa: N802 - http.server hook
        self.hits.append(self.path)
        body = b""
        if self.path == "/204":
            self.send_response(204)
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/followed")
        elif self.path == "/followed":
            self.send_response(204)        # following the redirect would say "full"
        elif self.path == "/html":
            body = b"<html><body>Hotel WiFi sign-in</body></html>"
            self.send_response(200)
        elif self.path == "/empty":
            self.send_response(200)
        elif self.path == "/511":
            self.send_response(511)
        else:
            self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def probe_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01},
                         daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    t.join(timeout=2)

@pytest.mark.parametrize("path, expected", [
    ("/204", "full"),
    ("/empty", "full"),
    ("/html", "portal"),
    ("/511", "portal"),
    ("/missing", "limited"),
])
def test_probe_classifies_real_http_answers(probe_server, path, expected):
    assert conn.probe(probe_server + path, timeout=2) == expected

def test_probe_does_not_follow_redirects(probe_server):
    _ProbeHandler.hits.clear()
    assert conn.probe(probe_server + "/redirect", timeout=2) == "portal"
    assert _ProbeHandler.hits == ["/redirect"]      # the Location was never fetched

def test_probe_unreachable_port_is_none():
    with socket.socket() as sk:                     # a port nobody listens on
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    assert conn.probe(f"http://127.0.0.1:{port}/generate_204", timeout=1) == "none"

def test_probe_unusable_url_with_scheme_is_none():
    assert conn.probe("http://", timeout=1) == "none"

# a mistyped portal_probe_url in config.yaml must not make every poll raise
@pytest.mark.parametrize("url", ["not a url", "connectivitycheck.gstatic.com/generate_204"])
def test_probe_garbage_url_is_none_without_raising(url):
    assert conn.probe(url, timeout=1) == "none"


# ---------------------------------------------------------------------------
# state machine: into PORTAL
# ---------------------------------------------------------------------------
def obs(**kw):
    base = dict(wifi_connected=False, active_ssid=None, known_in_range=[],
                ts_up=False, home_online=False, jellyfin_reachable=False)
    base.update(kw)
    return S.Observation(**base)

def on(ssid="Hotel", **kw):
    """WiFi is up on `ssid`."""
    return obs(wifi_connected=True, active_ssid=ssid, **kw)

GREEN = dict(ts_up=True, home_online=True, jellyfin_reachable=True)
LONG_AGO = 10 * 3600

def test_portal_state_and_defaults():
    assert S.State.PORTAL.value == "portal"
    assert S.Observation(wifi_connected=True).connectivity == "full"
    assert S.MachineState().connectivity == "full"

@pytest.mark.parametrize("start", [S.State.SPLASH, S.State.WIFI_SCAN, S.State.WIFI_NEEDED])
def test_wifi_up_behind_portal_goes_straight_to_portal(start):
    nxt = S.transition(S.MachineState(state=start), on(connectivity="portal"))
    assert nxt.state == S.State.PORTAL and nxt.ssid == "Hotel"
    assert nxt.connectivity == "portal" and nxt.error_step is None

def test_wifi_connecting_to_portal_network_goes_to_portal():
    cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="Hotel")
    nxt = S.transition(cur, on(connectivity="portal"))
    assert nxt.state == S.State.PORTAL and nxt.ssid == "Hotel"

def test_wifi_connecting_ignores_a_portal_on_the_old_network():
    cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="New")
    nxt = S.transition(cur, on("Hotel", connectivity="portal"))
    assert nxt.state == S.State.WIFI_CONNECTING

def test_ts_connecting_behind_portal_goes_to_portal():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel")
    nxt = S.transition(cur, on(connectivity="portal"))
    assert nxt.state == S.State.PORTAL and nxt.ssid == "Hotel"

def test_ts_connecting_past_timeout_prefers_portal_over_error():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel",
                         updated=time.time() - 120)
    nxt = S.transition(cur, on(connectivity="portal"), stuck_timeout=60.0)
    assert nxt.state == S.State.PORTAL and nxt.error_step is None

@pytest.mark.parametrize("step", ["tailscale not up", "home node offline",
                                  "jellyfin unreachable", "wifi connect timed out", None])
def test_error_goes_to_portal_when_a_portal_is_the_cause(step):
    cur = S.MachineState(state=S.State.ERROR, ssid="Hotel", error_step=step)
    nxt = S.transition(cur, on(connectivity="portal"))
    assert nxt.state == S.State.PORTAL and nxt.ssid == "Hotel" and nxt.error_step is None

def test_error_without_wifi_stays_error():
    cur = S.MachineState(state=S.State.ERROR, error_step="wifi connect timed out")
    assert S.transition(cur, obs(connectivity="portal")).state == S.State.ERROR

def test_expired_portal_session_ready_to_link_lost_to_portal():
    rdy = S.MachineState(state=S.State.READY, ssid="Hotel", **GREEN)
    lost = S.transition(rdy, on(connectivity="portal"))
    assert lost.state == S.State.TS_CONNECTING and lost.error_step == "link lost"
    nxt = S.transition(lost, on(connectivity="portal"))
    assert nxt.state == S.State.PORTAL and nxt.ssid == "Hotel"

def test_entering_portal_restarts_the_clock():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel",
                         updated=time.time() - 30)
    nxt = S.transition(cur, on(connectivity="portal"))
    assert time.time() - nxt.updated < 5


# ---------------------------------------------------------------------------
# state machine: staying in / leaving PORTAL
# ---------------------------------------------------------------------------
def portal(**kw):
    return S.MachineState(state=S.State.PORTAL, ssid="Hotel", connectivity="portal", **kw)

@pytest.mark.parametrize("timeout", [60.0, 0.0])
def test_portal_never_times_out(timeout):
    old = time.time() - LONG_AGO
    nxt = S.transition(portal(updated=old), on(connectivity="portal"), stuck_timeout=timeout)
    assert nxt.state == S.State.PORTAL and nxt.ssid == "Hotel"
    assert nxt.updated == old and nxt.error_step is None

def test_portal_keeps_status_dots_fresh():
    nxt = S.transition(portal(), on(connectivity="portal", ts_up=True, ap_on=True))
    assert nxt.state == S.State.PORTAL
    assert nxt.ts_up is True and nxt.home_online is False and nxt.ap_on is True

def test_portal_wifi_drop_goes_to_picker():
    nxt = S.transition(portal(), obs(connectivity="portal"))
    assert nxt.state == S.State.WIFI_NEEDED and nxt.error_step == "wifi dropped"

def test_portal_wifi_drop_wins_over_a_stale_probe_result():
    nxt = S.transition(portal(), obs(connectivity="full"))
    assert nxt.state == S.State.WIFI_NEEDED

@pytest.mark.parametrize("level", ["full", "limited", "none"])
def test_portal_leaves_for_tailscale_once_the_portal_is_gone(level):
    nxt = S.transition(portal(updated=time.time() - LONG_AGO), on(connectivity=level))
    assert nxt.state == S.State.TS_CONNECTING and nxt.ssid == "Hotel"
    assert nxt.connectivity == level and nxt.error_step is None
    assert time.time() - nxt.updated < 5        # fresh stuck timer for tailscale

def test_portal_goes_ready_when_home_answers_despite_the_probe():
    nxt = S.transition(portal(), on(connectivity="portal", **GREEN))
    assert nxt.state == S.State.READY and nxt.ssid == "Hotel"

def test_portal_goes_ready_when_signed_in_and_all_green_at_once():
    assert S.transition(portal(), on(connectivity="full", **GREEN)).state == S.State.READY

def test_portal_follows_the_active_ssid_on_the_way_out():
    nxt = S.transition(portal(), on("Other", connectivity="full"))
    assert nxt.state == S.State.TS_CONNECTING and nxt.ssid == "Other"


# ---------------------------------------------------------------------------
# state machine: what must NOT become PORTAL
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("level", ["full", "limited", "none"])
@pytest.mark.parametrize("start", [S.State.SPLASH, S.State.WIFI_SCAN, S.State.WIFI_NEEDED,
                                   S.State.WIFI_CONNECTING, S.State.TS_CONNECTING])
def test_no_portal_without_a_portal_probe_result(start, level):
    nxt = S.transition(S.MachineState(state=start, ssid="Hotel"), on(connectivity=level))
    assert nxt.state == S.State.TS_CONNECTING and nxt.connectivity == level

@pytest.mark.parametrize("level", ["limited", "none"])
def test_no_internet_still_times_out_to_error(level):
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel",
                         updated=time.time() - 120)
    nxt = S.transition(cur, on(connectivity=level), stuck_timeout=60.0)
    assert nxt.state == S.State.ERROR and nxt.error_step == "tailscale not up"

@pytest.mark.parametrize("level", ["limited", "none"])
def test_error_screen_stays_without_a_portal(level):
    cur = S.MachineState(state=S.State.ERROR, ssid="Hotel", error_step="tailscale not up")
    assert S.transition(cur, on(connectivity=level)).state == S.State.ERROR

def test_portal_probe_does_not_leave_ready_while_green():
    cur = S.MachineState(state=S.State.READY, ssid="Home", **GREEN)
    nxt = S.transition(cur, on("Home", connectivity="portal", **GREEN))
    assert nxt.state == S.State.READY and nxt.connectivity == "portal"

def test_portal_probe_does_not_block_reaching_ready():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    assert S.transition(cur, on("Home", connectivity="portal", **GREEN)).state == S.State.READY

@pytest.mark.parametrize("start", [S.State.SPLASH, S.State.WIFI_SCAN, S.State.WIFI_NEEDED,
                                   S.State.WIFI_CONNECTING, S.State.ERROR])
def test_portal_probe_with_all_green_skips_portal_on_the_way_up(start):
    cur = S.MachineState(state=start, ssid="Home", error_step=None)
    mid = S.transition(cur, on("Home", connectivity="portal", **GREEN))
    assert mid.state == S.State.TS_CONNECTING
    assert S.transition(mid, on("Home", connectivity="portal", **GREEN)).state == S.State.READY

def test_snapshot_carries_connectivity_on_same_state_and_on_change():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    same = S.transition(cur, on("Home", connectivity="limited"))
    assert same.state == cur.state and same.connectivity == "limited"
    changed = S.transition(cur, on("Home", connectivity="portal"))
    assert changed.state == S.State.PORTAL and changed.connectivity == "portal"
    assert S.transition(changed, on("Home")).connectivity == "full"


# ---------------------------------------------------------------------------
# StateMachine actions and poll loop around PORTAL
# ---------------------------------------------------------------------------
def test_force_scan_from_portal_rescans_and_publishes():
    async def run():
        sm = S.StateMachine(observe=lambda: on(connectivity="portal"))
        sm.cur = portal()
        sm.hold_picker = True
        q = sm.subscribe()
        sm.force_scan()
        return sm, q.get_nowait()
    sm, snap = asyncio.run(run())
    assert sm.cur.state == S.State.WIFI_SCAN and sm.hold_picker is False
    assert snap["state"] == S.State.WIFI_SCAN

def test_force_scan_still_ignores_ts_connecting():
    sm = S.StateMachine(observe=lambda: on())
    sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    sm.force_scan()
    assert sm.cur.state == S.State.TS_CONNECTING

def test_poll_loop_boots_into_portal_and_leaves_after_sign_in():
    async def run():
        level = {"v": "portal"}
        sm = S.StateMachine(observe=lambda: on(connectivity=level["v"]), interval=0.005)
        q = sm.subscribe()
        await sm.start()
        first = await asyncio.wait_for(q.get(), 2)
        level["v"] = "full"                       # the user signed in
        second = await asyncio.wait_for(q.get(), 2)
        await sm.stop()
        return first, second
    first, second = asyncio.run(run())
    assert first["state"] == S.State.PORTAL and first["connectivity"] == "portal"
    assert first["ssid"] == "Hotel"
    assert second["state"] == S.State.TS_CONNECTING and second["connectivity"] == "full"

def test_repick_from_portal_holds_the_picker_while_still_connected():
    async def run():
        sm = S.StateMachine(observe=lambda: on(connectivity="portal"), interval=0.005)
        sm.cur = portal()
        sm.repick()
        await sm.start()
        await asyncio.sleep(0.05)
        held = sm.cur
        sm.release_picker()
        await asyncio.sleep(0.05)
        await sm.stop()
        return held, sm.cur
    held, after = asyncio.run(run())
    assert held.state == S.State.WIFI_NEEDED and held.connectivity == "portal"
    assert after.state == S.State.PORTAL        # Back: the portal is still there


# ---------------------------------------------------------------------------
# config: portal_probe_url
# ---------------------------------------------------------------------------
@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    import config as C
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    return tmp_path

def test_config_probe_url_default_matches_the_probe_module():
    import config as C
    assert C.Config().portal_probe_url == conn.DEFAULT_PROBE_URL
    assert C.Config().portal_probe_url.startswith("http://")   # portals need plain HTTP

def test_config_probe_url_defaults_when_file_or_key_absent(cfg_dir):
    import config as C
    assert C.Config.load().portal_probe_url == conn.DEFAULT_PROBE_URL   # no file
    (cfg_dir / "config.yaml").write_text("device_name: box\n")
    assert C.Config.load().portal_probe_url == conn.DEFAULT_PROBE_URL   # no key

@pytest.mark.parametrize("line", ['portal_probe_url: ""', "portal_probe_url:"])
def test_config_explicitly_empty_probe_url_turns_detection_off(cfg_dir, line):
    import config as C
    (cfg_dir / "config.yaml").write_text(line + "\n")
    assert C.Config.load().portal_probe_url == ""

def test_config_probe_url_roundtrip(cfg_dir):
    import config as C
    c = C.Config(portal_probe_url="http://probe.example/generate_204")
    c.save()
    assert "portal_probe_url" in (cfg_dir / "config.yaml").read_text()
    assert C.Config.load().portal_probe_url == "http://probe.example/generate_204"

def test_config_empty_probe_url_survives_a_save(cfg_dir):
    import config as C
    C.Config(portal_probe_url="").save()
    assert C.Config.load().portal_probe_url == ""   # not silently re-enabled


# ---------------------------------------------------------------------------
# WifiManager.connectivity / portal_url
# ---------------------------------------------------------------------------
def test_wifi_connectivity_empty_url_is_full_without_probing(monkeypatch):
    from wifi import WifiManager
    calls = []
    monkeypatch.setattr(conn, "probe", lambda *a, **k: calls.append(a) or "portal")
    assert WifiManager().connectivity("") == "full" and calls == []

@pytest.mark.parametrize("level", ["full", "portal", "limited", "none"])
def test_wifi_connectivity_delegates_to_the_probe(monkeypatch, level):
    from wifi import WifiManager
    calls = []
    monkeypatch.setattr(conn, "probe", lambda url, *a, **k: calls.append(url) or level)
    assert WifiManager().connectivity("http://probe.test/204") == level
    assert calls == ["http://probe.test/204"]

def test_wifi_portal_url_is_the_probe_url():
    from wifi import WifiManager
    assert WifiManager().portal_url("http://probe.test/204") == "http://probe.test/204"


# ---------------------------------------------------------------------------
# CdpSink.navigate / current_url
# ---------------------------------------------------------------------------
class _FakeWs:
    closed = False
    async def close(self):
        self.closed = True

def _sink(monkeypatch, rpc, reconnect=False):
    from pointer import CdpSink
    s = CdpSink()
    s._ws = _FakeWs()
    connects = []
    async def connect():
        connects.append(1)
        if reconnect:
            s._ws = _FakeWs()
        return reconnect
    monkeypatch.setattr(s, "_rpc", rpc)
    monkeypatch.setattr(s, "connect", connect)
    return s, connects

def test_cdp_navigate_true_when_chrome_accepts(monkeypatch):
    sent = []
    async def rpc(method, params=None):
        sent.append((method, params))
        return {"frameId": "x"}
    s, _ = _sink(monkeypatch, rpc)
    assert asyncio.run(s.navigate("http://portal.test/")) is True
    assert sent == [("Page.navigate", {"url": "http://portal.test/"})]

def test_cdp_navigate_true_even_when_the_page_fails_to_load(monkeypatch):
    # a blocked URL lands on Chrome's error page: the tab still navigated
    async def rpc(method, params=None):
        return {"frameId": "x", "errorText": "net::ERR_NAME_NOT_RESOLVED"}
    s, _ = _sink(monkeypatch, rpc)
    assert asyncio.run(s.navigate("http://portal.test/")) is True

def test_cdp_navigate_false_when_chrome_refuses(monkeypatch):
    async def rpc(method, params=None):
        return {}
    s, _ = _sink(monkeypatch, rpc)
    assert asyncio.run(s.navigate("http://portal.test/")) is False

def test_cdp_navigate_false_and_socket_closed_when_rpc_raises(monkeypatch):
    async def rpc(method, params=None):
        raise ConnectionError("socket gone")
    s, connects = _sink(monkeypatch, rpc)
    ws = s._ws
    assert asyncio.run(s.navigate("http://portal.test/")) is False
    assert ws.closed is True and s._ws is None
    assert connects == [1]                       # one reconnect attempt, no loop

def test_cdp_navigate_retries_once_after_a_dropped_socket(monkeypatch):
    answers = [ConnectionError("stale socket"), {"frameId": "x"}]
    async def rpc(method, params=None):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    s, connects = _sink(monkeypatch, rpc, reconnect=True)
    assert asyncio.run(s.navigate("http://portal.test/")) is True
    assert connects == [1] and answers == []

def test_cdp_navigate_false_when_chrome_is_not_there(monkeypatch):
    called = []
    async def rpc(method, params=None):
        called.append(method)
        return {"frameId": "x"}
    s, _ = _sink(monkeypatch, rpc)
    s._ws = None
    assert asyncio.run(s.navigate("http://portal.test/")) is False and called == []

class _Resp:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()
    def read(self):
        return self._raw
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False

def test_cdp_current_url_is_the_first_page_target(monkeypatch):
    import pointer as P
    asked = []
    def urlopen(url, timeout=None):
        asked.append(url)
        return _Resp([{"type": "service_worker", "url": "chrome://sw"},
                      {"type": "page", "url": "http://hotel.test/login"},
                      {"type": "page", "url": "http://other.test/"}])
    monkeypatch.setattr(P.urllib.request, "urlopen", urlopen)
    assert P.CdpSink(port=9333).current_url() == "http://hotel.test/login"
    assert asked == ["http://127.0.0.1:9333/json/list"]

def test_cdp_current_url_none_without_page_or_chrome(monkeypatch):
    import pointer as P
    monkeypatch.setattr(P.urllib.request, "urlopen",
                        lambda url, timeout=None: _Resp([{"type": "browser"}]))
    assert P.CdpSink().current_url() is None
    def refuse(url, timeout=None):
        raise OSError("connection refused")
    monkeypatch.setattr(P.urllib.request, "urlopen", refuse)
    assert P.CdpSink().current_url() is None


# ---------------------------------------------------------------------------
# app level, with fakes for WiFi / Tailscale / the kiosk
# ---------------------------------------------------------------------------
class FakeWifi:
    def __init__(self):
        self.level = "full"          # what the probe would say
        self.probes = []             # probe URLs asked for
        self.active = "Hotel"
        self.last_scan = []
        self.url = "http://hotel.test/login"
        self.ap = False
        self.profiles = {}           # saved NetworkManager profiles: SSID -> names
        self.connects = []           # (ssid, password, save) per connect()
        self.connect_ok = True
        self.ap_starts = 0
        self.leases = frozenset()    # the hotspot's DHCP lease lines
    def ap_leases(self):
        return self.leases
    def connectivity(self, probe_url):
        self.probes.append(probe_url)
        return self.level
    def portal_url(self, probe_url):
        return self.url
    def active_ssid(self):
        return self.active
    def scan(self):
        return list(self.last_scan)
    def is_ap_on(self):
        return self.ap
    def stop_ap(self):
        self.ap = False
        return True
    def start_ap(self):
        self.ap_starts += 1
        self.ap = True
        return True
    def qr_payload(self):
        return "http://192.168.4.1:8080/pair"
    def saved_profiles(self):
        return dict(self.profiles)
    def connect(self, ssid, password="", save=True):
        self.connects.append((ssid, password, save))
        return self.connect_ok


class FakeTs:
    def __init__(self):
        self.up_calls = []
        self.up_ok = True
        self.online = False
        self.login = ""              # what login_state() reports
        self.dns_label = ""          # what self_dns_label() reports
    def login_state(self, data=None):
        return self.login
    def up(self, key):
        self.up_calls.append(key)
        return self.up_ok
    def is_up(self):
        return self.online
    def status_json(self):
        return {}
    def home_online(self, name, data=None):
        return self.online
    def self_ip(self, data=None):
        return "100.64.0.9" if self.online else None
    def self_dns_label(self, data=None):
        return self.dns_label


class FakeCdp:
    def __init__(self):
        self.ok = True
        self.urls = []               # every navigation asked for
        self.url = None              # what current_url() reports
    async def navigate(self, url):
        self.urls.append(url)
        return self.ok
    def current_url(self):
        return self.url


@pytest.fixture
def A(tmp_path, monkeypatch):
    """The app module with every manager and module global replaced by a fake.

    app.py builds its managers (and starts the CEC pump) at import time and
    reads config.yaml: point config at a tmp dir and keep the pump inert for
    the first import, then swap everything through monkeypatch so nothing
    leaks into other tests.
    """
    import config as C
    import input_bridge
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr(input_bridge.CECBackend, "start", lambda self, inject: None)
    monkeypatch.delenv("PIELLYBOX_NO_AUTOCONNECT", raising=False)
    monkeypatch.delenv("PIELLYBOX_HOME_NODE", raising=False)
    import app as mod
    monkeypatch.setattr(mod, "cfg", C.Config(
        portal_probe_url="http://probe.test/generate_204",
        jellyfin_url="http://jellyfin.home.ts.net:8096"))
    monkeypatch.setattr(mod, "wifi", FakeWifi())
    monkeypatch.setattr(mod, "ts", FakeTs())
    monkeypatch.setattr(mod.pointer, "cdp", FakeCdp())
    monkeypatch.setattr(mod, "sm", S.StateMachine(observe=lambda: on()))
    monkeypatch.setattr(mod, "_portal_open", False)
    monkeypatch.setattr(mod, "_loop", None)
    monkeypatch.setattr(mod, "_probe_last", (None, 0.0, "full"))
    monkeypatch.setattr(mod, "_attempt", None)
    monkeypatch.setattr(mod, "_ts_key_tried", None)
    monkeypatch.setattr(mod, "_failed", set())
    monkeypatch.setattr(mod, "_pending_pw", {})
    monkeypatch.setattr(mod, "_unsaved", set())
    monkeypatch.setattr(mod, "_profile_failed", set())
    monkeypatch.setattr(mod, "_connecting", False)
    monkeypatch.setattr(mod, "_try", {"ssid": None, "at": 0.0, "error": ""})
    monkeypatch.setattr(mod, "_bad_password", set())
    monkeypatch.setattr(mod, "_paired_ssid", None)
    monkeypatch.setattr(mod, "_last_input", time.monotonic())
    monkeypatch.setattr(mod, "_ap_since", None)
    monkeypatch.setattr(mod, "_auto_ap_after", 0.0)
    monkeypatch.setattr(mod, "_ap_auto", False)
    monkeypatch.setattr(mod, "_ap_has_known", False)
    monkeypatch.setattr(mod, "_ap_leases0", frozenset())
    monkeypatch.setattr(mod, "_ap_input0", 0.0)
    monkeypatch.setattr(mod, "_ap_used", False)
    monkeypatch.setattr(mod, "_jellyfin_reachable", lambda url: mod.ts.online)
    # pairing (#1): a fresh token file and code per test
    import auth
    monkeypatch.setattr(mod, "auth_store", auth.TokenStore(tmp_path / auth.TOKENS_FILE))
    monkeypatch.setattr(mod, "pairing", auth.Pairing(on_change=mod._pair_changed))
    monkeypatch.setattr(mod, "pair_subs", set())
    monkeypatch.setattr(mod, "_token_sockets", {})
    monkeypatch.setattr(mod, "_pair_overlay_on", False)
    monkeypatch.setattr(mod, "_show_code_at", 0.0)
    monkeypatch.setattr(mod, "PORT", 8080)
    return mod

def in_portal(A):
    A.sm.cur = S.MachineState(state=S.State.PORTAL, ssid="Hotel", connectivity="portal")

def body(resp):
    return json.loads(resp.body)


# -- _connectivity: when to probe -------------------------------------------
def test_connectivity_probes_the_configured_url(A):
    A.wifi.level = "portal"
    assert A._connectivity("Hotel", False) == "portal"
    assert A.wifi.probes == ["http://probe.test/generate_204"]

def test_connectivity_skipped_when_all_green(A):
    A.wifi.level = "portal"
    assert A._connectivity("Hotel", True) == "full" and A.wifi.probes == []

def test_connectivity_skipped_without_an_active_network(A):
    A.wifi.level = "portal"
    assert A._connectivity(None, False) == "full" and A.wifi.probes == []

def test_connectivity_skipped_when_detection_is_off(A):
    A.wifi.level = "portal"
    A.cfg.portal_probe_url = ""
    assert A._connectivity("Hotel", False) == "full" and A.wifi.probes == []

def test_connectivity_caches_a_full_result(A):
    assert [A._connectivity("Hotel", False) for _ in range(3)] == ["full"] * 3
    assert len(A.wifi.probes) == 1

@pytest.mark.parametrize("level", ["portal", "limited", "none"])
def test_connectivity_reprobes_anything_but_full_every_call(A, level):
    A.wifi.level = level
    assert [A._connectivity("Hotel", False) for _ in range(3)] == [level] * 3
    assert len(A.wifi.probes) == 3

def test_connectivity_sees_sign_in_on_the_very_next_call(A):
    A.wifi.level = "portal"
    assert A._connectivity("Hotel", False) == "portal"
    A.wifi.level = "full"
    assert A._connectivity("Hotel", False) == "full"

def test_connectivity_reprobes_after_a_new_attempt(A):
    A._connectivity("Hotel", False)
    A.wifi.level = "portal"
    assert A._connectivity("Hotel", False) == "full"        # still cached
    A._new_attempt()
    assert A._connectivity("Hotel", False) == "portal" and len(A.wifi.probes) == 2

def test_connectivity_cache_is_per_network(A):
    A._connectivity("Home", False)
    A.wifi.level = "portal"
    assert A._connectivity("Hotel", False) == "portal"

def test_connectivity_cache_expires(A):
    A._probe_last = ("Hotel", time.monotonic() - 11, "full")
    A.wifi.level = "portal"
    assert A._connectivity("Hotel", False) == "portal"

def test_all_green_skip_does_not_refresh_the_cache(A):
    A._probe_last = ("Hotel", time.monotonic() - 11, "full")
    A._connectivity("Hotel", True)
    A.wifi.level = "portal"                    # session expired while READY
    assert A._connectivity("Hotel", False) == "portal"


# -- observe() ---------------------------------------------------------------
def test_observe_reports_a_portal(A):
    A.wifi.level = "portal"
    o = A.observe()
    assert o.wifi_connected and o.active_ssid == "Hotel" and o.connectivity == "portal"

def test_observe_does_not_probe_while_everything_is_green(A):
    A.wifi.level = "portal"
    A.ts.online = True
    o = A.observe()
    assert o.connectivity == "full" and o.jellyfin_reachable and A.wifi.probes == []

def test_observe_without_wifi_reports_full_and_does_not_probe(A):
    A.wifi.active = None
    A.wifi.level = "portal"
    o = A.observe()
    assert not o.wifi_connected and o.connectivity == "full" and A.wifi.probes == []

def test_observe_drives_the_state_machine_into_portal_and_out(A):
    A.wifi.level = "portal"
    cur = S.transition(S.MachineState(state=S.State.SPLASH), A.observe())
    assert cur.state == S.State.PORTAL
    A.wifi.level = "full"
    assert S.transition(cur, A.observe()).state == S.State.TS_CONNECTING


# -- tailscale bring-up: don't burn the one-time key behind a portal ---------
def test_bringup_waits_while_behind_a_portal(A):
    A.cfg.ts_auth_key = "tskey-once"
    A._tailscale_bringup(on(connectivity="portal"))
    assert A.ts.up_calls == []
    assert A.cfg.ts_auth_key == "tskey-once" and A._ts_key_tried is None

def test_bringup_uses_the_key_once_the_portal_is_cleared(A):
    A.cfg.ts_auth_key = "tskey-once"
    A._tailscale_bringup(on(connectivity="portal"))
    A._tailscale_bringup(on(connectivity="full"))
    assert A.ts.up_calls == ["tskey-once"]
    assert A.cfg.ts_auth_key == ""                       # single use: cleared...
    import config as C
    assert C.Config.load().ts_auth_key == ""             # ...and saved

def test_bringup_tries_a_failing_key_only_once(A):
    A.cfg.ts_auth_key = "tskey-bad"
    A.ts.up_ok = False
    A._tailscale_bringup(on(connectivity="full"))
    A._tailscale_bringup(on(connectivity="full"))
    assert A.ts.up_calls == ["tskey-bad"] and A.cfg.ts_auth_key == "tskey-bad"

def test_bringup_needs_wifi_and_a_key_and_tailscale_down(A):
    A._tailscale_bringup(on(connectivity="full"))                    # no key
    A.cfg.ts_auth_key = "tskey-once"
    A._tailscale_bringup(obs(connectivity="full"))                   # no wifi
    A._tailscale_bringup(on(connectivity="full", ts_up=True))        # already up
    assert A.ts.up_calls == []

def test_poll_side_effects_skip_bringup_behind_a_portal(A):
    A.cfg.ts_auth_key = "tskey-once"
    A.wifi.level = "portal"
    assert A._observe_with_side_effects().connectivity == "portal"
    assert A.ts.up_calls == []
    A.wifi.level = "full"
    A._observe_with_side_effects()
    assert A.ts.up_calls == ["tskey-once"]


# -- portal_open / portal_close ----------------------------------------------
@pytest.mark.parametrize("state", [s for s in S.State if s != S.State.PORTAL])
def test_portal_open_refuses_outside_portal(A, state):
    A.sm.cur = S.MachineState(state=state, ssid="Hotel")
    assert asyncio.run(A.portal_open()) is False
    assert A.pointer.cdp.urls == [] and A._portal_open is False

def test_portal_open_navigates_the_kiosk_to_the_portal_url(A):
    in_portal(A)
    assert asyncio.run(A.portal_open()) is True
    assert A.pointer.cdp.urls == ["http://hotel.test/login"] and A._portal_open is True

def test_portal_open_asks_wifi_for_the_url_with_the_probe_url(A):
    in_portal(A)
    asked = []
    A.wifi.portal_url = lambda probe_url: asked.append(probe_url) or "http://x.test/"
    asyncio.run(A.portal_open())
    assert asked == ["http://probe.test/generate_204"]

def test_portal_open_leaves_the_flag_when_navigation_fails(A):
    in_portal(A)
    A.pointer.cdp.ok = False
    assert asyncio.run(A.portal_open()) is False and A._portal_open is False

def test_portal_open_without_a_url_does_not_navigate(A):
    in_portal(A)
    A.wifi.url = ""
    assert asyncio.run(A.portal_open()) is False
    assert A.pointer.cdp.urls == [] and A._portal_open is False

def test_portal_close_is_a_noop_success_when_nothing_is_open(A):
    assert asyncio.run(A.portal_close()) is True and A.pointer.cdp.urls == []

def test_portal_close_brings_the_kiosk_home(A):
    A._portal_open = True
    assert asyncio.run(A.portal_close()) is True
    assert A.pointer.cdp.urls == [A.HOME_URL] and A._portal_open is False
    assert A.HOME_URL == f"http://127.0.0.1:{A.PORT}/"

def test_portal_close_keeps_the_flag_when_navigation_fails(A):
    A._portal_open = True
    A.pointer.cdp.ok = False
    assert asyncio.run(A.portal_close()) is False and A._portal_open is True

def test_portal_close_works_in_any_state(A):
    A._portal_open = True
    A.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel")
    assert asyncio.run(A.portal_close()) is True and A._portal_open is False


# -- the keeper: leave the sign-in page when the state leaves PORTAL ---------
class _Stop(Exception):
    pass

def run_keeper(A, monkeypatch, ticks=1, each_tick=None):
    """Run `ticks` iterations of the keeper loop without the real 1 s sleeps."""
    n = {"sleeps": 0}
    real_sleep = asyncio.sleep
    async def fake_sleep(delay):
        n["sleeps"] += 1
        if n["sleeps"] > ticks:
            raise _Stop
        if each_tick:
            each_tick(n["sleeps"])
        await real_sleep(0)
    monkeypatch.setattr(A.asyncio, "sleep", fake_sleep)
    with pytest.raises(_Stop):
        asyncio.run(A._portal_keeper())

@pytest.mark.parametrize("state", [S.State.TS_CONNECTING, S.State.READY,
                                   S.State.WIFI_NEEDED, S.State.WIFI_SCAN,
                                   S.State.WIFI_CONNECTING, S.State.ERROR])
def test_keeper_closes_the_page_once_the_state_leaves_portal(A, monkeypatch, state):
    A._portal_open = True
    A.sm.cur = S.MachineState(state=state, ssid="Hotel")
    run_keeper(A, monkeypatch)
    assert A.pointer.cdp.urls == [A.HOME_URL] and A._portal_open is False

def test_keeper_leaves_the_page_alone_while_in_portal(A, monkeypatch):
    A._portal_open = True
    in_portal(A)
    run_keeper(A, monkeypatch, ticks=3)
    assert A.pointer.cdp.urls == [] and A._portal_open is True

def test_keeper_brings_the_ui_back_when_a_portal_appears_during_jellyfin(A, monkeypatch):
    # session expired while Jellyfin was on screen: the TV must show the portal screen
    in_portal(A)
    A.pointer.cdp.url = "http://jellyfin.home.ts.net:8096/web/index.html"
    run_keeper(A, monkeypatch)
    assert A.pointer.cdp.urls == [A.HOME_URL] and A._portal_open is False

@pytest.mark.parametrize("url", [None, "about:blank", "http://127.0.0.1:8080/",
                                 "http://localhost:8080/"])
def test_keeper_leaves_the_portal_screen_alone(A, monkeypatch, url):
    in_portal(A)
    A.pointer.cdp.url = url
    run_keeper(A, monkeypatch, ticks=2)
    assert A.pointer.cdp.urls == []

def test_portal_open_sets_the_flag_before_navigating(A):
    # otherwise the keeper could see PORTAL + foreign page + flag off, and undo it
    in_portal(A)
    seen = []
    async def navigate(url):
        seen.append(A._portal_open)
        return True
    A.pointer.cdp.navigate = navigate
    assert asyncio.run(A.portal_open()) is True and seen == [True]

def test_keeper_does_nothing_when_no_page_is_open(A, monkeypatch):
    A.sm.cur = S.MachineState(state=S.State.READY, ssid="Hotel")
    run_keeper(A, monkeypatch, ticks=3)
    assert A.pointer.cdp.urls == []

def test_keeper_retries_until_the_kiosk_is_back(A, monkeypatch):
    A._portal_open = True
    A.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel")
    A.pointer.cdp.ok = False
    def tick(i):
        if i == 3:
            A.pointer.cdp.ok = True
    run_keeper(A, monkeypatch, ticks=3, each_tick=tick)
    assert A.pointer.cdp.urls == [A.HOME_URL] * 3 and A._portal_open is False

def test_keeper_survives_a_failing_navigation(A, monkeypatch):
    A._portal_open = True
    A.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel")
    calls = []
    async def boom(url):
        calls.append(url)
        raise RuntimeError("chrome went away")
    A.pointer.cdp.navigate = boom
    run_keeper(A, monkeypatch, ticks=2)
    assert len(calls) == 2                       # still running after the first


# -- remote keys while the sign-in page is on screen -------------------------
@pytest.fixture
def injected(A, monkeypatch):
    got = []
    monkeypatch.setattr(A.input_bridge, "inject_xdotool", got.append)
    return got

def key(name, pressed=True):
    from input_bridge import KeyEvent
    return KeyEvent(name, pressed)

def test_home_key_leaves_the_sign_in_page(A, injected):
    async def run():
        A._loop = asyncio.get_running_loop()
        A._portal_open = True
        await asyncio.to_thread(A._key_sink, key("home"))   # CEC pump is a thread
        for _ in range(200):
            if not A._portal_open:
                break
            await asyncio.sleep(0.005)
    asyncio.run(run())
    assert injected == []                         # swallowed, not sent to the page
    assert A.pointer.cdp.urls == [A.HOME_URL] and A._portal_open is False

def test_home_key_release_is_swallowed_without_a_second_close(A, injected):
    async def run():
        A._loop = asyncio.get_running_loop()
        A._portal_open = True
        A._key_sink(key("home", pressed=False))
        await asyncio.sleep(0.01)
    asyncio.run(run())
    assert injected == [] and A.pointer.cdp.urls == [] and A._portal_open is True

def test_home_key_before_the_loop_is_known_is_swallowed_quietly(A, injected):
    A._portal_open = True
    A._key_sink(key("home"))
    assert injected == [] and A._portal_open is True

@pytest.mark.parametrize("name", ["up", "down", "left", "right", "select", "back", "enter"])
def test_other_keys_reach_the_sign_in_page(A, injected, name):
    A._portal_open = True
    A._key_sink(key(name))
    assert injected == [key(name)] and A.pointer.cdp.urls == []

def test_home_key_passes_through_when_no_page_is_open(A, injected):
    A._key_sink(key("home"))
    A._key_sink(key("up"))
    assert injected == [key("home"), key("up")]

def test_bridge_routes_keys_through_the_portal_aware_sink(A):
    assert A.bridge.sink is A._key_sink


# -- SPA actions, snapshots, phone remote ------------------------------------
def test_action_portal_open_replies_with_a_notice_on_failure(A):
    in_portal(A)
    A.pointer.cdp.ok = False
    reply = asyncio.run(A.handle_action('{"type":"portal_open"}'))
    assert isinstance(reply, dict) and isinstance(reply.get("notice"), str) and reply["notice"]

def test_action_portal_open_outside_portal_replies_with_a_notice(A):
    reply = asyncio.run(A.handle_action('{"type":"portal_open"}'))
    assert "notice" in reply and A.pointer.cdp.urls == []

def test_action_portal_open_is_silent_on_success(A):
    in_portal(A)
    assert asyncio.run(A.handle_action('{"type":"portal_open"}')) is None
    assert A._portal_open is True and A.pointer.cdp.urls == ["http://hotel.test/login"]

def test_action_garbage_is_ignored(A):
    for raw in ("not json", "[1]", '{"type":"nope"}'):
        assert asyncio.run(A.handle_action(raw)) is None

def test_action_rescan_from_portal_shows_a_held_picker(A):
    async def run():
        in_portal(A)
        await A.handle_action('{"type":"rescan"}')
    asyncio.run(run())
    assert A.sm.cur.state == S.State.WIFI_NEEDED and A.sm.hold_picker is True

def test_action_check_again_in_portal_probes_in_place(A):
    # "Check again" must not rescan (that would flash the splash screen)
    async def run():
        in_portal(A)
        A.wifi.level = "portal"
        A._probe_last = ("Hotel", time.monotonic(), "full")
        return await A.handle_action('{"type":"retry"}')
    reply = asyncio.run(run())
    assert A.sm.cur.state == S.State.PORTAL
    assert reply == {"notice": "This network still needs sign-in."}
    assert A._probe_last == (None, 0.0, "full")

def test_action_check_again_says_nothing_once_the_portal_has_cleared(A):
    async def run():
        in_portal(A)
        A.wifi.level = "full"
        return await A.handle_action('{"type":"retry"}')
    assert asyncio.run(run()) is None
    assert A.sm.cur.state == S.State.PORTAL   # the poller moves it on

def test_snap_adds_portal_open_without_touching_the_source(A):
    src = dict(A.sm.cur.__dict__)
    assert A._snap(src)["portal_open"] is False and "portal_open" not in src
    A._portal_open = True
    snap = A._snap(src)
    assert snap["portal_open"] is True and snap["state"] == src["state"]

def test_api_state_carries_portal_open_and_connectivity(A):
    in_portal(A)
    A._portal_open = True
    snap = asyncio.run(A.api_state())
    assert snap["state"] == S.State.PORTAL and snap["connectivity"] == "portal"
    assert snap["portal_open"] is True

def test_phone_remote_can_open_and_close_the_sign_in_page(A):
    in_portal(A)
    assert asyncio.run(A._remote_event({"type": "portal", "action": "open"}, "")) is True
    assert A._portal_open is True
    assert asyncio.run(A._remote_event({"type": "portal", "action": "close"}, "")) is True
    assert A._portal_open is False
    assert A.pointer.cdp.urls == ["http://hotel.test/login", A.HOME_URL]

def test_phone_remote_open_fails_outside_portal(A):
    assert asyncio.run(A._remote_event({"type": "portal", "action": "open"}, "")) is False

def test_phone_remote_home_key_closes_the_sign_in_page(A, injected):
    async def run():
        A._loop = asyncio.get_running_loop()
        A._portal_open = True
        raw = '{"type":"key","key":"home"}'
        ok = await A._remote_event(json.loads(raw), raw)
        for _ in range(200):
            if not A._portal_open:
                break
            await asyncio.sleep(0.005)
        return ok
    assert asyncio.run(run()) is True
    assert injected == [] and A._portal_open is False


# -- adopting a kiosk left on a sign-in page by a previous run ---------------
@pytest.mark.parametrize("url, adopted", [
    ("http://hotel.test/login?next=x", True),
    ("https://portal.example.com/", True),
    ("http://127.0.0.1:8080/", False),                    # the box's own UI
    ("http://localhost:8080/remote", False),
    ("http://jellyfin.home.ts.net:8096/web/index.html", False),   # Jellyfin
    ("about:blank", False),
    ("chrome-error://chromewebdata/", True),   # a sign-in page that failed to load
    ("", False),
    (None, False),                                        # Chrome not answering
])
def test_adopt_kiosk_page(A, url, adopted):
    A.pointer.cdp.url = url
    asyncio.run(A._adopt_kiosk_page())
    assert A._portal_open is adopted

def test_adopted_page_is_closed_by_the_keeper(A, monkeypatch):
    A.pointer.cdp.url = "http://hotel.test/login"
    A.sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Hotel")
    asyncio.run(A._adopt_kiosk_page())
    run_keeper(A, monkeypatch)
    assert A.pointer.cdp.urls == [A.HOME_URL] and A._portal_open is False


# -- HTTP endpoints (called directly: no httpx/TestClient in the dev venv) ----
def test_routes_are_registered(A):
    posts = {r.path for r in A.app.routes if "POST" in getattr(r, "methods", ())}
    assert {"/api/portal/open", "/api/portal/close"} <= posts

def test_api_portal_open_409_outside_portal(A):
    r = asyncio.run(A.api_portal_open())
    assert r.status_code == 409
    assert body(r)["ok"] is False and body(r)["portal_open"] is False

def test_api_portal_open_200_in_portal(A):
    in_portal(A)
    r = asyncio.run(A.api_portal_open())
    assert r.status_code == 200 and body(r) == {"ok": True, "portal_open": True}

def test_api_portal_open_502_when_the_kiosk_cannot_navigate(A):
    in_portal(A)
    A.pointer.cdp.ok = False
    r = asyncio.run(A.api_portal_open())
    assert r.status_code == 502 and body(r) == {"ok": False, "portal_open": False}

def test_api_portal_close_200_when_nothing_is_open(A):
    r = asyncio.run(A.api_portal_close())
    assert r.status_code == 200 and body(r) == {"ok": True, "portal_open": False}

def test_api_portal_close_200_after_open(A):
    in_portal(A)
    asyncio.run(A.api_portal_open())
    r = asyncio.run(A.api_portal_close())
    assert r.status_code == 200 and body(r) == {"ok": True, "portal_open": False}

def test_api_portal_close_502_when_the_kiosk_cannot_navigate(A):
    A._portal_open = True
    A.pointer.cdp.ok = False
    r = asyncio.run(A.api_portal_close())
    assert r.status_code == 502 and body(r) == {"ok": False, "portal_open": True}

def http_request(host="127.0.0.1", headers=None):
    """A Starlette request as a route handler gets it (client + headers).

    No headers given: what the TV's own page sends on a same-origin GET.
    A Host header (127.0.0.1:8080) is added unless one is given.
    """
    from starlette.requests import Request
    if headers is None:
        headers = {"Sec-Fetch-Site": "same-origin"}
    if not any(k.lower() == "host" for k in headers):
        headers = {"Host": "127.0.0.1:8080", **headers}
    return Request({
        "type": "http", "method": "GET", "path": "/", "query_string": b"",
        "client": (host, 50000),
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    })


def test_api_config_remote_url(A, monkeypatch):
    monkeypatch.setattr(A, "_lan_ip", lambda: "10.0.0.7")
    assert asyncio.run(A.api_get_config(http_request()))["remote_url"] == \
        f"http://10.0.0.7:{A.PORT}/remote"
    monkeypatch.setattr(A, "_lan_ip", lambda: None)
    assert asyncio.run(A.api_get_config(http_request()))["remote_url"] is None


# ---------------------------------------------------------------------------
# dev simulation (shim.py + dev/fake_portal.py)
# ---------------------------------------------------------------------------
@pytest.fixture
def sim(monkeypatch):
    """shim.install() with a portal network, zero delays, and everything it
    patches at class level put back afterwards."""
    import shim
    from tailscale import TailscaleManager
    from wifi import WifiManager
    saved = [(cls, dict(vars(cls))) for cls in (WifiManager, TailscaleManager)]
    monkeypatch.setattr(shim, "_T", {"active_at": None, "blocked": False})
    monkeypatch.setattr(shim, "_PORTAL", {"ssids": set(), "cleared": set(), "active": None})
    for k, v in dict(PIELLYBOX_FAKE_WIFI="1", PIELLYBOX_FAKE_TAILSCALE="1",
                     PIELLYBOX_FAKE_PORTAL="Hotel_Guest, CoffeeShop_Guest",
                     FAKE_WIFI_CONNECT_S="0", FAKE_TS_UP_S="0",
                     FAKE_HOME_ONLINE_S="0").items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("PIELLYBOX_FAKE_AP_FILTER", raising=False)
    shim.install()
    try:
        yield shim, WifiManager(port=8080), TailscaleManager()
    finally:
        for cls, attrs in saved:
            for name in set(vars(cls)) - set(attrs):
                delattr(cls, name)
            for name, value in attrs.items():
                if vars(cls).get(name) is not value:
                    setattr(cls, name, value)

def test_sim_lists_the_portal_network_as_open(sim):
    _, w, _ = sim
    aps = {a.ssid: a for a in w.scan()}
    assert "Hotel_Guest" in aps and aps["Hotel_Guest"].secured is False
    assert [a.ssid for a in w.last_scan].count("CoffeeShop_Guest") == 1   # no duplicate
    assert aps["Sky_5G"].secured is True

def test_sim_portal_blocks_until_accepted(sim):
    shim, w, t = sim
    assert w.connect("Hotel_Guest") is True
    assert w.active_ssid() == "Hotel_Guest"
    assert w.connectivity("http://probe.test/") == "portal" and shim.portal_pending()
    assert t.is_up() is False and t.home_online("jellyfin") is False
    assert t.self_ip() is None
    shim.portal_accept()
    assert w.connectivity("http://probe.test/") == "full" and not shim.portal_pending()
    assert t.is_up() is True and t.home_online("jellyfin") is True
    assert t.self_ip() == "100.64.0.9"

def test_sim_portal_expire_puts_the_network_back_behind_the_portal(sim):
    shim, w, t = sim
    w.connect("Hotel_Guest")
    shim.portal_accept()
    shim.portal_expire()
    assert shim.portal_pending() and w.connectivity("http://probe.test/") == "portal"
    assert t.is_up() is False and t.home_online("jellyfin") is False

def test_sim_ordinary_network_has_no_portal(sim):
    shim, w, t = sim
    w.connect("Sky_5G")
    assert w.connectivity("http://probe.test/") == "full" and not shim.portal_pending()
    assert t.is_up() is True
    shim.portal_expire()                          # nothing to expire here
    assert t.is_up() is True

def test_sim_portal_url_points_at_the_dev_sign_in_page(sim):
    _, w, _ = sim
    assert w.portal_url("http://probe.test/") == "http://127.0.0.1:8080/dev/portal"

def test_sim_drives_the_real_state_machine_through_the_portal(sim):
    shim, w, t = sim
    def look():
        up = t.is_up()
        return obs(wifi_connected=w.active_ssid() is not None, active_ssid=w.active_ssid(),
                   ts_up=up, home_online=t.home_online("jellyfin"), jellyfin_reachable=up,
                   connectivity=w.connectivity("http://probe.test/"))
    w.connect("Hotel_Guest")
    cur = S.transition(S.MachineState(state=S.State.WIFI_CONNECTING, ssid="Hotel_Guest"), look())
    assert cur.state == S.State.PORTAL
    shim.portal_accept()
    cur = S.transition(cur, look())
    assert cur.state == S.State.READY
    shim.portal_expire()
    cur = S.transition(S.transition(cur, look()), look())
    assert cur.state == S.State.PORTAL

def test_sim_without_fake_portal_env_adds_nothing(sim, monkeypatch):
    shim, _, _ = sim
    monkeypatch.setenv("PIELLYBOX_FAKE_PORTAL", "")
    assert shim.portal_ssids() == set()
    monkeypatch.setenv("PIELLYBOX_FAKE_PORTAL", " A ,B,, ")
    assert shim.portal_ssids() == {"A", "B"}

def test_sim_leaves_the_real_managers_untouched_afterwards():
    # guards the fixture above: test_core.py relies on the real classes
    from tailscale import TailscaleManager
    from wifi import WifiManager
    for cls in (WifiManager, TailscaleManager):
        for name, fn in vars(cls).items():
            if callable(fn):
                assert getattr(fn, "__module__", cls.__module__) == cls.__module__, name


class _FormRequest:
    def __init__(self, raw: bytes):
        self._raw = raw
    async def body(self):
        return self._raw

@pytest.fixture
def portal_pages(sim, monkeypatch):
    """dev/fake_portal.py mounted on a throwaway app; returns its endpoints."""
    from fastapi import FastAPI
    monkeypatch.syspath_prepend(str(ROOT / "dev"))
    import fake_portal
    app = FastAPI()
    fake_portal.mount(app)
    routes = {(r.path, m): r.endpoint for r in app.routes
              for m in getattr(r, "methods", ())}
    shim, w, _ = sim
    w.connect("Hotel_Guest")
    return shim, routes

def test_dev_portal_page_shows_the_form_until_signed_in(portal_pages):
    shim, routes = portal_pages
    page = routes[("/dev/portal", "GET")]
    assert "<form" in asyncio.run(page())
    shim.portal_accept()
    html = asyncio.run(page())
    assert "<form" not in html and "You are connected" in html

@pytest.mark.parametrize("form", [b"", b"room=&terms=yes", b"room=101"])
def test_dev_portal_rejects_an_incomplete_form(portal_pages, form):
    shim, routes = portal_pages
    html = asyncio.run(routes[("/dev/portal/accept", "POST")](_FormRequest(form)))
    assert "class=err" in html and shim.portal_pending()

def test_dev_portal_accept_and_expire(portal_pages):
    shim, routes = portal_pages
    html = asyncio.run(routes[("/dev/portal/accept", "POST")](
        _FormRequest(b"room=101&terms=yes")))
    assert "You are connected" in html and not shim.portal_pending()
    r = asyncio.run(routes[("/dev/portal/expire", "POST")]())
    assert json.loads(r.body) == {"ok": True, "pending": True} and shim.portal_pending()


# ---------------------------------------------------------------------------
# jellyfin_address and Edit server
# ---------------------------------------------------------------------------
def test_edit_server_keeps_the_pin_for_the_same_host(A):
    A.cfg.jellyfin_url = "https://jellyfin.lab.example"
    A.cfg.jellyfin_address = "100.117.0.26"
    asyncio.run(A.api_put_config(A.ConfigPayload(jellyfin_url="https://jellyfin.lab.example/")))
    assert A.cfg.jellyfin_address == "100.117.0.26"


def test_edit_server_drops_the_pin_when_the_host_changes(A):
    A.cfg.jellyfin_url = "https://jellyfin.lab.example"
    A.cfg.jellyfin_address = "100.117.0.26"
    asyncio.run(A.api_put_config(A.ConfigPayload(jellyfin_url="http://media.example:8096")))
    assert (A.cfg.jellyfin_url, A.cfg.jellyfin_address) == ("http://media.example:8096", "")

