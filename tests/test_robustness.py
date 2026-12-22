"""Field robustness (epic #16, plus #15's "no rescans"): config validation,
regulatory domain, watchdog vs. the app, "remember" off, Tailscale login
problems, the home-node row, NetworkManager profiles made outside PiellyBox.

Run (from the repo root):  python -m pytest tests -q
Every nmcli / tailscale / systemctl / raspi-config call is mocked: Python
calls through monkeypatched _run/_run_priv, shell scripts through stub
commands put first on PATH.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "control_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import state as S
from test_portal import A, FakeCdp, FakeTs, FakeWifi, obs, on  # noqa: F401 — A is a fixture


def cp(cmd, rc=0, out="", err=""):
    return subprocess.CompletedProcess(cmd, rc, out, err)


# ---------------------------------------------------------------------------
# config.yaml: per-setting validation, Norway, unknown keys
# ---------------------------------------------------------------------------
@pytest.fixture
def C(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.yaml")
    return config


def write(C, text):
    C.CONFIG_PATH.write_text(text)


@pytest.mark.parametrize("text, field, default", [
    # the three from the epic: each used to raise at import of app.py
    ("setup_ap:\n  channel: '6a'\n", "setup_ap_channel", 6),
    ("tailscale: x\n", "home_node", "jellyfin"),
    ("setup_ap:\n  channel: 20\n", "setup_ap_channel", 6),          # out of range
    ("jellyfin_url: [1, 2]\n", "jellyfin_url", "http://jellyfin.home.ts.net:8096"),
    ("jellyfin_url: ftp://x\n", "jellyfin_url", "http://jellyfin.home.ts.net:8096"),
    ("jellyfin_address: not-an-ip\n", "jellyfin_address", ""),
    ("wifi_country: USA\n", "wifi_country", ""),
    ("setup_ap:\n  passphrase: short\n", "setup_ap_passphrase", "piellyboxsetup"),
    ("setup_ap:\n  ip: 999.1.1.1\n", "setup_ap_ip", "192.168.4.1"),
    ("setup_ap: [a]\n", "setup_ap_ssid", "PiellyBox-Setup"),
    ("portal_probe_url: https://x/\n", "portal_probe_url",
     "http://connectivitycheck.gstatic.com/generate_204"),
    ("device_name: {a: 1}\n", "device_name", "piellybox"),
])
def test_unusable_setting_falls_back_and_is_reported(C, text, field, default):
    write(C, "jellyfin_url: http://media:8096\n" + text
          if not text.startswith("jellyfin_url") else text)
    c = C.Config.load()
    assert getattr(c, field) == default
    assert c.errors and all(isinstance(e, str) for e in c.errors)
    assert C.CONFIG_PATH.exists()       # not treated as a corrupt file


@pytest.mark.parametrize("text, secret", [
    ("setup_ap:\n  passphrase: short\n", "short"),
    ("setup_ap:\n  passphrase: \"tab\\there12\"\n", "tab\there12"),
    ("tailscale:\n  auth_key: [tskey-auth-SECRETLIST]\n", "SECRETLIST"),
    ("tailscale:\n  auth_key: \"tskey-auth-SECRET\\u0007bell\"\n", "SECRET"),
])
def test_secret_values_never_reach_errors_or_the_log(C, caplog, text, secret):
    write(C, text)
    with caplog.at_level("DEBUG"):
        c = C.Config.load()
    assert c.errors, "the bad value is still reported"
    assert "value hidden" in c.errors[0]
    for out in (" ".join(c.errors), caplog.text):
        assert secret not in out
        assert "piellyboxsetup" not in out      # nor the fallback


def test_auth_key_as_block_scalar_is_accepted(C):
    write(C, "tailscale:\n  auth_key: |\n    tskey-auth-abc123\n")
    c = C.Config.load()
    assert c.ts_auth_key == "tskey-auth-abc123" and c.errors == []


def test_other_settings_survive_a_bad_one(C):
    write(C, "jellyfin_url: http://media:8096\nsetup_ap:\n  channel: 6a\n  ssid: Mine\n"
             "tailscale:\n  home_node: media\n")
    c = C.Config.load()
    assert (c.jellyfin_url, c.setup_ap_ssid, c.home_node, c.setup_ap_channel) == \
        ("http://media:8096", "Mine", "media", 6)
    assert len(c.errors) == 1 and "setup_ap.channel" in c.errors[0]


def test_known_networks_shapes(C):
    write(C, "known_networks:\n  X: pw\n  Home:\n    password: s3cret\n  Open:\n")
    c = C.Config.load()
    assert c.known_networks["X"].password == "pw"        # bare string = password
    assert c.known_networks["Home"].password == "s3cret"
    assert c.known_networks["Open"].password == ""
    assert len(c.errors) == 1 and "known_networks.X" in c.errors[0]
    write(C, "known_networks: [Home]\n")
    c = C.Config.load()
    assert c.known_networks == {} and "known_networks" in c.errors[0]


def test_good_config_has_no_errors(C):
    import shutil
    shutil.copy(ROOT / "config" / "config.example.yaml", C.CONFIG_PATH)
    assert C.Config.load().errors == []
    assert C.Config().errors == []


def test_corrupt_file_is_reported_too(C):
    write(C, "jellyfin_url: [unterminated\n")
    c = C.Config.load()
    assert c.errors and "could not be read" in c.errors[0]


@pytest.mark.parametrize("line, want", [
    ("wifi_country: NO", "NO"),         # YAML 1.1 would read this as false
    ("wifi_country: no", "NO"),
    ("wifi_country: 'NO'", "NO"),
    ("wifi_country: yes", None),        # text now, but not a country code
    ("wifi_country: true", None),       # a real boolean
    ("wifi_country: es", "ES"),
    ("wifi_country: \"\"", ""),
    ("wifi_country:", ""),
    ("", ""),                           # absent: keep the system's
])
def test_wifi_country(C, line, want):
    write(C, line + "\n")
    c = C.Config.load()
    if want is None:                    # fallback, reported
        assert c.wifi_country == "" and c.errors
    else:
        assert c.wifi_country == want and not c.errors


def test_norway_survives_a_save(C):
    write(C, "wifi_country: NO\n")
    c = C.Config.load()
    c.add_network("Home", "pw")
    assert "'NO'" in C.CONFIG_PATH.read_text()   # quoted for any YAML reader
    import yaml
    assert yaml.safe_load(C.CONFIG_PATH.read_text())["wifi_country"] == "NO"
    assert C.Config.load().wifi_country == "NO"


def test_save_keeps_unknown_keys(C):
    write(C, "future_key: 42\njellyfin_url: http://media:8096\n"
             "tailscale:\n  home_node: media\n  exit_node: box\n"
             "setup_ap:\n  band: a\n")
    c = C.Config.load()
    c.add_network("Home", "pw")
    import yaml
    raw = yaml.safe_load(C.CONFIG_PATH.read_text())
    assert raw["future_key"] == 42
    assert raw["tailscale"]["exit_node"] == "box" and raw["tailscale"]["home_node"] == "media"
    assert raw["setup_ap"]["band"] == "a"
    assert raw["known_networks"]["Home"]["password"] == "pw"


def test_save_leaves_an_unusable_value_until_the_app_changes_it(C):
    write(C, "setup_ap:\n  channel: 6a\ntailscale: x\n")
    c = C.Config.load()
    c.add_network("Home", "pw")
    import yaml
    raw = yaml.safe_load(C.CONFIG_PATH.read_text())
    # still there for the user to see and fix; the notice stays until then
    assert raw["setup_ap"]["channel"] == "6a" and raw["tailscale"] == "x"
    assert C.Config.load().errors
    c.home_node = "media"                 # the app changed it: written
    c.save()
    raw = yaml.safe_load(C.CONFIG_PATH.read_text())
    assert raw["tailscale"]["home_node"] == "media"


def test_bad_value_errors_are_logged(C, caplog):
    write(C, "setup_ap:\n  channel: 6a\n")
    with caplog.at_level("ERROR", logger="piellybox.config"):
        C.Config.load()
    assert "setup_ap.channel" in caplog.text


def test_app_imports_with_each_malformed_config(tmp_path):
    """The crash loop from the epic: app.py must import with these files."""
    for text in ("setup_ap:\n  channel: '6a'\n", "known_networks: {X: pw}\n",
                 "tailscale: x\n", "known_networks: [a, b]\n"):
        (tmp_path / "config.yaml").write_text(text)
        code = ("import sys; sys.path.insert(0, 'src/control_app'); "
                "import input_bridge; input_bridge.CECBackend.start = lambda s, i: None; "
                "import app; assert app.cfg.errors, 'no notice'; print('ok')")
        p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True,
                           text=True, timeout=60,
                           env={**os.environ, "PIELLYBOX_CONFIG_DIR": str(tmp_path)})
        assert p.returncode == 0 and "ok" in p.stdout, (text, p.stderr[-2000:])


def test_tv_gets_the_config_notice(A):
    A.cfg.errors = ["setup_ap.channel: '6a' is not valid; using 6"]
    snap = asyncio.run(A.api_state())
    assert snap["config_errors"] == A.cfg.errors
    assert asyncio.run(A.api_get_config())["config_errors"] == A.cfg.errors
    A.cfg.errors = []
    assert asyncio.run(A.api_state())["config_errors"] == []


# ---------------------------------------------------------------------------
# piellybox-config: Norway, "" for wifi_country, write-only mode
# ---------------------------------------------------------------------------
def _pbconfig(tmp_path, *args, env_extra=None):
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    for name in ("systemctl", "raspi-config", "iw"):
        (fake / name).write_text(f'#!/bin/sh\necho "{name} $*" >> {log}\n'
                                 'case "$1" in list-unit-files) echo "piellybox-control.service enabled";; '
                                 'is-active) exit 0;; esac\n')
    (fake / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    cfg = tmp_path / "cfg"
    cfg.mkdir(exist_ok=True)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}",
           "PIELLYBOX_CONFIG_DIR": str(cfg), **(env_extra or {})}
    p = subprocess.run(["bash", str(ROOT / "scripts/piellybox-config"), *args],
                       env=env, capture_output=True, text=True, timeout=60)
    return p, cfg, (log.read_text() if log.exists() else "")


def test_piellybox_config_reads_and_writes_norway(tmp_path, C):
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.yaml").write_text("wifi_country: NO\nother: 1\n")
    p, cfg, _ = _pbconfig(tmp_path, "get", "wifi_country")
    assert p.stdout.strip() == "NO", p.stderr
    p, cfg, calls = _pbconfig(tmp_path, "set", "home_node", "media")
    assert p.returncode == 0, p.stderr
    import yaml
    raw = yaml.safe_load((cfg / "config.yaml").read_text())
    assert raw["wifi_country"] == "NO" and raw["other"] == 1


def test_piellybox_config_country_empty_keeps_the_system(tmp_path):
    p, cfg, calls = _pbconfig(tmp_path, "get", "wifi_country")
    assert p.stdout.strip() == ""          # no file: no country of its own
    p, cfg, calls = _pbconfig(tmp_path, "set", "wifi_country", "")
    assert p.returncode == 0, p.stderr
    assert "do_wifi_country" not in calls and "iw reg" not in calls
    p, cfg, calls = _pbconfig(tmp_path, "set", "wifi_country", "de")
    assert "raspi-config nonint do_wifi_country DE" in calls


def test_piellybox_config_write_only_mode(tmp_path):
    p, cfg, calls = _pbconfig(tmp_path, "set", "wifi_country", "GB",
                              env_extra={"PIELLYBOX_NO_APPLY": "1"})
    assert p.returncode == 0, p.stderr
    assert calls == ""                      # nothing applied, nothing restarted
    assert "GB" in (cfg / "config.yaml").read_text()


# ---------------------------------------------------------------------------
# install.sh: regulatory domain only when the config names one
# ---------------------------------------------------------------------------
def _install_regdomain(tmp_path, config_text, system_cc="GB"):
    """Run install.sh's regulatory-domain block with stub commands."""
    src = (ROOT / "scripts/install.sh").read_text()
    start = src.index("system_country() {")
    end = src.index("rfkill unblock wifi 2>/dev/null || true", start)
    block = src[start:end]
    dest = tmp_path / "opt"
    (dest / "venv/bin").mkdir(parents=True)
    # a wrapper, not a symlink: a symlinked venv python loses its packages
    (dest / "venv/bin/python").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (dest / "venv/bin/python").chmod(0o755)
    (dest / "src").mkdir()
    (dest / "src/control_app").symlink_to(ROOT / "src/control_app")
    (dest / "scripts").mkdir()
    (dest / "scripts/piellybox-config").symlink_to(ROOT / "scripts/piellybox-config")
    conf = tmp_path / "etc"
    conf.mkdir()
    (conf / "config.yaml").write_text(config_text)
    fake = tmp_path / "bin"
    fake.mkdir()
    log = tmp_path / "calls.log"
    (fake / "raspi-config").write_text(
        f'#!/bin/sh\necho "raspi-config $*" >> {log}\n'
        f'[ "$2" = get_wifi_country ] && echo "{system_cc}"\nexit 0\n')
    (fake / "systemctl").write_text(f'#!/bin/sh\necho "systemctl $*" >> {log}\nexit 1\n')
    (fake / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    script = ("set -euo pipefail\nlog(){ echo \"$*\"; }\n"
              f"DEST={dest}\nCONF={conf}\n" + block)
    p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"})
    assert p.returncode == 0, p.stderr
    return (log.read_text() if log.exists() else ""), (conf / "config.yaml").read_text()


def test_install_keeps_the_system_country_and_records_it(tmp_path):
    calls, text = _install_regdomain(tmp_path, 'wifi_country: ""\nfuture: 1\n')
    assert "do_wifi_country" not in calls
    import yaml
    raw = yaml.safe_load(text)
    assert raw["wifi_country"] == "GB" and raw["future"] == 1


def test_install_applies_an_explicit_country(tmp_path):
    calls, text = _install_regdomain(tmp_path, "wifi_country: NO\n")
    assert "raspi-config nonint do_wifi_country NO" in calls


def test_install_without_any_country_sets_none(tmp_path):
    calls, text = _install_regdomain(tmp_path, "{}\n", system_cc="")
    assert "do_wifi_country" not in calls
    assert "wifi_country" not in text


def test_install_allows_the_unsaved_profile_command():
    # "remember" off goes through the nmcli wrapper (`connect nosave …`), which
    # sudoers allows instead of nmcli wildcards (epic #17, tests/test_privileges.py)
    src = (ROOT / "scripts/install.sh").read_text()
    assert "/usr/local/lib/piellybox/piellybox-nm" in src
    assert "nmcli connection add" not in src


def test_example_leaves_the_country_to_the_system():
    import yaml
    raw = yaml.safe_load((ROOT / "config/config.example.yaml").read_text())
    assert raw["wifi_country"] == ""


# ---------------------------------------------------------------------------
# WifiManager: no rescans, profiles by SSID, "remember" off
# ---------------------------------------------------------------------------
@pytest.fixture
def W(monkeypatch):
    from wifi import WifiManager
    w = WifiManager()
    w.runs, w.privs, w.inputs = [], [], []
    w.profile_list = "preconfigured:802-11-wireless\nWired:802-3-ethernet\n"
    w.profile_ssids = {"preconfigured": "Home"}
    w.priv_rc = {}  # command prefix tuple -> returncode
    w.active_list = ""  # `connection show --active`

    def run(*cmd, timeout=30):
        w.runs.append(cmd)
        if cmd[-1] == "--active":
            return cp(cmd, 0, w.active_list)
        if cmd[:5] == ("nmcli", "-t", "-f", "NAME,TYPE", "connection"):
            return cp(cmd, 0, w.profile_list)
        if "802-11-wireless.ssid" in cmd:
            return cp(cmd, 0, w.profile_ssids.get(cmd[-1], "") + "\n")
        if "ACTIVE,SSID" in cmd:
            return cp(cmd, 0, "no:Other\nyes:Home\n")
        return cp(cmd, 0, "")

    from wifi import nm_wrapper

    def priv(*cmd, timeout=30, input=None):
        # the nmcli wrapper's path is shown as "NM" in the assertions below
        if cmd and cmd[0] == nm_wrapper():
            cmd = ("NM",) + cmd[1:]
        w.privs.append(cmd)
        w.inputs.append(input)
        for prefix, rc in w.priv_rc.items():
            if cmd[:len(prefix)] == prefix:
                return cp(cmd, rc)
        return cp(cmd, 0)

    monkeypatch.setattr(w, "is_available", lambda: True)
    monkeypatch.setattr(w, "_run", run)
    monkeypatch.setattr(w, "_run_priv", priv)
    return w


def test_active_ssid_reads_without_a_rescan(W):
    assert W.active_ssid() == "Home"
    cmd = W.runs[-1]
    assert cmd[-2:] == ("--rescan", "no") and "list" in cmd


def test_parse_wifi_profiles():
    from wifi import parse_nmcli_wifi_profiles
    out = "preconfigured:802-11-wireless\nWired:802-3-ethernet\nCafe\\:5G:802-11-wireless\n"
    assert parse_nmcli_wifi_profiles(out) == ["preconfigured", "Cafe:5G"]


def test_saved_profiles_are_matched_by_ssid_and_cached(W):
    assert W.saved_profiles() == {"Home": ["preconfigured"]}
    assert W.has_profile("Home") and not W.has_profile("preconfigured")
    n = len(W.runs)
    W.saved_profiles()
    assert len(W.runs) == n                   # cached
    show = [c for c in W.runs if "802-11-wireless.ssid" in c][0]
    assert show[-3:] == ("show", "id", "preconfigured") and "sudo" not in show


def test_connect_brings_up_the_profile_found_by_ssid(W):
    assert W.connect("Home") is True
    assert W.privs == [("NM", "up", "preconfigured")]


def test_connect_never_deletes_a_foreign_profile_without_new_credentials(W):
    W.priv_rc = {("NM", "up"): 4}
    assert W.connect("Home") is False
    assert not any("delete" in c for c in W.privs)
    assert not any("connect" in c for c in W.privs)


def test_connect_replaces_stale_profiles_with_new_credentials(W):
    W.priv_rc = {("NM", "up"): 4}
    assert W.connect("Home", "newpw") is True
    assert ("NM", "delete", "preconfigured") in W.privs
    connect = W.privs.index(("NM", "connect", "save", "wpa-psk", "Home"))
    assert W.inputs[connect] == "newpw\n"   # on stdin, not in argv
    # the foreign profile goes only after the new credentials have worked
    assert W.privs.index(("NM", "delete", "preconfigured")) > connect


def test_connect_keeps_foreign_profiles_when_the_new_connect_fails(W):
    W.priv_rc = {("NM", "up"): 4,
                 ("NM", "connect"): 10}
    assert W.connect("Home", "newpw") is False
    deletes = [c for c in W.privs if "delete" in c]
    # only PiellyBox's own profile (named after the SSID) is replaced
    assert deletes == [("NM", "delete", "Home")]


def test_connect_never_deletes_the_profile_that_came_up(W):
    W.priv_rc = {("NM", "up"): 4}
    W.active_list = "preconfigured:802-11-wireless\n"  # NetworkManager reused it
    assert W.connect("Home", "newpw") is True
    assert ("NM", "delete", "preconfigured") not in W.privs


def test_connect_unsaved_leaves_foreign_profiles_alone(W):
    W.priv_rc = {("NM", "up", "preconfigured"): 4}
    assert W.connect("Home", "newpw", save=False) is True
    assert ("NM", "delete", "preconfigured") not in W.privs


def test_connect_unsaved_uses_an_in_memory_profile(W):
    from wifi import WifiAp
    W.last_scan = [WifiAp("Guest", 70, True, security="WPA2")]
    W.profile_list = ""
    W.priv_rc = {("NM", "up"): 4}  # no profile for it yet
    assert W.connect("Guest", "pw", save=False) is True
    i = W.privs.index(("NM", "connect", "nosave", "wpa-psk", "Guest"))
    assert W.inputs[i] == "pw\n"
    assert not any(c[:3] == ("NM", "connect", "save") for c in W.privs)  # saves to disk


def test_connect_unsaved_picks_sae_for_wpa3_only(W):
    from wifi import WifiAp
    W.last_scan = [WifiAp("Guest", 70, True, security="WPA3")]
    W.profile_list = ""
    W.priv_rc = {("NM", "up"): 4}
    W.connect("Guest", "pw", save=False)
    assert ("NM", "connect", "nosave", "sae", "Guest") in W.privs


def test_connect_unsaved_fails_when_the_wrapper_does(W):
    # the wrapper itself removes a profile that did not come up
    W.profile_list = ""
    W.priv_rc = {("NM", "up"): 4, ("NM", "connect"): 4}
    assert W.connect("Guest", "pw", save=False) is False
    assert W.privs[-1] == ("NM", "connect", "nosave", "wpa-psk", "Guest")


def test_connect_unsaved_open_network_has_no_security(W):
    W.profile_list = ""
    W.priv_rc = {("NM", "up"): 4}
    W.connect("Cafe", "", save=False)
    i = W.privs.index(("NM", "connect", "nosave", "open", "Cafe"))
    assert W.inputs[i] is None   # nothing on stdin for an open network


def test_key_mgmt_for():
    from wifi import key_mgmt_for
    assert key_mgmt_for("WPA3") == "sae"
    assert key_mgmt_for("WPA2 WPA3") == "wpa-psk"
    assert key_mgmt_for("WPA1 WPA2") == "wpa-psk"
    assert key_mgmt_for("") == "wpa-psk"


def test_scan_records_the_security_column():
    from wifi import parse_nmcli_scan
    assert parse_nmcli_scan("Home:80:WPA3:5180 MHz")[0].security == "WPA3"


# ---------------------------------------------------------------------------
# app: profiles made outside PiellyBox, remember off, watchdog flag, Tailscale
# ---------------------------------------------------------------------------
from wifi import WifiAp  # noqa: E402


def test_splash_waits_for_a_network_networkmanager_knows(A):
    A.wifi.active = None
    A.wifi.last_scan = [WifiAp("Home", 80, True), WifiAp("Other", 60, True)]
    A.wifi.profiles = {"Home": ["preconfigured"]}
    o = A.observe()
    assert o.known_in_range == ["Home"]
    # so the boot splash holds instead of falling to the picker
    nxt = S.transition(S.MachineState(state=S.State.SPLASH), o)
    assert nxt.state == S.State.SPLASH


def test_profiles_are_not_read_while_connected(A, monkeypatch):
    A.wifi.active = "Home"
    monkeypatch.setattr(A.wifi, "saved_profiles",
                        lambda: pytest.fail("looked up profiles while connected"))
    A.observe()


def test_boot_autoconnect_uses_the_profile(A):
    A.wifi.active = None
    A.wifi.last_scan = [WifiAp("Home", 80, True)]
    A.wifi.profiles = {"Home": ["preconfigured"]}
    A.sm.cur = S.MachineState(state=S.State.SPLASH)
    A._observe_with_side_effects()
    assert A.wifi.connects == [("Home", "", True)]


def test_picking_a_profile_network_connects_without_pairing(A):
    A.wifi.last_scan = [WifiAp("Home", 80, True)]
    A.wifi.profiles = {"Home": ["preconfigured"]}
    A.sm.cur = S.MachineState(state=S.State.WIFI_NEEDED)
    asyncio.run(A.handle_action(json.dumps({"type": "connect", "ssid": "Home"})))
    assert A.sm.cur.state == S.State.WIFI_CONNECTING and A.sm.cur.ssid == "Home"
    assert A.wifi.ap_starts == 0


def test_a_failed_profile_sends_the_next_pick_to_pairing(A):
    A.wifi.active = None
    A.wifi.last_scan = [WifiAp("Home", 80, True)]
    A.wifi.profiles = {"Home": ["preconfigured"]}
    A.wifi.connect_ok = False
    A.sm.cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="Home")
    A._observe_with_side_effects()
    assert "Home" in A._profile_failed
    assert A.api_scan()[0]["known"] is False
    asyncio.run(A.handle_action(json.dumps({"type": "connect", "ssid": "Home"})))
    assert A.wifi.ap_starts == 1 and A.sm.cur.ap_on


