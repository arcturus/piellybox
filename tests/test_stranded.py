"""Never stranded (#14) and a per-device hotspot passphrase (#4).

Run (from the repo root):  python -m pytest tests -q
Every systemctl / nmcli call is mocked: Python through monkeypatched
_run/_run_priv or a fake WifiManager, shell scripts through stub commands put
first on PATH.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "control_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import state as S
from test_portal import A, http_request, obs, on  # noqa: F401 — A is a fixture
from wifi import WifiAp

PASS_RE = re.compile(r"^[abcdefghjkmnpqrstuvwxyz23456789]{4}(-[abcdefghjkmnpqrstuvwxyz23456789]{4}){2}$")


def cp(cmd, rc=0, out="", err=""):
    return subprocess.CompletedProcess(cmd, rc, out, err)


@pytest.fixture
def C(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.yaml")
    return config


def file_passphrase(path):
    import yaml
    return (yaml.safe_load(Path(path).read_text()).get("setup_ap") or {}).get("passphrase")


# ---------------------------------------------------------------------------
# #4: the generator
# ---------------------------------------------------------------------------
def test_generated_passphrase_shape_and_alphabet():
    import apconf
    import config as C
    seen = set()
    for _ in range(300):
        p = C.generate_passphrase()
        assert PASS_RE.match(p), p
        assert len(p) == 14 and len(p.replace("-", "")) >= 12
        assert not set(p) & set("0oO1lIi")            # no look-alikes
        assert C._ap_pass(p) == p                      # config's 8-63 ASCII rule
        apconf.validate(C.Config(setup_ap_passphrase=p))
        seen.add(p)
    assert len(seen) == 300                            # never a shared value


def test_generator_uses_the_cryptographic_source(monkeypatch):
    import secrets
    import config as C
    picks = []
    monkeypatch.setattr(secrets, "choice", lambda seq: picks.append(seq) or seq[0])
    assert C.generate_passphrase() == "aaaa-aaaa-aaaa"
    assert len(picks) == 12 and set(picks) == {C.PASSPHRASE_ALPHABET}


def test_config_without_a_passphrase_has_its_own(C):
    a, b = C.Config.load(), C.Config.load()           # no file at all
    assert a.ap_passphrase_source == b.ap_passphrase_source == "generated"
    assert a.setup_ap_passphrase != b.setup_ap_passphrase
    assert PASS_RE.match(a.setup_ap_passphrase)
    C.CONFIG_PATH.write_text("setup_ap:\n  ssid: Mine\n")
    c = C.Config.load()
    assert c.ap_passphrase_source == "generated" and c.errors == []
    c.save()
    d = C.Config.load()
    assert d.ap_passphrase_source == "file"
    assert d.setup_ap_passphrase == c.setup_ap_passphrase and d.setup_ap_ssid == "Mine"


# ---------------------------------------------------------------------------
# #4: install / upgrade (ensure_ap_passphrase, apconf.py ensure-passphrase)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text, action, kept", [
    ("setup_ap:\n  ssid: X\n", "generated", None),
    ("jellyfin_url: http://m:8096\n", "generated", None),
    ("setup_ap:\n  passphrase: my-own-secret\n", "kept", "my-own-secret"),
    ("setup_ap:\n  passphrase: ''\n", "open", ""),
    ("setup_ap:\n  passphrase:\n", "open", None),       # empty line = open, as before
    ("setup_ap:\n  passphrase: piellyboxsetup\n", "replaced_default", None),
    ("setup_ap:\n  passphrase: short\n", "generated", None),   # unusable
    ("setup_ap: [a]\n", "generated", None),                    # not a section
])
def test_ensure_ap_passphrase(C, text, action, kept):
    C.CONFIG_PATH.write_text(text + "other_key: 1\n")
    c = C.Config.load()
    assert C.ensure_ap_passphrase(c) == action
    after = C.CONFIG_PATH.read_text()
    assert "other_key: 1" in after                     # unknown keys survive
    pw = C.Config.load().setup_ap_passphrase
    if action in ("kept", "open"):
        assert C.CONFIG_PATH.read_text() == text + "other_key: 1\n"   # untouched
        assert pw == (kept or "")
    else:
        assert PASS_RE.match(pw) and file_passphrase(C.CONFIG_PATH) == pw
        assert pw == c.setup_ap_passphrase
        # running it again (install.sh re-run) keeps it
        assert C.ensure_ap_passphrase(C.Config.load()) == "kept"
        assert C.Config.load().setup_ap_passphrase == pw


def test_unusable_passphrase_is_reported_without_its_value(C):
    C.CONFIG_PATH.write_text("setup_ap:\n  passphrase: short\n")
    c = C.Config.load()
    assert len(c.errors) == 1 and "setup_ap.passphrase" in c.errors[0]
    assert "short" not in c.errors[0] and c.setup_ap_passphrase not in c.errors[0]
    assert "generated" in c.errors[0]


def test_save_keeps_the_files_owner(C, monkeypatch):
    C.CONFIG_PATH.write_text("setup_ap:\n  ssid: X\n")
    st = os.stat(C.CONFIG_PATH)
    chowns, by_name = [], []
    # on the open file, never by name (a name in that directory may be a link)
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: chowns.append((u, g)))
    monkeypatch.setattr(os, "chown", lambda p, u, g: by_name.append(p))
    C.Config.load().save()
    assert chowns == [(st.st_uid, st.st_gid)] and by_name == []


def _apconf(cfg_dir, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "src/control_app/apconf.py"), *args],
        env={**os.environ, "PIELLYBOX_CONFIG_DIR": str(cfg_dir)},
        capture_output=True, text=True, timeout=60)


def test_apconf_ensure_passphrase_logs_without_the_value(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("setup_ap:\n  passphrase: piellyboxsetup\n")
    p = _apconf(tmp_path, "ensure-passphrase")
    assert p.returncode == 0, p.stderr
    new = file_passphrase(cfg)
    assert "old shared default" in p.stdout and new not in p.stdout + p.stderr
    p = _apconf(tmp_path, "ensure-passphrase")
    assert "kept" in p.stdout and file_passphrase(cfg) == new
    cfg.write_text("setup_ap:\n  passphrase: ''\n")
    p = _apconf(tmp_path, "ensure-passphrase")
    assert "open hotspot" in p.stdout and file_passphrase(cfg) == ""


def test_apconf_up_saves_a_generated_passphrase_it_renders(C, tmp_path, monkeypatch):
    import apconf
    monkeypatch.setattr(apconf, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(apconf, "_sh", lambda *c: 0)
    C.CONFIG_PATH.write_text("setup_ap:\n  ssid: X\n")
    assert apconf.up(C.Config.load()) == 0
    pw = file_passphrase(C.CONFIG_PATH)
    assert PASS_RE.match(pw)
    assert f"wpa_passphrase={pw}\n" in (tmp_path / "run" / "hostapd.conf").read_text()


def test_app_start_saves_a_passphrase_for_this_box(tmp_path):
    (tmp_path / "config.yaml").write_text("jellyfin_url: http://m:8096\n")
    code = ("import sys; sys.path.insert(0, 'src/control_app'); "
            "import input_bridge; input_bridge.CECBackend.start = lambda s, i: None; "
            "import app; print(app.cfg.setup_ap_passphrase)")
    p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                       timeout=60, env={**os.environ, "PIELLYBOX_CONFIG_DIR": str(tmp_path)})
    assert p.returncode == 0, p.stderr[-2000:]
    pw = p.stdout.strip().splitlines()[-1]
    assert PASS_RE.match(pw) and file_passphrase(tmp_path / "config.yaml") == pw
    assert pw not in p.stderr                              # not in the log
    assert "jellyfin_url: http://m:8096" in (tmp_path / "config.yaml").read_text()


def test_no_shared_default_left_in_the_tree():
    hits = []
    for top in ("src", "config", "scripts"):
        for f in (ROOT / top).rglob("*"):
            if "__pycache__" in f.parts or not f.is_file():
                continue
            if "piellyboxsetup" in f.read_text(errors="ignore"):
                hits.append(f.relative_to(ROOT).as_posix())
    # only as the old value that the upgrade path looks for
    assert hits == ["src/control_app/config.py"]
    src = (ROOT / "src/control_app/config.py").read_text()
    assert src.count("piellyboxsetup") == 1
    assert 'OLD_SHARED_PASSPHRASE = "piellyboxsetup"' in src


def test_image_preseed_bakes_no_passphrase(tmp_path, monkeypatch, C):
    import importlib.util
    spec = importlib.util.spec_from_file_location("preseed", ROOT / "scripts/lib/preseed.py")
    preseed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(preseed)
    monkeypatch.setenv("JELLYFIN_URL", "http://m:8096")
    out = preseed.render_config((ROOT / "config/config.example.yaml").read_text())
    C.CONFIG_PATH.write_text(out)
    assert file_passphrase(C.CONFIG_PATH) is None
    # so each card flashed from it makes its own on first boot
    a, b = C.Config.load(), C.Config.load()
    assert a.ap_passphrase_source == "generated" and a.setup_ap_passphrase != b.setup_ap_passphrase


def test_install_generates_the_passphrase_before_validating():
    src = (ROOT / "scripts/install.sh").read_text()
    ensure = src.index("apconf.py\" ensure-passphrase")
    assert src.index("pip\" install --quiet -r") < ensure          # needs the venv
    assert ensure < src.index("apconf.py\" print")                 # before validation
    sudoers = src[src.index("piellybox ALL=(root)"):src.index("EOF", src.index("piellybox ALL=(root)"))]
    assert "ensure-passphrase" not in sudoers and "passphrase" not in sudoers


# ---------------------------------------------------------------------------
# #4: piellybox-config
# ---------------------------------------------------------------------------
def _pbconfig(tmp_path, *args, hostapd_active=False):
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    active = "exit 0" if hostapd_active else '[ "$3" = piellybox-control.service ]'
    (fake / "systemctl").write_text(
        f'#!/bin/sh\necho "systemctl $*" >> {log}\n'
        'case "$1" in list-unit-files) echo "piellybox-control.service enabled";; '
        f'is-active) {active};; esac\n')
    (fake / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    cfg = tmp_path / "cfg"
    cfg.mkdir(exist_ok=True)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}", "PIELLYBOX_CONFIG_DIR": str(cfg)}
    p = subprocess.run(["bash", str(ROOT / "scripts/piellybox-config"), *args],
                       env=env, capture_output=True, text=True, timeout=60)
    return p, cfg, (log.read_text() if log.exists() else "")


def test_piellybox_config_new_ap_passphrase(tmp_path, C):
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.yaml").write_text("setup_ap:\n  passphrase: old-one-123\n")
    p, cfg, calls = _pbconfig(tmp_path, "new-ap-passphrase")
    assert p.returncode == 0, p.stderr
    new = file_passphrase(cfg / "config.yaml")
    assert PASS_RE.match(new) and new in p.stdout
    assert "restart piellybox-control.service" in calls
    assert "restart piellybox-hostapd" not in calls        # no hotspot up
    # the app reads it like any other value
    C.CONFIG_PATH.write_text((cfg / "config.yaml").read_text())
    assert C.Config.load().setup_ap_passphrase == new


def test_piellybox_config_restarts_a_running_hotspot(tmp_path):
    p, cfg, calls = _pbconfig(tmp_path, "new-ap-passphrase", hostapd_active=True)
    assert p.returncode == 0, p.stderr
    assert "systemctl restart piellybox-hostapd.service" in calls
    p, cfg, calls = _pbconfig(tmp_path, "set", "home_node", "media", hostapd_active=True)
    assert calls.count("restart piellybox-hostapd") == 1   # only from the first run


def test_piellybox_config_alphabet_matches_the_app():
    import config as C
    src = (ROOT / "scripts/piellybox-config").read_text()
    assert f'ALPHABET = "{C.PASSPHRASE_ALPHABET}"' in src


def test_piellybox_config_show_and_hotspot_timers(tmp_path):
    p, cfg, _ = _pbconfig(tmp_path, "show")
    assert "none yet" in p.stdout and "open hotspot" not in p.stdout
    assert "ap_auto_start : 60 s" in p.stdout and "ap_idle_stop  : 600 s" in p.stdout
    p, cfg, _ = _pbconfig(tmp_path, "set", "ap_auto_start", "30")
    assert p.returncode == 0, p.stderr
    import yaml
    assert yaml.safe_load((cfg / "config.yaml").read_text())["setup_ap"]["auto_start"] == 30
    p, cfg, _ = _pbconfig(tmp_path, "set", "ap_idle_stop", "soon")
    assert p.returncode != 0 and "seconds" in p.stderr
    p, cfg, _ = _pbconfig(tmp_path, "set", "ap_passphrase", "")
    p, cfg, _ = _pbconfig(tmp_path, "show")
    assert "(open hotspot)" in p.stdout


def test_config_reads_the_hotspot_timers(C):
    C.CONFIG_PATH.write_text("setup_ap:\n  auto_start: 0\n  idle_stop: '120'\n")
    c = C.Config.load()
    assert (c.setup_ap_auto_start, c.setup_ap_idle_stop) == (0, 120) and c.errors == []
    C.CONFIG_PATH.write_text("setup_ap:\n  auto_start: -5\n")
    c = C.Config.load()
    assert c.setup_ap_auto_start == 60 and "setup_ap.auto_start" in c.errors[0]


# ---------------------------------------------------------------------------
# #4: the WiFi-join QR
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("ssid, pw, want", [
    ("PiellyBox-Setup", "k7wq-3hzp-c9ma", "WIFI:T:WPA;S:PiellyBox-Setup;P:k7wq-3hzp-c9ma;;"),
    ('My;Box,"x":1\\', 'p;a,s:s"\\w', 'WIFI:T:WPA;S:My\\;Box\\,\\"x\\"\\:1\\\\;P:p\\;a\\,s\\:s\\"\\\\w;;'),
    ("Café Box", "pässword", "WIFI:T:WPA;S:Café Box;P:pässword;;"),
    ("Open", "", "WIFI:T:nopass;S:Open;;"),
])
def test_wifi_join_payload_escaping(ssid, pw, want):
    from wifi import wifi_join_payload
    assert wifi_join_payload(ssid, pw) == want


def _unescape_fields(payload):
    """A reader's view: split on unescaped ';', then undo the escapes."""
    body = payload[len("WIFI:"):]
    parts = re.split(r"(?<!\\);", body)
    out = {}
    for part in parts:
        if ":" in part:
            k, v = part.split(":", 1)
            out[k] = re.sub(r"\\(.)", r"\1", v)
    return out


