"""Unit tests for PiellyBox's platform-agnostic core.

Run (from the repo root):  python -m pytest tests -q
No hardware needed: nmcli/tailscale/cec are tested as pure parsers / with _run stubbed.
"""
import sys
from pathlib import Path

# make the control_app dir importable regardless of where pytest is run from
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "control_app"))

import state as S
from wifi import parse_nmcli_scan, parse_nmcli_active, WifiAp
from input_bridge import CECBackend, KeyEvent, parse_remote_message


# ---------------------------------------------------------------------------
# nmcli scan parser
# ---------------------------------------------------------------------------
def test_parse_nmcli_scan_orders_and_filters():
    out = "\n".join([
        ":75:WPA2:2412 MHz",          # empty SSID -> dropped
        "HomeOffice:88:WPA2:5180 MHz",
        "CafeFree:40::2437 MHz",       # open network: SECURITY is empty
        "Hotel_Guest:62:WPA1 WPA2:5220 MHz",
        "HomeOffice:51:WPA2:2412 MHz", # same SSID, weaker BSSID -> merged
        "bad:xx:WPA2:2412 MHz",        # bad signal -> dropped
    ])
    aps = parse_nmcli_scan(out)
    assert [a.ssid for a in aps] == ["HomeOffice", "Hotel_Guest", "CafeFree"]
    assert aps[0].signal == 88 and aps[0].secured
    assert aps[1].secured is True
    assert aps[2].secured is False

def test_parse_nmcli_handles_escaped_colons():
    # nmcli -t escapes ':' inside values as '\\:'
    aps = parse_nmcli_scan("Cafe\\:Free:40::2437 MHz")
    assert [a.ssid for a in aps] == ["Cafe:Free"] and aps[0].secured is False
    assert parse_nmcli_active("no:Other\nyes:Cafe\\:Free") == "Cafe:Free"
    assert parse_nmcli_active("no:Other") is None

def test_scan_uses_real_nmcli_fields_and_caches_for_ap_mode(monkeypatch):
    import subprocess
    from wifi import WifiManager
    w = WifiManager()
    calls = []
    hostapd = {"state": "inactive"}
    def fake_run(*cmd, timeout=30):
        if cmd[:2] == ("systemctl", "is-active"):
            return subprocess.CompletedProcess(cmd, 0, hostapd["state"] + "\n", "")
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "Home:80:WPA2:5180 MHz\n", "")
    monkeypatch.setattr(w, "is_available", lambda: True)
    monkeypatch.setattr(w, "_run", fake_run)
    assert [a.ssid for a in w.scan()] == ["Home"]
    assert "SSID,SIGNAL,SECURITY,FREQ" in calls[0]   # SECURE is not an nmcli field
    # a single radio can't scan while it is the hotspot: serve the cached list
    hostapd["state"] = "active"
    w._ap_state = None  # past the per-poll cache
    calls.clear()
    assert [a.ssid for a in w.scan()] == ["Home"] and calls == []

def test_start_ap_reports_failure(monkeypatch):
    import subprocess
    from wifi import WifiManager
    w = WifiManager()
    monkeypatch.setattr(w, "is_available", lambda: True)
    monkeypatch.setattr(w, "_run", lambda *c, timeout=30: subprocess.CompletedProcess(c, 0, "", ""))
    def priv(*cmd, timeout=30):
        rc = 1 if cmd[:2] == ("systemctl", "start") else 0
        return subprocess.CompletedProcess(cmd, rc, "", "")
    monkeypatch.setattr(w, "_run_priv", priv)
    assert w.start_ap() is False and w.is_ap_on() is False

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
    # must carry the port the control app really listens on
    assert p == "http://192.168.4.1:8080/pair"
    assert WifiManager(ap_ip="192.168.4.1", port=80).qr_payload() == "http://192.168.4.1/pair"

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
def test_cec_parse_traffic_frames_from_a_real_tv():
    # verbatim from `cec-client -t p -d 8` on a Pi 4 + a real TV: the TV (0)
    # sends User Control Pressed (0x44) / Released (0x45) to us (4)
    p = CECBackend.parse_line
    assert p("TRAFFIC: [           27457]\t>> 04:44:01") == KeyEvent("up", True)
    assert p("TRAFFIC: [           27732]\t>> 04:45") == KeyEvent("", False)
    assert p("TRAFFIC: [           29374]\t>> 04:44:03").key == "left"
    assert p("TRAFFIC: [           30040]\t>> 04:44:04").key == "right"
    assert p("TRAFFIC: [           30531]\t>> 04:44:02").key == "down"
    assert p("TRAFFIC: [           31219]\t>> 04:44:00").key == "select"