def test_picker_marks_profile_networks_known(A):
    A.wifi.last_scan = [WifiAp("Home", 80, True), WifiAp("Paired", 70, True),
                        WifiAp("New", 60, True)]
    A.wifi.profiles = {"Home": ["preconfigured"]}
    from config import KnownNetwork
    A.cfg.known_networks["Paired"] = KnownNetwork("Paired", "pw")
    assert [n["known"] for n in A.api_scan()] == [True, True, False]


@pytest.mark.parametrize("remember, save", [(True, True), (False, False)])
def test_pairing_honours_remember(A, monkeypatch, remember, save):
    async def no_sleep(_):
        return None
    monkeypatch.setattr(A.asyncio, "sleep", no_sleep)

    async def pair():
        await A.api_pair(A.PairPayload(ssid="Guest", password="pw", remember=remember))
        await asyncio.gather(*A._bg_tasks)
    asyncio.run(pair())
    assert A.sm.cur.state == S.State.WIFI_CONNECTING
    A.wifi.active = None
    A._observe_with_side_effects()
    assert A.wifi.connects == [("Guest", "pw", save)]
    assert ("Guest" in A.cfg.known_networks) is remember


def test_wifi_busy_for_the_watchdog(A):
    A.sm.cur = S.MachineState(state=S.State.TS_CONNECTING)
    assert asyncio.run(A.api_state())["wifi_busy"] is False
    A.sm.cur = S.MachineState(state=S.State.WIFI_CONNECTING, ssid="New")
    assert asyncio.run(A.api_state())["wifi_busy"] is True
    A.sm.cur = S.MachineState(state=S.State.SPLASH)
    A._connecting = True
    assert asyncio.run(A.api_state())["wifi_busy"] is True
    A._connecting = False
    A.wifi.ap = True
    assert asyncio.run(A.api_state())["wifi_busy"] is True