def test_wifi_join_payload_round_trips():
    import config as C
    from wifi import wifi_join_payload
    for ssid in ("a;b", "x:y", 'q"', "back\\slash", "Box-Setup"):
        pw = C.generate_passphrase()
        f = _unescape_fields(wifi_join_payload(ssid, pw))
        assert (f["S"], f["P"], f["T"]) == (ssid, pw, "WPA")


# ---------------------------------------------------------------------------
# #4 open question: the passphrase only for the local kiosk
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("host, headers, gets_it", [
    ("127.0.0.1", {"Sec-Fetch-Site": "same-origin"}, True),    # the TV's fetch
    ("127.0.0.1", {"Origin": "http://127.0.0.1:8080", "Sec-Fetch-Site": "same-origin"}, True),
    ("127.0.0.1", {"Origin": "http://localhost:8080"}, True),
    ("::1", {"Sec-Fetch-Site": "same-origin", "Host": "[::1]:8080"}, True),
    ("::ffff:127.0.0.1", {"Sec-Fetch-Site": "same-origin"}, True),
    ("127.0.0.1", {"Host": "127.0.0.1:8080"}, False),          # a local program (#1)
    ("127.0.0.1", {"Sec-Fetch-Site": "none"}, False),          # typed into the address bar
    ("127.0.0.1", {"Origin": "http://hotel-portal.test"}, False),   # sign-in page in the kiosk
    ("127.0.0.1", {"Sec-Fetch-Site": "cross-site"}, False),
    ("127.0.0.1", {"Sec-Fetch-Site": "same-site"}, False),
    ("127.0.0.1", {"Origin": "null"}, False),
    ("127.0.0.1", {"Origin": "http://127.0.0.1:9999"}, False),
    # DNS rebinding: a page whose own name now points at 127.0.0.1
    ("127.0.0.1", {"Sec-Fetch-Site": "same-origin", "Host": "evil.test:8080"}, False),
    ("127.0.0.1", {"Origin": "http://127.0.0.1:8080", "Host": "evil.test:8080"}, False),
    # an SSH tunnel to another port is not the kiosk
    ("127.0.0.1", {"Origin": "http://127.0.0.1:18080", "Host": "127.0.0.1:18080"}, False),
    ("192.168.4.57", {"Sec-Fetch-Site": "same-origin"}, False),  # a phone on the hotspot
    ("192.168.4.57", {"Origin": "http://127.0.0.1:8080"}, False),
    ("100.64.0.3", {"Sec-Fetch-Site": "same-origin"}, False),   # the tailnet
])
def test_api_config_passphrase_only_for_the_kiosk(A, monkeypatch, host, headers, gets_it):
    monkeypatch.setattr(A, "PORT", 8080)
    A.cfg.setup_ap_passphrase = "k7wq-3hzp-c9ma"
    out = asyncio.run(A.api_get_config(http_request(host, headers)))
    assert ("ap_passphrase" in out) is gets_it
    assert "k7wq-3hzp-c9ma" not in json.dumps(out) or gets_it
    assert out["ap_open"] is False and out["ap_ssid"] == A.cfg.setup_ap_ssid