def test_cec_parse_ignores_everything_but_received_key_frames():
    p = CECBackend.parse_line
    # our own transmissions (<<), other opcodes, and noise
    assert p("TRAFFIC: [             827]\t<< 4f:84:20:00:04") is None
    assert p("TRAFFIC: [            2090]\t>> 04:9f") is None          # get CEC version
    assert p("TRAFFIC: [            3156]\t>> 0f:80:00:00:20:00") is None  # routing change
    assert p("TRAFFIC: [            1695]\t>> 04:46") is None          # give OSD name
    assert p("TRAFFIC: [            9332]\t<< 40:44:01") is None       # we never press
    assert p("waiting for input") is None
    # a pressed frame with a code we don't map (F5; the colour keys F1-F4 are
    # mapped since the return key can be one of them)
    assert p("TRAFFIC: [ 1]\t>> 04:44:75") is None


def test_cec_ui_command_map():
    p = lambda code: CECBackend.parse_line(f"TRAFFIC: [ 1]\t>> 04:44:{code:02x}")
    for code, name in [(0x00, "select"), (0x01, "up"), (0x02, "down"),
                       (0x03, "left"), (0x04, "right"), (0x09, "home"),
                       (0x0D, "back"), (0x91, "back"), (0x44, "play"),
                       (0x46, "pause"), (0x45, "stop"), (0x25, "5")]:
        assert p(code) == KeyEvent(name, True), hex(code)


def test_cec_parse_named_debug_lines_still_work():
    # libcec's DEBUG-level text (log level 16), accepted too
    p = CECBackend.parse_line
    assert p("DEBUG:   [   12345]\tkey pressed: up (1)") == KeyEvent("up", True)
    assert p("DEBUG:   [   12470]\tkey released: up (1)") == KeyEvent("up", False)
    assert p("DEBUG:   [   13000]\tkey pressed: exit (d)").key == "back"
    assert p("DEBUG:   [   13000]\tkey pressed: root menu (9)").key == "home"
    assert p("DEBUG:   [   13000]\tkey pressed: F1 (blue) (71)") is None


def test_fake_cec_emits_what_the_parser_reads():
    import subprocess, sys as _sys
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run([_sys.executable, str(root / "dev" / "fake-cec.py"),
                          "up", "select", "back", "home"],
                         capture_output=True, text=True, check=True).stdout
    evs = [CECBackend.parse_line(l) for l in out.splitlines()]
    assert [e.key for e in evs if e and e.pressed] == ["up", "select", "back", "home"]


def test_cec_client_is_started_as_a_playback_device(monkeypatch):
    import input_bridge
    seen = {}

    import io
    b = CECBackend()

    class P:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            seen["stdin"] = kw.get("stdin")
            self.stdin = io.StringIO()
            seen["proc"] = self
            self.stdout = iter(())
            b._stopping.set()   # one spawn, then stop instead of respawning

    monkeypatch.setattr(input_bridge.shutil, "which", lambda c: "/usr/bin/cec-client")
    monkeypatch.setattr(input_bridge.subprocess, "Popen", P)
    b._pump(lambda ev: None)
    assert seen["cmd"] == ["cec-client", "-t", "p", "-o", "PiellyBox", "-d", "8"]
    # stdin stays a pipe, and the first command claims the active source:
    # TVs only forward remote keys to the active source (seen on a real TV)
    assert seen["stdin"] == input_bridge.subprocess.PIPE
    assert seen["proc"].stdin.getvalue() == "as\n"