def test_connect_marks_itself_busy_while_it_runs(A, monkeypatch):
    seen = []
    monkeypatch.setattr(A.wifi, "connect",
                        lambda ssid, pw="", save=True: seen.append(A._wifi_busy()) or True)
    A.sm.cur = S.MachineState(state=S.State.SPLASH)
    A._wifi_connect("Home")
    assert seen == [True] and A._wifi_busy() is False


def test_retry_gives_the_auth_key_another_go(A):
    A.cfg.ts_auth_key = "tskey-1"
    A.ts.up_ok = False
    A._tailscale_bringup(on(connectivity="full"))
    A._tailscale_bringup(on(connectivity="full"))
    assert A.ts.up_calls == ["tskey-1"]          # not retried by itself
    A.sm.cur = S.MachineState(state=S.State.ERROR, error_step="tailscale not up")
    asyncio.run(A.handle_action(json.dumps({"type": "retry"})))
    A._tailscale_bringup(on(connectivity="full"))
    assert A.ts.up_calls == ["tskey-1", "tskey-1"]


def test_observation_carries_the_tailscale_login_state(A):
    A.ts.login = "key_expired"
    assert A.observe().ts_login == "key_expired"
    A.ts.online = True                            # up: no login problem to show
    assert A.observe().ts_login == ""