def asgi_get(app, path, host="192.168.4.57", headers=None):
    """GET through the whole ASGI app (routing, middleware), no httpx needed."""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
             "query_string": b"", "root_path": "", "client": (host, 50000),
             "server": ("192.168.4.1", 8080),
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
    out = {"status": None, "body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")
    asyncio.run(app(scope, receive, send))
    return out["status"], out["body"]


def test_api_config_over_http_from_another_host_has_no_passphrase(A):
    A.cfg.setup_ap_passphrase = "k7wq-3hzp-c9ma"
    phone = {"Host": "192.168.4.1:8080"}
    status, body = asgi_get(A.app, "/api/config", headers=phone)   # not paired (#1)
    assert status == 401 and b"k7wq" not in body
    token = A.auth_store.issue()
    paired = dict(phone, Authorization="Bearer " + token)
    status, body = asgi_get(A.app, "/api/config", headers=paired)  # a paired phone
    assert status == 200 and "ap_passphrase" not in json.loads(body)
    assert b"k7wq" not in body
    assert asgi_get(A.app, "/api/qr/hotspot", headers=paired)[0] == 403
    kiosk = {"Sec-Fetch-Site": "same-origin", "Host": "127.0.0.1:8080"}
    status, body = asgi_get(A.app, "/api/config", host="127.0.0.1", headers=kiosk)
    assert json.loads(body)["ap_passphrase"] == "k7wq-3hzp-c9ma"
    assert asgi_get(A.app, "/api/qr/hotspot", host="127.0.0.1", headers=kiosk)[0] == 200
    # a local program (no browser headers) is not the kiosk
    assert asgi_get(A.app, "/api/qr/hotspot", host="127.0.0.1",
                    headers={"Host": "127.0.0.1:8080"})[0] == 403