def test_cec_send_is_safe_when_cec_client_is_gone():
    b = CECBackend()
    assert b.send("as") is False          # never started

    class Dead:
        class stdin:
            @staticmethod
            def write(_):
                raise BrokenPipeError
            @staticmethod
            def flush():
                pass
    b._proc = Dead()
    assert b.send("as") is False

def test_cec_backend_pumps_on_a_thread_and_stops():
    import sys as _sys, time as _t
    got = []
    b = CECBackend(cec_cmd=[_sys.executable, "-c",
                            "print('TRAFFIC: [ 1]\\t>> 04:44:02', flush=True)"])
    b.start(got.append)
    for _ in range(100):
        if got:
            break
        _t.sleep(0.05)
    b.stop()
    assert got and got[0] == KeyEvent("down", True)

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

def test_ready_and_link_lost_keep_ssid():
    cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
    rdy = S.transition(cur, obs(wifi_connected=True, active_ssid="Home",
                                ts_up=True, home_online=True, jellyfin_reachable=True))
    assert rdy.state == S.State.READY and rdy.ssid == "Home"
    lost = S.transition(rdy, obs(wifi_connected=True, active_ssid="Home"))
    assert lost.state == S.State.TS_CONNECTING and lost.ssid == "Home"

def test_splash_falls_through_to_picker_when_known_net_never_connects():
    import time as _t
    fresh = S.MachineState(state=S.State.SPLASH)
    assert S.transition(fresh, obs(known_in_range=["Home"])).state == S.State.SPLASH
    stale = S.MachineState(state=S.State.SPLASH, updated=_t.time() - 120)
    assert S.transition(stale, obs(known_in_range=["Home"]),
                        stuck_timeout=60.0).state == S.State.WIFI_NEEDED

def test_wifi_connecting_waits_for_the_requested_network():
    # re-pick while online: the old network is still active for a moment
    cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="New")
    assert S.transition(cur, obs(wifi_connected=True, active_ssid="Old")).state \
        == S.State.WIFI_CONNECTING
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="New"))
    assert nxt.state == S.State.TS_CONNECTING and nxt.ssid == "New"

def test_error_screen_stays_until_the_failed_step_recovers():
    cur = S.MachineState(state=S.State.ERROR, ssid="Home", error_step="tailscale not up")
    nxt = S.transition(cur, obs(wifi_connected=True, active_ssid="Home", ts_up=True))
    assert nxt.state == S.State.ERROR and nxt.error_step == "home node offline"
    ok = S.transition(cur, obs(wifi_connected=True, active_ssid="Home", ts_up=True,
                               home_online=True, jellyfin_reachable=True))
    assert ok.state == S.State.TS_CONNECTING

def test_repick_holds_the_picker_while_online():
    import asyncio
    async def run():
        sm = S.StateMachine(observe=lambda: obs(wifi_connected=True, active_ssid="Home"),
                            interval=0.01)
        sm.cur = S.MachineState(state=S.State.TS_CONNECTING, ssid="Home")
        sm.repick()
        await sm.start()
        await asyncio.sleep(0.1)
        held = sm.cur.state
        sm.release_picker()
        await asyncio.sleep(0.1)
        await sm.stop()
        return held, sm.cur.state
    held, after = asyncio.run(run())
    assert held == S.State.WIFI_NEEDED and after == S.State.TS_CONNECTING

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

def test_config_tolerates_null_sections_and_garbage(tmp_path, monkeypatch):
    import config as C
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", path)
    path.write_text("setup_ap:\ntailscale:\nknown_networks:\n  Home:\n")
    c = C.Config.load()
    assert c.setup_ap_ssid == "PiellyBox-Setup" and c.known_networks["Home"].password == ""
    # truncated / malformed file: boot on defaults, keep the evidence
    path.write_text("jellyfin_url: [unterminated\n")
    assert C.Config.load().jellyfin_url == C.Config().jellyfin_url
    assert (tmp_path / "config.yaml.corrupt").exists()