def test_snapshot_names_the_home_node(A, monkeypatch):
    A.cfg.home_node = "media"
    assert asyncio.run(A.api_state())["home_node"] == "media"
    monkeypatch.setenv("PIELLYBOX_HOME_NODE", "dev-node")
    assert asyncio.run(A.api_state())["home_node"] == "dev-node"


# ---------------------------------------------------------------------------
# Tailscale login problems: detection and the state machine (pure)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status, want", [
    ({}, ""),
    ({"BackendState": "Running", "Self": {"Online": True}}, ""),
    ({"BackendState": "NeedsLogin", "Self": {}}, "needs_login"),
    ({"BackendState": "NeedsMachineAuth"}, "needs_approval"),
    ({"BackendState": "NeedsLogin", "Self": {"Expired": True}}, "key_expired"),
    ({"BackendState": "Starting",
      "Self": {"KeyExpiry": "2020-01-02T03:04:05.123456789Z"}}, "key_expired"),
    ({"BackendState": "Running", "Self": {"Online": False},
      "Health": ["node key has expired"]}, "key_expired"),
    ({"BackendState": "Running", "Self": {"Online": True,
      "KeyExpiry": "2999-01-01T00:00:00Z"}}, ""),
    ({"BackendState": "Stopped", "Self": {"KeyExpiry": "0001-01-01T00:00:00Z"}}, ""),
    ({"BackendState": "Running", "Self": {"KeyExpiry": "garbage"}}, ""),
])
def test_login_state(status, want):
    from tailscale import TailscaleManager
    assert TailscaleManager().login_state(status) == want