def test_hotspot_qr_for_the_kiosk(A, monkeypatch):
    made = []
    real = A.qrcode.make
    monkeypatch.setattr(A.qrcode, "make", lambda text: made.append(text) or real(text))
    A.cfg.setup_ap_ssid, A.cfg.setup_ap_passphrase = "Box;1", "k7wq-3hzp-c9ma"
    r = asyncio.run(A.api_qr_hotspot(http_request("127.0.0.1", {"Sec-Fetch-Site": "same-origin"})))
    assert r.status_code == 200 and r.body[:8] == b"\x89PNG\r\n\x1a\n"
    assert made == ["WIFI:T:WPA;S:Box\\;1;P:k7wq-3hzp-c9ma;;"]
    r = asyncio.run(A.api_qr_hotspot(http_request("127.0.0.1", {"Sec-Fetch-Site": "cross-site"})))
    assert r.status_code == 403 and len(made) == 1


def test_open_hotspot_is_said_and_has_a_nopass_qr(A, monkeypatch):
    A.cfg.setup_ap_passphrase = ""
    out = asyncio.run(A.api_get_config(http_request()))
    assert out["ap_open"] is True and out["ap_passphrase"] == ""
    made = []
    real = A.qrcode.make
    monkeypatch.setattr(A.qrcode, "make", lambda text: made.append(text) or real(text))
    asyncio.run(A.api_qr_hotspot(http_request()))
    assert made == [f"WIFI:T:nopass;S:{A.cfg.setup_ap_ssid};;"]


def test_tv_page_shows_passphrase_and_join_qr():
    html = (ROOT / "src/control_app/static/index.html").read_text()
    for needle in ('id="pair-join-qr"', "/api/qr/hotspot", 'id="pair-pass"', "ap_open",
                   'class="pass"', "Join this box", "Open the setup page"):
        assert needle in html, needle
    assert "/api/qr?text='+encodeURIComponent(c.ap_passphrase" not in html


# ---------------------------------------------------------------------------
# #14: hotspot state from systemd
# ---------------------------------------------------------------------------
@pytest.fixture
def H(monkeypatch):
    """A WifiManager on a box where systemctl says what `units` hold."""
    from wifi import WifiManager
    w = WifiManager()
    w.units = {"piellybox-hostapd.service": "inactive"}
    w.runs, w.privs = [], []

    def run(*cmd, timeout=30):
        w.runs.append(cmd)
        if cmd[:2] == ("systemctl", "is-active"):
            st = w.units.get(cmd[2], "inactive")
            return cp(cmd, 0 if st == "active" else 3, st + "\n")
        return cp(cmd, 0, "")

    def priv(*cmd, timeout=30):
        w.privs.append(cmd)
        if cmd[:2] == ("systemctl", "start"):
            w.units[cmd[2]] = "active"
        if cmd[:2] == ("systemctl", "stop"):
            w.units[cmd[2]] = "inactive"
        return cp(cmd, 0)

    monkeypatch.setattr(w, "is_available", lambda: True)
    monkeypatch.setattr(w, "_run", run)
    monkeypatch.setattr(w, "_run_priv", priv)
    return w


def _age(w):
    w._ap_state = (w._ap_state[0] - 60, w._ap_state[1]) if w._ap_state else None


@pytest.mark.parametrize("state, on", [
    ("active", True), ("activating", True), ("inactive", False), ("failed", False),
    ("deactivating", False),
])
def test_is_ap_on_asks_systemd(H, state, on):
    H.units["piellybox-hostapd.service"] = state
    assert H.is_ap_on() is on
    assert ("systemctl", "is-active", "piellybox-hostapd.service") in H.runs
    assert not any(c[0] == "sudo" for c in H.runs)


