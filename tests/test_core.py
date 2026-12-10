"""Unit tests for PiellyBox's platform-agnostic core.

Run:  cd src/control_app && python -m pytest -q
No hardware needed: nmcli/tailscale/cec are mocked or tested as pure parsers.
"""
import sys, types
from pathlib import Path

# make the control_app dir importable regardless of where pytest is run from
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "control_app"))

import state as S
from wifi import parse_nmcli_scan, WifiAp
from input_bridge import CECBackend, KeyEvent, parse_remote_message


# ---------------------------------------------------------------------------
# nmcli scan parser
# ---------------------------------------------------------------------------
def test_parse_nmcli_scan_orders_and_filters():
    out = "\n".join([
        ":75:yes:2412",          # empty SSID -> dropped
        "HomeOffice:88:yes:5180",
        "CafeFree:40:no:2437",
        "Hotel_Guest:62:yes:5220",
        "bad:xx:yes:2412",       # bad signal -> dropped
    ])
    aps = parse_nmcli_scan(out)
    assert [a.ssid for a in aps] == ["HomeOffice", "Hotel_Guest", "CafeFree"]
    assert aps[0].signal == 88 and aps[0].secured
    assert aps[2].secured is False

def test_bars():
    assert WifiAp("x", 90, True).bars == 4
    assert WifiAp("x", 70, True).bars == 3
    assert WifiAp("x", 50, True).bars == 2
    assert WifiAp("x", 10, True).bars == 1
    assert WifiAp("x", 0, True).bars == 0

def test_qr_payload_is_scannable_url():
    # a phone camera must be able to open this — plain http URL, no custom scheme
    from wifi import WifiManager
    p = WifiManager(ap_ssid="PiellyBox-Setup", ap_ip="192.168.4.1").qr_payload()
    assert p == "http://192.168.4.1/pair"

def test_ap_mode_state_tracking():
    # is_available() False (no nmcli in CI) — but state tracking must still work
    from wifi import WifiManager
    w = WifiManager()
    assert w.is_ap_on() is False
    w._ap_on = True  # simulate start_ap side effect
    assert w.is_ap_on() is True


# ---------------------------------------------------------------------------
# CEC key parsing
# ---------------------------------------------------------------------------
def test_cec_parse_line():
    p = CECBackend.parse_line
    assert p("[<0.0>] Key pressed: 0x46 (up)").key == "up"
    assert p("noise 0x47 here").key == "down"
    assert p("[<1.2>] CEC key released: 0x4B").pressed is False
    assert p("unrelated line") is None
    # a code not in the map -> ignored
    assert p("0x99 something") is None

def test_cec_map_covers_dpad_and_select():
    for code, name in [(0x46,"up"),(0x47,"down"),(0x48,"right"),
                       (0x49,"left"),(0x4B,"select"),(0x4A,"back")]:
        ev = CECBackend.parse_line(f"key 0x{code:02X}")
        assert ev is not None and ev.key == name


# ---------------------------------------------------------------------------
# web-remote message parsing (the future project's seam)
# ---------------------------------------------------------------------------
def test_remote_key_message():
    ev = parse_remote_message('{"type":"key","key":"up","pressed":true}')
    assert ev == KeyEvent(key="up", pressed=True)

def test_remote_mouse_is_not_a_key_event_yet():
    assert parse_remote_message('{"type":"mouse","x":1,"y":2}') is None

def test_remote_garbage():
    assert parse_remote_message("not json") is None


# ---------------------------------------------------------------------------
# state machine transitions (pure)
# ---------------------------------------------------------------------------
def obs(**kw):
    base = dict(wifi_connected=False, active_ssid=None, known_in_range=[],
                ts_up=False, home_online=False, jellyfin_reachable=False)
    base.update(kw)
    return S.Observation(**base)

def test_boot_to_ts_when_wifi_up():
    cur = S.MachineState(state=S.State.SPLASH)
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home"))
    assert nxt.state == S.State.TS_CONNECTING and nxt.ssid == "Home"

def test_boot_no_known_net_goes_to_picker():
    cur = S.MachineState(state=S.State.SPLASH)
    assert S.transition(cur, obs()).state == S.State.WIFI_NEEDED