def test_login_state_reads_status_when_not_given(monkeypatch):
    from tailscale import TailscaleManager
    t = TailscaleManager()
    monkeypatch.setattr(t, "is_available", lambda: True)
    monkeypatch.setattr(t, "_run", lambda *c, timeout=30: cp(
        c, 0, json.dumps({"BackendState": "NeedsLogin"})))
    assert t.login_state() == "needs_login"


def test_expired_key_shows_its_own_error_at_once():
    cur = S.MachineState(state=S.State.TS_CONNECTING)
    nxt = S.transition(cur, on(ssid="Home", ts_login="key_expired"))
    assert nxt.state == S.State.ERROR and nxt.error_step == "tailscale key expired"
    assert nxt.ts_login == "key_expired"
    # stays (with its name) until tailscale is back; then the normal flow
    again = S.transition(nxt, on(ssid="Home", ts_login="key_expired"))
    assert again.state == S.State.ERROR and again.error_step == "tailscale key expired"
    back = S.transition(again, on(ssid="Home", ts_up=True, home_online=True,
                                  jellyfin_reachable=True))
    assert back.state == S.State.TS_CONNECTING


def test_other_login_problems_wait_for_the_timeout_then_name_themselves():
    cur = S.MachineState(state=S.State.TS_CONNECTING)
    assert S.transition(cur, on(ssid="Home", ts_login="needs_login")).state == \
        S.State.TS_CONNECTING
    cur.updated = time.time() - 3600
    nxt = S.transition(cur, on(ssid="Home", ts_login="needs_login"))
    assert nxt.error_step == "tailscale not logged in"
    cur.updated = time.time() - 3600
    nxt = S.transition(cur, on(ssid="Home", ts_login="needs_approval"))
    assert nxt.error_step == "tailscale device not approved"