def test_is_ap_on_is_cached_per_poll(H):
    H.is_ap_on()
    H.is_ap_on()
    assert len([c for c in H.runs if "is-active" in c]) == 1
    _age(H)
    H.is_ap_on()
    assert len([c for c in H.runs if "is-active" in c]) == 2


def test_hostapd_that_died_takes_the_tv_off_the_qr(H):
    assert H.start_ap() is True and H.is_ap_on() is True
    H.units["piellybox-hostapd.service"] = "failed"    # hostapd exited (Restart=no)
    _age(H)
    assert H.is_ap_on() is False


def test_stop_ap_after_an_app_restart(H):
    from wifi import WifiManager
    H.units["piellybox-hostapd.service"] = "active"   # left by the previous process
    assert H._ap_on is False and H.is_ap_on() is True
    assert H.stop_ap() is True
    assert ("systemctl", "stop", "piellybox-hostapd.service") in H.privs
    assert ("systemctl", "stop", "piellybox-dnsmasq.service") in H.privs
    _age(H)
    assert H.is_ap_on() is False
    assert isinstance(H, WifiManager)


def test_is_ap_on_without_systemctl_uses_the_last_action(H):
    H._run = lambda *c, timeout=30: cp(c, 127, "", "No such file")
    H._ap_on = True
    assert H.is_ap_on() is True


def test_cancel_stops_a_hotspot_this_process_did_not_start(A):
    A.wifi.ap = True                                   # systemd says it is up
    A.sm.cur = S.MachineState(state=S.State.WIFI_NEEDED, ap_on=True)
    asyncio.run(A.handle_action(json.dumps({"type": "rescan"})))
    assert A.wifi.ap is False


# ---------------------------------------------------------------------------
# #14: connect errors and the pairing retry
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("text, reason", [
    ("Error: No network with SSID 'Home' found.", "not_found"),
    ("Error: Connection activation failed: The Wi-Fi network could not be found", "not_found"),
    ("Error: Connection activation failed: (7) Secrets were required, but not provided.",
     "wrong_password"),
    ("Error: 802-11-wireless-security.psk: property is invalid.", "wrong_password"),
    ("Error: Connection activation failed: IP configuration could not be reserved", "failed"),
    ("", "failed"),
])
def test_classify_connect_error(text, reason):
    from wifi import classify_connect_error
    assert classify_connect_error(text) == reason


def test_connect_records_why_it_failed(H):
    H.last_scan = [WifiAp("Home", 70, True)]

    # every change goes through the root-owned piellybox-nm wrapper (#17),
    # which passes nmcli's own error text through
    def priv(*cmd, timeout=30, **kw):
        H.privs.append(cmd)
        if cmd[1:2] == ("connect",):
            return cp(cmd, 10, "", "Error: Connection activation failed: "
                                   "The Wi-Fi network could not be found.\n")
        if cmd[1:2] == ("up",):
            return cp(cmd, 10, "", "Error: unknown connection 'Home'.\n")
        return cp(cmd, 0)
    H._run_priv = priv
    assert H.connect("Home", "pw") is False and H.last_error == "not_found"
    H._run_priv = lambda *cmd, timeout=30, **kw: cp(cmd, 0)
    assert H.connect("Home", "pw") is True and H.last_error == ""


def test_wrong_password_ends_the_attempt_at_once():
    cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="Home", updated=time.time())
    o = obs(connect_error="wrong_password")
    before = dict(cur.__dict__)
    nxt = S.transition(cur, o)
    assert nxt.state == S.State.ERROR and nxt.error_step == "wrong password"
    assert nxt.ssid == "Home" and cur.__dict__ == before        # pure


def test_not_found_waits_for_the_window_then_says_so():
    cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="Home", updated=time.time())
    assert S.transition(cur, obs(connect_error="not_found")).state == S.State.WIFI_CONNECTING
    cur.updated = time.time() - 120
    nxt = S.transition(cur, obs(connect_error="not_found"))
    assert nxt.error_step == "network not found"
    nxt = S.transition(cur, obs(connect_error="failed"))
    assert nxt.error_step == "wifi connect timed out"
    assert S.transition(cur, obs()).error_step == "wifi connect timed out"


def _connects(A, results):
    """FakeWifi.connect answering from `results`: (ok, last_error) per call."""
    seq = list(results)

    def connect(ssid, password="", save=True):
        A.wifi.connects.append((ssid, password, save))
        ok, err = seq.pop(0) if seq else (False, "not_found")
        A.wifi.last_error = "" if ok else err
        return ok
    A.wifi.connect = connect


def _poll(A):
    """One poller tick: side effects, then the pure transition."""
    o = A._observe_with_side_effects()
    A.sm.cur = S.transition(A.sm.cur, o, A.sm.stuck_timeout)
    return o


def _pair(A, monkeypatch, ssid="Guest", password="pw", remember=True):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(A.asyncio, "sleep", no_sleep)

    async def pair():
        await A.api_pair(A.PairPayload(ssid=ssid, password=password, remember=remember))
        await asyncio.gather(*A._bg_tasks)
    A.wifi.ap = True
    asyncio.run(pair())


def test_pairing_retries_until_the_network_shows_up(A, monkeypatch):
    A.wifi.active = None
    scans = []
    monkeypatch.setattr(A.wifi, "scan", lambda: scans.append(1) or list(A.wifi.last_scan))
    _connects(A, [(False, "not_found"), (False, "not_found"), (True, "")])
    _pair(A, monkeypatch, remember=False)
    assert A.wifi.ap is False and scans            # hotspot down, then a scan
    o = _poll(A)
    assert len(A.wifi.connects) == 1 and o.connect_error == "not_found"
    assert A.sm.cur.state == S.State.WIFI_CONNECTING   # keeps trying
    _poll(A)
    assert len(A.wifi.connects) == 1                  # not every tick
    A.wifi.last_scan = [WifiAp("Guest", 60, True)]    # the scan has it now
    A._try["at"] -= A.RETRY_SEEN_S
    _poll(A)
    assert len(A.wifi.connects) == 2
    A._try["at"] -= A.RETRY_BLIND_S
    o = _poll(A)
    assert len(A.wifi.connects) == 3 and o.connect_error == ""
    # "remember" off: the same in-memory password for every try
    assert {c[1:] for c in A.wifi.connects} == {("pw", False)}
    A.wifi.active = "Guest"
    _poll(A)
    assert A.sm.cur.state == S.State.TS_CONNECTING
    assert A._pending_pw == {} and "Guest" not in A.cfg.known_networks