def test_config_save_is_atomic_and_private(tmp_path, monkeypatch):
    import config as C, os, stat
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    C.Config().add_network("Home", "s3cret")
    assert [p.name for p in tmp_path.iterdir()] == ["config.yaml"]  # no temp left
    assert stat.S_IMODE(os.stat(tmp_path / "config.yaml").st_mode) == 0o600
    assert C.Config.load().known_networks["Home"].password == "s3cret"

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

def test_self_dns_name_is_the_whole_magicdns_name():
    from tailscale import TailscaleManager
    t = TailscaleManager()
    assert (t.self_dns_name({"Self": {"DNSName": "PiellyBox-1.tailnet-name.ts.net."}})
            == "piellybox-1.tailnet-name.ts.net")
    assert t.self_dns_name({"Self": {}}) == ""
    assert t.self_dns_name({}) == ""

def test_self_ip_none_when_offline():
    from tailscale import TailscaleManager
    t = TailscaleManager()
    assert t.self_ip({}) is None
    assert t.self_ip({"Self": {"TailscaleIPs": []}}) is None


def test_home_online_matches_real_status_json_shape():
    from tailscale import TailscaleManager
    t = TailscaleManager()
    data = {"Peer": {
        "k1": {"HostName": "jellyfin", "DNSName": "jellyfin.tail1234.ts.net.", "Online": True},
        "k2": {"HostName": "jellyfin-old", "DNSName": "jellyfin-old.tail1234.ts.net.", "Online": True},
        "k3": {"HostName": "nas", "DNSName": "nas.tail1234.ts.net.", "Online": False},
    }}
    assert t.home_online("jellyfin", data) is True
    assert t.home_online("Jellyfin.tail1234.ts.net", data) is True
    assert t.home_online("nas", data) is False        # known but offline
    assert t.home_online("jelly", data) is False      # no substring matches
    assert t.home_online("jellyfin", {}) is False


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
    from pointer import CdpSink

    s = CdpSink()
    s._mods = {"shift", "ctrl"}
    assert s._mod_bits() == 10  # CDP: shift=8 | ctrl=2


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
    assert down["modifiers"] == 8  # shift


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


def test_xdotool_wheel_repeats_the_right_button(monkeypatch):
    import asyncio
    import subprocess as sp
    from pointer import XdoSink

    x = XdoSink()
    x._ok = True
    calls = []
    monkeypatch.setattr(sp, "run", lambda cmd, **kw: calls.append(list(cmd)))
    asyncio.run(x.wheel(0, 0, 360))    # down
    asyncio.run(x.wheel(0, 0, -120))   # up
    assert calls == [["xdotool", "click", "--repeat", "3", "5"],
                     ["xdotool", "click", "--repeat", "1", "4"]]


def test_cdp_keys_are_specials():
    from pointer import CDP_KEYS
    assert {"Backspace", "Enter", "Tab"} <= CDP_KEYS


# ---------------------------------------------------------------------------
# setup hotspot config: rendered from config.yaml (single source of truth)
# ---------------------------------------------------------------------------
def test_apconf_renders_hostapd_and_dnsmasq_from_config():
    import apconf
    from config import Config
    c = Config(setup_ap_ssid="Box Setup", setup_ap_passphrase="longenough",
               setup_ap_ip="10.9.8.1", setup_ap_interface="wlan1",
               setup_ap_channel=11, wifi_country="es")
    h = apconf.render_hostapd(c).splitlines()
    assert "interface=wlan1" in h and "ssid=Box Setup" in h and "channel=11" in h
    assert "country_code=ES" in h
    assert "wpa=2" in h and "wpa_passphrase=longenough" in h
    d = apconf.render_dnsmasq(c).splitlines()
    assert "interface=wlan1" in d
    assert "dhcp-range=10.9.8.50,10.9.8.150,255.255.255.0,12h" in d
    assert "dhcp-option=3,10.9.8.1" in d