def test_ready_when_all_green():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home",
                                ts_up=True, home_online=True, jellyfin_reachable=True))
    assert nxt.state == S.State.READY

def test_ready_drops_to_ts_when_link_lost():
    cur = S.MachineState(state=S.State.READY, ssid="Home")
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home", ts_up=False))
    assert nxt.state == S.State.TS_CONNECTING and nxt.error_step == "link lost"

def test_ts_connecting_wifi_drop_goes_to_picker():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    assert S.transition(cur, obs(wifi_connected=False)).state == S.State.WIFI_NEEDED

def test_error_recovers_when_wifi_back():
    cur = S.MachineState(state=S.State.ERROR)
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Back"))
    assert nxt.state == S.State.TS_CONNECTING

def test_ts_connecting_stuck_times_out_to_error():
    import time as _t
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home",
                         updated=_t.time() - 120)
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home"),
                       stuck_timeout=60.0)
    assert nxt.state == S.State.ERROR and nxt.error_step == "tailscale not up"

def test_ts_connecting_stuck_names_home_offline_step():
    import time as _t
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home",
                         updated=_t.time() - 120)
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home", ts_up=True),
                       stuck_timeout=60.0)
    assert nxt.state == S.State.ERROR and nxt.error_step == "home node offline"

def test_wifi_connecting_stuck_times_out_to_error():
    import time as _t
    cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="Home",
                         updated=_t.time() - 120)
    nxt = S.transition(cur, obs(), stuck_timeout=60.0)
    assert nxt.state == S.State.ERROR and nxt.error_step == "wifi connect timed out"

def test_stuck_within_timeout_stays_put():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home"),
                       stuck_timeout=60.0)
    assert nxt.state == S.State.TS_CONNECTING

def test_snapshot_carried_on_same_state():
    # no state change, but the UI must still see updated dots
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home",
                                ts_up=True))
    assert nxt.state == cur.state
    assert nxt.ts_up is True and nxt.home_online is False

def test_ready_snapshot_all_green():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home",
                                ts_up=True, home_online=True, jellyfin_reachable=True))
    assert nxt.state == S.State.READY
    assert nxt.ts_up and nxt.home_online and nxt.jellyfin_reachable

def test_stamped_state_keeps_entry_time():
    import time as _t
    old = _t.time() - 50
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home", updated=old)
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home"),
                       stuck_timeout=60.0)
    assert nxt.updated == old  # timeout clock is based on state entry, not polls

def test_banner_fields_carried_on_transition():
    # ts_ip + jellyfin_url ride every transition (the top banner reads them)
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home",
                                ts_up=True, ts_ip="100.64.0.9",
                                jellyfin_url="http://jellyfin.home.ts.net:8096"))
    assert nxt.ts_ip == "100.64.0.9"
    assert nxt.jellyfin_url.startswith("http://")

def test_banner_fields_cleared_when_off_tailnet():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home", ts_ip="100.64.0.9")
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home"))
    assert nxt.ts_ip is None  # no IP assigned yet -> banner must hide


# ---------------------------------------------------------------------------
# config: home_node round-trip (configurable hosts, option 1)
# ---------------------------------------------------------------------------
def test_config_home_node_roundtrip(tmp_path, monkeypatch):
    import config as C
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    c = C.Config()
    c.home_node = "media-server"
    c.jellyfin_url = "http://10.0.0.5:8096"
    c.save()
    loaded = C.Config.load()
    assert loaded.home_node == "media-server"
    assert loaded.jellyfin_url == "http://10.0.0.5:8096"

def test_config_home_node_defaults_when_absent(tmp_path, monkeypatch):
    import config as C
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "nope.yaml")  # no file
    assert C.Config.load().home_node == "jellyfin"


# ---------------------------------------------------------------------------
# TailscaleManager.self_ip (banner fallback URL source)
# ---------------------------------------------------------------------------
def test_self_ip_parses_status_json():
    from tailscale import TailscaleManager
    t = TailscaleManager()
    data = {"Self": {"TailscaleIPs": ["100.64.0.9", "fd7a::9"]}}
    assert t.self_ip(data) == "100.64.0.9"