def test_retry_without_a_scan_hit_waits_longer(A, monkeypatch):
    A.wifi.active = None
    _connects(A, [(False, "failed"), (True, "")])
    A.sm.cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="Guest")
    _poll(A)
    A._try["at"] -= A.RETRY_SEEN_S
    _poll(A)
    assert len(A.wifi.connects) == 1
    A._try["at"] -= A.RETRY_BLIND_S
    _poll(A)
    assert len(A.wifi.connects) == 2


def test_wrong_password_is_reported_and_not_kept(A, monkeypatch):
    A.wifi.active = None
    _connects(A, [(False, "wrong_password")])
    _pair(A, monkeypatch, remember=True)
    assert "Guest" in A.cfg.known_networks            # saved when sent, as before
    o = _poll(A)
    assert o.connect_error == "wrong_password"
    assert A.sm.cur.state == S.State.ERROR and A.sm.cur.error_step == "wrong password"
    assert "Guest" not in A.cfg.known_networks        # a password that never worked
    for _ in range(3):
        _poll(A)
    assert len(A.wifi.connects) == 1                  # no retry with it
    # OK on the TV, pick it again: back to the phone for a new password
    asyncio.run(A.handle_action(json.dumps({"type": "retry"})))
    A.wifi.last_scan = [WifiAp("Guest", 60, True)]
    A.sm.cur = S.MachineState(state=S.State.WIFI_NEEDED)
    asyncio.run(A.handle_action(json.dumps({"type": "connect", "ssid": "Guest"})))
    assert A.wifi.ap_starts == 1 and A.sm.cur.ap_on and A.sm.cur.ssid == "Guest"
    # the new password from the phone is tried
    _connects(A, [(True, "")])
    _pair(A, monkeypatch, password="right")
    _poll(A)
    assert A.wifi.connects[-1] == ("Guest", "right", True)
    assert "Guest" not in A._bad_password


def test_a_known_network_whose_password_changed_goes_to_pairing(A):
    from config import KnownNetwork
    A.cfg.known_networks["Home"] = KnownNetwork("Home", "old")
    A.wifi.active = None
    A.wifi.last_scan = [WifiAp("Home", 80, True)]
    _connects(A, [(False, "wrong_password")])
    A.sm.cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="Home")
    _poll(A)
    assert A.sm.cur.error_step == "wrong password"
    assert "Home" in A.cfg.known_networks              # not paired now: kept on disk
    assert A._known("Home") is False                   # but the next pick asks the phone


def test_tv_page_names_the_wifi_errors():
    html = (ROOT / "src/control_app/static/index.html").read_text()
    for needle in ("'wrong password'", "'network not found'", "Couldn\\u2019t join"):
        assert needle in html, needle


# ---------------------------------------------------------------------------
# #14: the hotspot starts by itself, and stops when nobody uses it
# ---------------------------------------------------------------------------
def _stranded(A, state=S.State.WIFI_NEEDED, quiet=120.0, connected=False):
    """Offline on `state`, entered `quiet` s ago, no input for as long."""
    A.sm.cur = S.MachineState(state=state, updated=time.time() - quiet)
    A.sm._obs = on("Home") if connected else obs()
    A._last_input = time.monotonic() - quiet


def test_hotspot_starts_after_the_quiet_time(A):
    A.cfg.setup_ap_auto_start = 60
    _stranded(A)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 1
    assert A.sm.cur.state == S.State.WIFI_NEEDED and A.sm.cur.ap_on and A.sm.cur.ssid is None


@pytest.mark.parametrize("why", ["input", "fresh_state", "online", "held", "off",
                                 "connecting", "other_state"])
def test_hotspot_does_not_start(A, why):
    A.cfg.setup_ap_auto_start = 60
    _stranded(A, state=S.State.TS_CONNECTING if why == "other_state" else S.State.WIFI_NEEDED,
              connected=why == "online")
    if why == "input":
        A._last_input = time.monotonic() - 10
    if why == "fresh_state":
        A.sm.cur.updated = time.time() - 10
    if why == "held":
        A.sm.hold_picker = True                        # re-pick while online
    if why == "off":
        A.cfg.setup_ap_auto_start = 0
    if why == "connecting":
        A._connecting = True
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 0


def test_hotspot_starts_from_a_wifi_error_but_not_a_home_link_error(A):
    A.cfg.setup_ap_auto_start = 60
    _stranded(A, state=S.State.ERROR)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 1
    A.wifi.ap = False
    _stranded(A, state=S.State.ERROR, connected=True)  # e.g. tailscale down
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 1


@pytest.mark.parametrize("source", ["tv_key", "tv_action", "cec", "phone_remote", "http"])
def test_any_input_restarts_the_countdown(A, monkeypatch, source):
    import input_bridge
    A.cfg.setup_ap_auto_start = 60
    _stranded(A)
    if source == "tv_key":
        asyncio.run(A.handle_action(json.dumps({"type": "activity"})))
    elif source == "tv_action":
        asyncio.run(A.handle_action(json.dumps({"type": "home"})))
    elif source == "cec":
        monkeypatch.setattr(input_bridge, "inject_xdotool", lambda ev: None)
        A._key_sink(input_bridge.KeyEvent("down", True))
    elif source == "phone_remote":
        monkeypatch.setattr(A.pointer, "adispatch", lambda *a, **k: _true())
        asyncio.run(A._remote_event({"type": "move", "x": 1, "y": 1}, "{}"))
    else:
        asgi_get(A.app, "/api/state")                  # a phone (not loopback)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 0
    A._last_input -= 61
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 1