def test_apconf_open_hotspot_and_validation():
    import pytest
    import apconf
    from config import Config
    open_ap = apconf.render_hostapd(Config(setup_ap_passphrase=""))
    assert "wpa" not in open_ap
    for bad in (dict(setup_ap_passphrase="short"),
                dict(setup_ap_ssid="x\nwpa=0"),          # no config injection
                dict(setup_ap_ssid="s" * 33),
                dict(setup_ap_ip="not-an-ip"),
                dict(setup_ap_interface="wlan0; rm"),
                dict(setup_ap_channel=36),
                dict(wifi_country="USA")):
        with pytest.raises(ValueError):
            apconf.render_hostapd(Config(**bad))

def test_apconf_up_writes_private_files(tmp_path, monkeypatch):
    import os, stat
    import apconf
    from config import Config
    monkeypatch.setattr(apconf, "RUN_DIR", tmp_path / "run")
    calls = []
    monkeypatch.setattr(apconf, "_sh", lambda *c: calls.append(c) or 0)
    assert apconf.up(Config()) == 0
    assert stat.S_IMODE(os.stat(tmp_path / "run" / "hostapd.conf").st_mode) == 0o600
    assert (tmp_path / "run" / "dnsmasq.conf").exists()
    assert ("ip", "addr", "replace", "192.168.4.1/24", "dev", "wlan0") in calls
    assert ("nmcli", "device", "set", "wlan0", "managed", "no") in calls

def test_example_config_is_valid_and_matches_defaults(tmp_path, monkeypatch):
    # the shipped example must load, render, and agree with the code defaults
    import shutil
    import apconf
    import config as C
    root = Path(__file__).resolve().parents[1]
    shutil.copy(root / "config" / "config.example.yaml", tmp_path / "config.yaml")
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    c = C.Config.load()
    # no shared hotspot passphrase in the example: each load generates one
    assert c.ap_passphrase_source == "generated"
    assert c == C.Config(setup_ap_passphrase=c.setup_ap_passphrase)
    apconf.render_hostapd(c); apconf.render_dnsmasq(c)