def test_self_ip_none_when_offline():
    from tailscale import TailscaleManager
    t = TailscaleManager()
    assert t.self_ip({}) is None
    assert t.self_ip({"Self": {"TailscaleIPs": []}}) is None


# ---------------------------------------------------------------------------
# Pointer router (phone-as-mouse): relative->absolute cursor math
# ---------------------------------------------------------------------------
from pointer import PointerRouter

def test_pointer_relative_move_accumulates():
    r = PointerRouter()
    # first move starts from screen center (1280x720 -> 640,360) + deltas
    x, y = r._resolve("move", 100, -50)
    assert (x, y) == (740.0, 310.0)

def test_pointer_move_clamps_to_screen():
    r = PointerRouter()
    x, y = r._resolve("move", 10_000, -10_000)
    assert (x, y) == (r.cdp.screen_w, 0.0)

def test_pointer_click_before_move_is_skipped():
    r = PointerRouter()
    # no position known yet -> dispatch must not fire a sink event
    assert r.dispatch("click", None, None) is False

def test_pointer_click_sets_absolute_position():
    r = PointerRouter()
    x, y = r._resolve("click", 250, 300)
    assert (x, y) == (250.0, 300.0)
    # a tap with no coords reuses the last tracked position
    x2, y2 = r._resolve("click", None, None)
    assert (x2, y2) == (250.0, 300.0)

def test_pointer_wheel_uses_cursor_position():
    r = PointerRouter()
    r._resolve("click", 100, 200)
    x, y = r._resolve("wheel", None, None)
    assert (x, y) == (100.0, 200.0)


# -- virtual keyboard ---------------------------------------------------------
def test_cdp_key_mod_bits():
    import asyncio
    from pointer import CdpSink

    s = CdpSink()
    s._mods = {"shift", "ctrl"}
    assert s._mod_bits() == 6  # shift=2 | ctrl=4


def test_cdp_key_builds_dispatch_params(monkeypatch):
    """CdpSink.key must emit a full keyDown+keyUp cycle with code + vk."""
    import asyncio
    from pointer import CdpSink

    s = CdpSink()
    sent = []

    async def fake_send(method, params):
        sent.append((method, params))

    monkeypatch.setattr(s, "_send", fake_send)
    s._ws = object()  # pretend connected (fake_send never touches it)
    asyncio.run(s.key("A", text="A", pressed=True, mods=("shift",)))
    assert len(sent) == 2
    m1, down = sent[0]
    m2, up = sent[1]
    assert m1 == m2 == "Input.dispatchKeyEvent"
    assert down["type"] == "keyDown" and up["type"] == "keyUp"
    assert down["key"] == "A" and down["text"] == "A"
    assert down["code"] == "KeyA" and down["windowsVirtualKeyCode"] == 65
    assert down["modifiers"] == 2  # shift


def test_cdp_key_backspace_cycle(monkeypatch):
    """Backspace sends no text but carries code Backspace + vk 8."""
    import asyncio
    from pointer import CdpSink

    s = CdpSink()
    sent = []

    async def fake_send(method, params):
        sent.append(params)

    monkeypatch.setattr(s, "_send", fake_send)
    s._ws = object()
    asyncio.run(s.key("Backspace"))
    assert len(sent) == 2
    assert sent[0]["code"] == "Backspace" and sent[0]["windowsVirtualKeyCode"] == 8
    assert "text" not in sent[0]
    assert sent[1]["type"] == "keyUp"


def test_akey_falls_back_to_xdotool(monkeypatch):
    """When CDP is down, a printable key types via xdotool."""
    import asyncio
    from pointer import PointerRouter

    r = PointerRouter()

    class _DeadCdp:
        async def key(self, *a, **k):
            return False

    monkeypatch.setattr(r, "cdp", _DeadCdp())
    r.xdo._ok = True  # pretend xdotool exists (host may not have it)

    calls = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))

    import subprocess as sp
    monkeypatch.setattr(sp, "run", fake_run)
    ok = asyncio.run(r.akey("A", text="A"))
    assert ok is True
    assert any(c[:2] == ["xdotool", "type"] for c in calls)


def test_cdp_keys_are_specials():
    from pointer import CDP_KEYS
    assert {"Backspace", "Enter", "Tab"} <= CDP_KEYS