async def _true():
    return True


def test_kiosk_requests_do_not_count_as_input(A):
    before = A._last_input = time.monotonic() - 500
    from starlette.requests import Request  # noqa: F401
    asyncio.run(A._count_remote_requests(http_request("127.0.0.1"), _next))
    assert A._last_input == before


async def _next(request):
    return None


def test_failed_auto_start_backs_off(A, monkeypatch):
    A.cfg.setup_ap_auto_start = 60
    _stranded(A)
    starts = []
    monkeypatch.setattr(A.wifi, "start_ap", lambda: starts.append(1) and False)
    asyncio.run(A._hotspot_keeper_tick())
    asyncio.run(A._hotspot_keeper_tick())
    assert len(starts) == 1 and not A.sm.cur.ap_on
    A._auto_ap_after = 0.0
    asyncio.run(A._hotspot_keeper_tick())
    assert len(starts) == 2


def test_unused_hotspot_stops_and_the_box_scans_again(A):
    A.cfg.setup_ap_idle_stop = 600
    A.wifi.ap = True
    A.sm.cur = S.MachineState(state=S.State.WIFI_NEEDED, ap_on=True)
    A._last_input = time.monotonic() - 1000
    asyncio.run(A._hotspot_keeper_tick())             # first seen up: clock starts
    assert A.wifi.ap is True
    A._ap_since -= 601
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap is False and A.sm.cur.state == S.State.WIFI_SCAN


def test_hotspot_in_use_is_not_stopped(A):
    A.cfg.setup_ap_idle_stop = 600
    A.wifi.ap = True
    A.sm.cur = S.MachineState(state=S.State.WIFI_NEEDED, ap_on=True)
    A._ap_since = time.monotonic() - 2000
    A._last_input = time.monotonic() - 30             # the phone asked something
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap is True
    A.cfg.setup_ap_idle_stop = 0                      # never
    A._last_input = time.monotonic() - 5000
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap is True


def test_snapshot_says_when_the_hotspot_would_start(A):
    A.cfg.setup_ap_auto_start = 45
    A.sm._obs = obs()
    assert asyncio.run(A.api_state())["ap_auto_start"] == 45
    A.sm.hold_picker = True
    assert asyncio.run(A.api_state())["ap_auto_start"] == 0
    A.sm.hold_picker = False
    A.sm._obs = on("Home")
    assert asyncio.run(A.api_state())["ap_auto_start"] == 0


def test_tv_page_reports_activity_and_the_countdown():
    html = (ROOT / "src/control_app/static/index.html").read_text()
    assert "type:'activity'" in html and 'id="auto-ap-hint"' in html and "ap_auto_start" in html


def test_pair_page_keeps_an_open_setup_alive():
    html = (ROOT / "src/control_app/static/pair.html").read_text()
    assert "setInterval" in html and "/api/state" in html


def test_hotspot_that_went_down_waits_a_full_quiet_period(A):
    A.cfg.setup_ap_auto_start = 60
    _stranded(A)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 1
    asyncio.run(A._hotspot_keeper_tick())             # seen up
    # hostapd exits; the next poll takes the TV off the QR (long-quiet picker)
    A.wifi.ap = False
    _stranded(A)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 1                      # not straight back up
    A._auto_ap_after -= 61
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 2


# ---------------------------------------------------------------------------
# review: a config.yaml the app could not use is never rewritten with defaults
# ---------------------------------------------------------------------------
USER_CONFIG = (
    "jellyfin_url: http://media.example:8096\n"
    "tailscale:\n  auth_key: tskey-user\n"
    "setup_ap:\n  ssid: Mine\n{pass_line}"
    "known_networks:\n  HomeNet:\n    password: home-secret\n    last_used: '2026-01-02'\n"
    "future_key: 7\n"
)


def _broken_from_raw(C, monkeypatch):
    def boom(cls, raw):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(C.Config, "_from_raw", classmethod(boom))


@pytest.mark.parametrize("pass_line, action", [
    ("  passphrase: user-secret-1\n", "kept"),
    ("  passphrase: ''\n", "open"),
    ("", "generated"),
    ("  passphrase: short\n", "generated"),
    ("  passphrase: piellyboxsetup\n", "replaced_default"),
])
def test_load_fallback_never_rewrites_the_users_settings(C, monkeypatch, pass_line, action):
    import yaml
    text = USER_CONFIG.format(pass_line=pass_line)
    C.CONFIG_PATH.write_text(text)
    before = yaml.safe_load(text)
    _broken_from_raw(C, monkeypatch)
    c = C.Config.load()
    assert c.load_failed == "unusable" and c.errors
    assert C.ensure_ap_passphrase(c) == action
    after = yaml.safe_load(C.CONFIG_PATH.read_text())
    if action in ("kept", "open"):
        assert C.CONFIG_PATH.read_text() == text       # not even reformatted
        assert c.setup_ap_passphrase == before["setup_ap"]["passphrase"]
        return
    # only setup_ap.passphrase changed; every other key as the user wrote it
    pw = after["setup_ap"].pop("passphrase")
    before["setup_ap"].pop("passphrase", None)
    assert after == before
    assert PASS_RE.match(pw) and pw == c.setup_ap_passphrase
    assert after["known_networks"]["HomeNet"]["password"] == "home-secret"


def test_load_fallback_save_refused_when_setup_ap_is_not_a_section(C, monkeypatch):
    text = "jellyfin_url: http://media.example:8096\nsetup_ap: [a]\n"
    C.CONFIG_PATH.write_text(text)
    _broken_from_raw(C, monkeypatch)
    assert C.ensure_ap_passphrase(C.Config.load()) == "unsaved"
    assert C.CONFIG_PATH.read_text() == text