def test_config_roundtrips_hotspot_and_country(tmp_path, monkeypatch):
    import config as C
    monkeypatch.setattr(C, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    c = C.Config(setup_ap_interface="wlan1", setup_ap_channel=3, wifi_country="DE",
                 setup_ap_passphrase="")
    c.save()
    assert C.Config.load() == c

def test_image_preseed_writes_loadable_config(tmp_path, monkeypatch):
    import importlib.util
    import config as C
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("preseed", root / "scripts" / "lib" / "preseed.py")
    preseed = importlib.util.module_from_spec(spec); spec.loader.exec_module(preseed)
    for k, v in dict(JELLYFIN_URL="http://media:8096/", JELLYFIN_ADDRESS="100.64.0.7",
                     HOME_NODE="media",
                     TS_AUTHKEY="tskey-abc", WIFI_COUNTRY="es",
                     WIFI_SSID='My "Net": 5G', WIFI_PASSWORD="p@ss: #1").items():
        monkeypatch.setenv(k, v)
    out = preseed.render_config((root / "config" / "config.example.yaml").read_text())
    (tmp_path / "config.yaml").write_text(out)
    monkeypatch.setattr(C, "CONFIG_PATH", tmp_path / "config.yaml")
    c = C.Config.load()
    assert (c.jellyfin_url, c.home_node, c.ts_auth_key, c.wifi_country) == \
        ("http://media:8096", "media", "tskey-abc", "ES")
    assert c.jellyfin_address == "100.64.0.7"
    assert c.known_networks['My "Net": 5G'].password == "p@ss: #1"
    assert 'psk=p@ss: #1' in preseed.render_nm_keyfile()

def test_wifi_connect_reuses_saved_profile(monkeypatch):
    import subprocess
    from wifi import WifiManager
    w = WifiManager()
    monkeypatch.setattr(w, "is_available", lambda: True)
    calls = []
    def priv(*cmd, timeout=30):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(w, "_run_priv", priv)
    assert w.connect("Home", "pw") is True
    from wifi import nm_wrapper
    assert calls == [(nm_wrapper(), "up", "Home")]  # no delete/recreate


def test_piellybox_config_restarts_the_app_on_a_box_with_many_units(tmp_path):
    """Regression: `systemctl list-unit-files | grep -q` under pipefail was
    false on a real Pi (systemctl dies of SIGPIPE once grep has matched), so
    `set`/`setup` silently skipped the control-app restart."""
    import os
    import subprocess
    repo = Path(__file__).resolve().parents[1]
    fake = tmp_path / "bin"
    fake.mkdir()
    log = tmp_path / "systemctl.log"
    (fake / "systemctl").write_text(f"""#!/bin/sh
echo "$*" >> {log}
case "$1" in
  list-unit-files)
    echo "piellybox-control.service enabled enabled"
    i=0; while [ $i -lt 20000 ]; do echo "other-$i.service static -"; i=$((i+1)); done ;;
  is-active) [ "$3" = piellybox-control.service ] ;;
esac
""")
    # the script falls back to `python3`: make that one the test's (has pyyaml)
    (fake / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "config.yaml").write_text((repo / "config/config.example.yaml").read_text())
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}",
           "PIELLYBOX_CONFIG_DIR": str(cfg)}
    p = subprocess.run(
        ["bash", str(repo / "scripts/piellybox-config"), "set", "home_node", "media"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert p.returncode == 0, p.stderr
    assert "restart piellybox-control.service" in log.read_text()
    assert "no systemd service here" not in p.stdout


def test_install_writes_valid_chromium_kiosk_policy():
    """The managed-policy JSON is a heredoc in install.sh: it must parse, and
    keep the prompts a kiosk cannot dismiss turned off."""
    import json
    import re
    src = (Path(__file__).resolve().parents[1] / "scripts" / "install.sh").read_text()
    m = re.search(r"policies/managed/piellybox\.json <<'EOF'\n(.*?)\nEOF\n", src, re.S)
    assert m, "policy heredoc not found in install.sh"
    pol = json.loads(m.group(1))
    assert pol["PasswordManagerEnabled"] is False
    assert pol["AutofillAddressEnabled"] is False
    assert pol["DefaultNotificationsSetting"] == 2


def test_cdp_enter_carries_a_carriage_return(monkeypatch):
    """Enter must carry text "\\r": that keypress is what activates a focused
    button/link (the phone D-pad's OK) and submits a form (keyboard ⏎)."""
    import asyncio
    from pointer import CdpSink

    s = CdpSink()
    sent = []

    async def fake_send(method, params):
        sent.append(params)

    monkeypatch.setattr(s, "_send", fake_send)
    s._ws = object()
    asyncio.run(s.key("Enter"))
    assert sent[0]["type"] == "keyDown" and sent[0]["text"] == "\r"
    assert sent[0]["code"] == "Enter" and sent[0]["windowsVirtualKeyCode"] == 13


def test_cdp_arrow_keys_carry_codes_and_no_text(monkeypatch):
    """D-pad arrows: Jellyfin's keyboard navigation reads key/keyCode."""
    import asyncio
    from pointer import CdpSink

    s = CdpSink()
    sent = []

    async def fake_send(method, params):
        sent.append(params)

    monkeypatch.setattr(s, "_send", fake_send)
    s._ws = object()
    for k, vk in (("ArrowUp", 38), ("ArrowDown", 40), ("ArrowLeft", 37), ("ArrowRight", 39)):
        sent.clear()
        asyncio.run(s.key(k))
        assert [e["type"] for e in sent] == ["keyDown", "keyUp"]
        assert sent[0]["key"] == k and sent[0]["windowsVirtualKeyCode"] == vk
        assert "text" not in sent[0]


def test_install_sets_up_hdmi_sound():
    """HDMI sound on the Pi needs a sound server (Chromium on plain ALSA played
    nothing over HDMI on real hardware) and the headphone jack's card gone."""
    src = (Path(__file__).resolve().parents[1] / "scripts" / "install.sh").read_text()
    for pkg in ("pipewire", "pipewire-pulse", "wireplumber"):
        assert f" {pkg}" in src
    assert "dtparam=audio=off" in src
    assert "asound.conf" not in src   # no hand-written ALSA config
    # outputs start at full level (WirePlumber's default is 40%)
    assert "device.routes.default-sink-volume = 1.0" in src