def test_ready_with_expired_key_goes_to_the_error():
    rdy = S.MachineState(state=S.State.READY, ssid="Home")
    lost = S.transition(rdy, on(ssid="Home", ts_login="key_expired"))
    assert lost.state == S.State.TS_CONNECTING
    assert S.transition(lost, on(ssid="Home", ts_login="key_expired")).state == S.State.ERROR


def test_transition_stays_pure_for_login_state():
    o = on(ssid="Home", ts_login="key_expired")
    cur = S.MachineState(state=S.State.TS_CONNECTING)
    before = dict(cur.__dict__)
    S.transition(cur, o)
    assert cur.__dict__ == before and o.ts_login == "key_expired"


# ---------------------------------------------------------------------------
# TV page: home-node row and config notice are wired up
# ---------------------------------------------------------------------------
def test_tv_page_has_the_home_node_row_and_config_notice():
    html = (ROOT / "src/control_app/static/index.html").read_text()
    for needle in ('id="d-home"', 'id="v-home"', 'id="l-home"', 'id="cfg-note"',
                   "config_errors", "home_node", "key_expired", "tailscale key expired"):
        assert needle in html, needle


def test_pair_page_uses_the_scan_known_flag():
    html = (ROOT / "src/control_app/static/pair.html").read_text()
    assert "n.known" in html and "known_networks" not in html