def test_unreadable_config_still_in_place_is_left_alone(C, monkeypatch):
    text = "known_networks: {HomeNet: {password: x}\n"   # not YAML
    C.CONFIG_PATH.write_text(text)

    def no_move(a, b):
        raise OSError("read-only")
    monkeypatch.setattr(os, "replace", no_move)
    c = C.Config.load()
    assert c.load_failed == "unreadable"
    assert C.ensure_ap_passphrase(c) == "unsaved"
    assert C.CONFIG_PATH.read_text() == text


def test_unreadable_config_moved_aside_gets_only_a_passphrase(C):
    import yaml
    C.CONFIG_PATH.write_text("known_networks: {HomeNet: {password: x}\n")
    c = C.Config.load()
    assert c.load_failed == "unreadable" and not C.CONFIG_PATH.exists()
    assert C.ensure_ap_passphrase(c) == "generated"
    assert yaml.safe_load(C.CONFIG_PATH.read_text()) == {
        "setup_ap": {"passphrase": c.setup_ap_passphrase}}
    assert (C.CONFIG_DIR / "config.yaml.corrupt").exists()


def test_apconf_refuses_a_passphrase_it_could_not_save(C, monkeypatch, tmp_path, capsys):
    import apconf
    monkeypatch.setattr(apconf, "RUN_DIR", tmp_path / "run")
    shell = []
    monkeypatch.setattr(apconf, "_sh", lambda *c: shell.append(c) or 0)
    text = "setup_ap: [a]\nknown_networks: {HomeNet: {password: x}}\n"
    C.CONFIG_PATH.write_text(text)
    _broken_from_raw(C, monkeypatch)
    assert apconf.up(C.Config.load()) == 1
    assert shell == [] and not (tmp_path / "run" / "hostapd.conf").exists()
    assert apconf.main(["apconf.py", "ensure-passphrase"]) == 1  # install.sh dies
    assert "could not be used" in capsys.readouterr().err
    assert C.CONFIG_PATH.read_text() == text


# ---------------------------------------------------------------------------
# review: an automatic hotspot nobody uses does not keep a box with known
# networks off its router (power cut, router reboot)
# ---------------------------------------------------------------------------
def _auto_started(A, known=True):
    from config import KnownNetwork
    A.cfg.setup_ap_auto_start = 60
    A.cfg.setup_ap_idle_stop = 600
    if known:
        A.cfg.known_networks = {"HomeNet": KnownNetwork("HomeNet", "pw")}
    _stranded(A)
    asyncio.run(A._hotspot_keeper_tick())             # starts it
    assert A.wifi.ap_starts == 1 and A._ap_auto
    asyncio.run(A._hotspot_keeper_tick())             # first seen up
    assert A._ap_since is not None


def _age_hotspot(A, s):
    A._ap_since -= s


def test_unused_auto_hotspot_with_known_networks_stops_quickly(A):
    _auto_started(A)
    _age_hotspot(A, A.AUTO_AP_UNUSED_S - 5)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap is True
    _age_hotspot(A, 10)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap is False and A.sm.cur.state == S.State.WIFI_SCAN
    assert not A._ap_auto
    # re-armed: not straight back up, but after another auto_start
    _stranded(A)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 1
    A._auto_ap_after -= 61
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap_starts == 2


def test_known_networks_from_networkmanager_count_too(A):
    A.wifi.profiles = {"HomeNet": ["preconfigured"]}
    _auto_started(A, known=False)
    _age_hotspot(A, A.AUTO_AP_UNUSED_S + 1)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap is False


@pytest.mark.parametrize("why", ["new_box", "picked_on_tv", "phone_joined", "input"])
def test_auto_hotspot_keeps_the_full_idle_stop(A, why):
    if why == "picked_on_tv":
        _auto_started(A)
        A.wifi.ap = False
        asyncio.run(A._hotspot_keeper_tick())         # went down
        asyncio.run(A.handle_action(json.dumps({"type": "connect", "ssid": "Cafe"})))
        assert A.wifi.ap and not A._ap_auto
        A._last_input = time.monotonic() - 1000
        asyncio.run(A._hotspot_keeper_tick())         # first seen up
    else:
        _auto_started(A, known=why != "new_box")
    if why == "phone_joined":
        A.wifi.leases = frozenset({"1767225600 aa:bb:cc:dd:ee:ff 192.168.4.60 phone *"})
        asyncio.run(A._hotspot_keeper_tick())
    if why == "input":
        A._last_input = time.monotonic()
        asyncio.run(A._hotspot_keeper_tick())
        A._last_input -= A.AUTO_AP_UNUSED_S + 1
    _age_hotspot(A, A.AUTO_AP_UNUSED_S + 1)
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap is True                          # not the quick stop
    _age_hotspot(A, 600)
    A._last_input = time.monotonic() - 1000
    asyncio.run(A._hotspot_keeper_tick())
    assert A.wifi.ap is False                         # idle_stop still applies


def test_ap_leases_reads_the_dnsmasq_file(tmp_path, monkeypatch):
    from wifi import WifiManager
    w = WifiManager()
    monkeypatch.setattr(w, "AP_LEASES", str(tmp_path / "dnsmasq.leases"))
    assert w.ap_leases() == frozenset()                # no file: nothing known
    (tmp_path / "dnsmasq.leases").write_text("1 aa 192.168.4.60 p *\n\n")
    assert w.ap_leases() == frozenset({"1 aa 192.168.4.60 p *"})


def test_lease_file_path_matches_dnsmasq_conf():
    import apconf
    from config import Config
    from wifi import WifiManager
    assert f"dhcp-leasefile={WifiManager.AP_LEASES}\n" in apconf.render_dnsmasq(Config())