# ---------------------------------------------------------------------------
# watchdog.sh, with stub nmcli / systemctl / curl
# ---------------------------------------------------------------------------
def _watchdog(tmp_path, *, active=False, busy=None, in_range=("Home",),
              profiles=(("preconfigured", "Home"),)):
    fake = tmp_path / "bin"
    fake.mkdir()
    log = tmp_path / "calls.log"
    prof_list = "\n".join(f"{n}:802-11-wireless" for n, _ in profiles)
    ssid_case = "\n".join(f'    "{n}") echo "{s}" ;;' for n, s in profiles)
    (fake / "nmcli").write_text(f"""#!/bin/bash
echo "nmcli $*" >> {log}
case "$*" in
  *"NAME,TYPE connection show"*) printf '%s\\n' "{prof_list}" ;;
  *"802-11-wireless.ssid connection show id"*)
    case "${{@: -1}}" in
{ssid_case}
    esac ;;
  *"ACTIVE device wifi list --rescan no"*) {"echo yes" if active else "echo no"} ;;
  *"SSID device wifi list"*) printf '%s\\n' {" ".join(repr(s) for s in in_range)} ;;
esac
exit 0
""")
    (fake / "systemctl").write_text(f"""#!/bin/sh
echo "systemctl $*" >> {log}
case "$*" in *tailscaled*) exit 0 ;; esac
exit 3
""")
    if busy is None:
        curl = "#!/bin/sh\nexit 7\n"            # app not answering
    else:
        curl = ("#!/bin/sh\necho '{\"state\":\"wifi_connecting\",\"wifi_busy\":%s}'\n"
                % ("true" if busy else "false"))
    (fake / "curl").write_text(curl)
    for f in fake.iterdir():
        f.chmod(0o755)
    p = subprocess.run(["bash", str(ROOT / "scripts/watchdog.sh")], capture_output=True,
                       text=True, timeout=60,
                       env={**os.environ, "PATH": f"{fake}:{os.environ['PATH']}",
                            "PIELLYBOX_WATCHDOG_ONCE": "1"})
    assert p.returncode == 0, p.stderr
    return log.read_text()


def test_watchdog_waits_while_the_app_switches_networks(tmp_path):
    calls = _watchdog(tmp_path, busy=True)
    assert "connection up" not in calls


def test_watchdog_rejoins_a_profile_found_by_ssid(tmp_path):
    calls = _watchdog(tmp_path, busy=False)
    assert "nmcli connection up id preconfigured" in calls


def test_watchdog_heals_when_the_app_does_not_answer(tmp_path):
    calls = _watchdog(tmp_path, busy=None)
    assert "nmcli connection up id preconfigured" in calls


def test_watchdog_leaves_an_active_link_alone_without_scanning(tmp_path):
    calls = _watchdog(tmp_path, active=True, busy=False)
    assert "connection up" not in calls
    # only the cached list is read: no rescanning `device wifi list`
    wifi_lists = [l for l in calls.splitlines() if "device wifi list" in l]
    assert wifi_lists and all("--rescan no" in l for l in wifi_lists)


def test_watchdog_ignores_networks_without_a_profile(tmp_path):
    calls = _watchdog(tmp_path, busy=False, in_range=("Neighbour",))
    assert "connection up" not in calls
