"""Secrets and privileges (epic #17): no WiFi password or Tailscale auth key
in any argv (so in no sudo log or process list), and the `piellybox` user may
run only exact command lines and the two root-owned wrappers, which refuse
anything but the app's own operations.

Run (from the repo root):  python -m pytest tests -q
nmcli / tailscale are fakes put first on PATH; the wrappers run unprivileged
(as root they would ignore PATH and use a fixed one).
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "control_app"))

NM = ROOT / "scripts/lib/piellybox-nm.sh"
TS = ROOT / "scripts/lib/piellybox-ts.sh"
SECRET = "Sup3r-Secret pass"   # with a space: must still be one stdin line
TSKEY = "tskey-auth-kAbC123CNTRL-0123456789abcdef"
UUID = "0b4c1a52-6f0e-4f5e-9b1e-2a3c4d5e6f70"

# A fake nmcli/tailscale: logs its argv as JSON, copies any passwd-file /
# --auth-key=file: it is given (content + mode) into the log, and answers the
# few queries the wrappers make. FAKE_RC (env) makes `up` fail.
FAKE = r'''#!{py}
import json, os, stat, sys
args = sys.argv[1:]
entry = {{"argv": args}}
for i, a in enumerate(args):
    path = None
    if a == "passwd-file" and i + 1 < len(args):
        path = args[i + 1]
    elif a.startswith("--auth-key=file:"):
        path = a[len("--auth-key=file:"):]
    if path:
        entry["file"] = path
        entry["content"] = open(path).read()
        entry["mode"] = oct(stat.S_IMODE(os.stat(path).st_mode))
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(entry) + "\n")
name = os.path.basename(sys.argv[0])
if name == "nmcli":
    if args[:4] == ["-g", "connection.type", "connection", "show"]:
        t = json.loads(os.environ.get("FAKE_TYPES", "{{}}")).get(args[-1])
        if not t:
            sys.exit(10)
        print(t)
    elif args[:2] == ["connection", "add"]:
        con = args[args.index("con-name") + 1]
        print(f"Connection '{{con}}' ({uuid}) successfully added.")
    elif "up" in args:
        sys.exit(int(os.environ.get("FAKE_RC", "0")))
elif name == "tailscale" and args[:1] == ["up"]:
    sys.exit(int(os.environ.get("FAKE_RC", "0")))
'''


@pytest.fixture
def fakes(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("nmcli", "tailscale"):
        f = bin_ / name
        f.write_text(FAKE.format(py=sys.executable, uuid=UUID))
        f.chmod(0o755)
    log = tmp_path / "calls.jsonl"
    secrets = tmp_path / "run" / "secrets"
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_LOG": str(log),
           "PIELLYBOX_SECRET_DIR": str(secrets),
           "FAKE_TYPES": json.dumps({"Home": "802-11-wireless",
                                     "preconfigured": "802-11-wireless",
                                     "-x": "802-11-wireless",
                                     "Wired": "802-3-ethernet"})}

    class F:
        pass
    f = F()
    f.env, f.log, f.secrets = env, log, secrets

    def calls():
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]
    f.calls = calls

    def run(script, *args, stdin=None, **extra):
        return subprocess.run(["bash", str(script), *args], input=stdin, text=True,
                              capture_output=True, timeout=30, env={**env, **extra})
    f.run = run
    return f


def _no_secret_in_argv(calls, *secrets):
    for c in calls:
        for a in c["argv"]:
            for s in secrets:
                assert s not in a, f"secret in argv: {c['argv']}"


# ---------------------------------------------------------------------------
# the app: secrets on stdin, never in an argv
# ---------------------------------------------------------------------------
def _capture_wifi(monkeypatch):
    import wifi
    w = wifi.WifiManager()
    seen = []

    def run(*cmd, timeout=30, input=None):
        seen.append((cmd, input))
        if "connection" in cmd and "show" in cmd:   # saved_profiles(): none
            return subprocess.CompletedProcess(cmd, 0, "", "")
        rc = 4 if cmd[-2:-1] == ("up",) else 0       # no profile to bring up
        return subprocess.CompletedProcess(cmd, rc, "", "")
    monkeypatch.setattr(w, "is_available", lambda: True)
    monkeypatch.setattr(w, "_run", run)
    monkeypatch.setattr(wifi.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(wifi.shutil, "which", lambda name: "/usr/bin/" + name)
    return w, seen


@pytest.mark.parametrize("save", [True, False])
def test_wifi_connect_passes_the_password_on_stdin_only(monkeypatch, save):
    from wifi import nm_wrapper
    w, seen = _capture_wifi(monkeypatch)
    assert w.connect("Home", SECRET, save=save) is True
    for cmd, _ in seen:
        assert not any(SECRET in a for a in cmd), cmd
    priv = [(c, i) for c, i in seen if c[:2] == ("sudo", "-n")]
    assert priv and all(c[2] == nm_wrapper() for c, _ in priv)   # never nmcli itself
    mode = "save" if save else "nosave"
    connect = [(c, i) for c, i in priv if c[3] == "connect"]
    assert connect == [(("sudo", "-n", nm_wrapper(), "connect", mode, "wpa-psk", "Home"),
                        SECRET + "\n")]


def test_tailscale_up_passes_the_key_on_stdin_only(monkeypatch):
    import tailscale
    t = tailscale.TailscaleManager(hostname="box-1")
    seen = []

    def run(*cmd, timeout=30, input=None):
        seen.append((cmd, input))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(t, "is_available", lambda: True)
    monkeypatch.setattr(t, "is_up", lambda: False)
    monkeypatch.setattr(t, "_run", run)
    assert t.up(TSKEY) is True
    assert seen == [(("sudo", "-n", tailscale.ts_wrapper(), "up", "box-1"), TSKEY + "\n")]
    assert t.down() is True
    assert seen[-1] == (("sudo", "-n", tailscale.ts_wrapper(), "down"), None)


def test_wrapper_paths_prefer_the_installed_root_owned_copy(monkeypatch):
    import tailscale
    import wifi
    assert wifi.nm_wrapper() == str(NM) or wifi.nm_wrapper() == "/usr/local/lib/piellybox/piellybox-nm"
    monkeypatch.setattr(wifi.os.path, "exists", lambda p: True)
    assert wifi.nm_wrapper() == "/usr/local/lib/piellybox/piellybox-nm"
    assert tailscale.ts_wrapper() == "/usr/local/lib/piellybox/piellybox-ts"
    monkeypatch.setattr(wifi.os.path, "exists", lambda p: False)
    assert wifi.nm_wrapper() == str(NM)
    assert tailscale.ts_wrapper() == str(TS)


def test_app_through_the_real_wrapper_end_to_end(monkeypatch, fakes):
    """WifiManager -> _run_priv (no sudo here) -> piellybox-nm -> fake nmcli."""
    import wifi
    w = wifi.WifiManager()
    monkeypatch.setattr(w, "is_available", lambda: True)
    monkeypatch.setattr(wifi.os, "geteuid", lambda: 0)   # skip sudo, run directly
    for k in ("PATH", "FAKE_LOG", "PIELLYBOX_SECRET_DIR", "FAKE_TYPES"):
        monkeypatch.setenv(k, fakes.env[k])
    monkeypatch.setattr(w, "saved_profiles", lambda: {})
    assert w.connect("Cafe", SECRET, save=False) is True
    calls = fakes.calls()
    _no_secret_in_argv(calls, SECRET)
    up = [c for c in calls if "passwd-file" in c["argv"]]
    assert up and up[0]["content"] == f"802-11-wireless-security.psk:{SECRET}\n"
    assert not os.path.exists(up[0]["file"])       # removed after use


# ---------------------------------------------------------------------------
# piellybox-nm
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("save,flag", [("save", "yes"), ("nosave", "no")])
def test_nm_connect_uses_a_passwd_file_and_removes_it(fakes, save, flag):
    p = fakes.run(NM, "connect", save, "wpa-psk", "Home", stdin=SECRET + "\n")
    assert p.returncode == 0, p.stderr
    calls = fakes.calls()
    _no_secret_in_argv(calls, SECRET)
    assert calls[0]["argv"] == ["connection", "add", "save", flag, "type", "wifi",
                                "con-name", "Home", "ssid", "Home",
                                "wifi-sec.key-mgmt", "wpa-psk"]
    up = calls[1]
    assert up["argv"][:5] == ["-w", "50", "connection", "up", "uuid"]
    assert up["argv"][5] == UUID and up["argv"][6] == "passwd-file"
    assert up["content"] == f"802-11-wireless-security.psk:{SECRET}\n"
    assert up["mode"] == "0o600"
    assert Path(up["file"]).parent == fakes.secrets
    assert stat.S_IMODE(fakes.secrets.stat().st_mode) == 0o700
    assert not os.path.exists(up["file"]) and list(fakes.secrets.iterdir()) == []
    assert len(calls) == 2


def test_nm_connect_open_network_reads_no_password(fakes):
    p = fakes.run(NM, "connect", "save", "open", "Cafe", stdin="")
    assert p.returncode == 0, p.stderr
    calls = fakes.calls()
    assert calls[0]["argv"] == ["connection", "add", "save", "yes", "type", "wifi",
                                "con-name", "Cafe", "ssid", "Cafe"]
    assert calls[1]["argv"] == ["-w", "50", "connection", "up", "uuid", UUID]


def test_nm_connect_failure_removes_the_new_profile_and_the_secret(fakes):
    p = fakes.run(NM, "connect", "nosave", "sae", "Home", stdin=SECRET, FAKE_RC="4")
    assert p.returncode == 4
    calls = fakes.calls()
    assert calls[-1]["argv"] == ["connection", "delete", "uuid", UUID]
    assert list(fakes.secrets.iterdir()) == []


def test_nm_up_and_delete_run_fixed_command_lines(fakes):
    assert fakes.run(NM, "up", "preconfigured").returncode == 0
    assert fakes.run(NM, "delete", "Home").returncode == 0
    argvs = [c["argv"] for c in fakes.calls()]
    assert ["connection", "up", "id", "preconfigured"] in argvs
    assert ["connection", "delete", "id", "Home"] in argvs


@pytest.mark.parametrize("args", [
    ("up",), ("up", "Home", "passwd-file", "/etc/shadow"), ("up", "--ask"),
    ("up", "-x"), ("delete",), ("delete", "Home", "extra"), ("delete", "--help"),
    ("up", "Wired"), ("delete", "Wired"), ("up", "Nope"),
    ("connect", "save", "wpa-psk"), ("connect", "save", "wpa-psk", "Home", "x"),
    ("connect", "maybe", "open", "Home"), ("connect", "save", "wep", "Home"),
    ("connect", "save", "open", "-Home"), ("connect", "save", "open", "--ask"),
    ("connect", "save", "open", "x" * 33), ("connect", "save", "open", "a\nb"),
    ("connect", "save", "open", ""),
    ("connection", "up", "id", "Home"), ("radio", "wifi", "off"), (),
])
def test_nm_wrapper_refuses_anything_else(fakes, args):
    p = fakes.run(NM, *args, stdin=SECRET)
    assert p.returncode == 2, (args, p.stdout, p.stderr)
    # nothing but the read-only profile-type lookup ever ran
    for c in fakes.calls():
        assert c["argv"][:4] == ["-g", "connection.type", "connection", "show"]


@pytest.mark.parametrize("sec,pw", [
    ("wpa-psk", ""), ("wpa-psk", "short"), ("wpa-psk", "x" * 65),
    ("wpa-psk", "has\tcontrol"), ("sae", ""),
])
def test_nm_wrapper_refuses_bad_passwords(fakes, sec, pw):
    p = fakes.run(NM, "connect", "save", sec, "Home", stdin=pw)
    assert p.returncode == 2
    assert fakes.calls() == []


def test_nm_wrapper_accepts_a_32_byte_utf8_ssid(fakes):
    ssid = "é" * 16   # 32 bytes
    assert fakes.run(NM, "connect", "save", "open", ssid).returncode == 0
    assert fakes.run(NM, "connect", "save", "open", ssid + "x").returncode == 2


# ---------------------------------------------------------------------------
# piellybox-ts
# ---------------------------------------------------------------------------
def test_ts_up_uses_a_key_file_and_removes_it(fakes):
    p = fakes.run(TS, "up", "piellybox", stdin=TSKEY + "\n")
    assert p.returncode == 0, p.stderr
    (c,) = fakes.calls()
    _no_secret_in_argv([c], TSKEY)
    f = c["file"]
    assert c["argv"] == ["up", f"--auth-key=file:{f}", "--hostname=piellybox",
                         "--accept-routes=false"]
    assert c["content"].strip() == TSKEY and c["mode"] == "0o600"
    assert not os.path.exists(f)


def test_ts_down(fakes):
    assert fakes.run(TS, "down").returncode == 0
    assert [c["argv"] for c in fakes.calls()] == [["down"]]


@pytest.mark.parametrize("args,key", [
    (("up", "piellybox", "--ssh"), TSKEY), (("up", "--ssh"), TSKEY),
    (("up",), TSKEY), (("up", "a b"), TSKEY), (("up", "-x"), TSKEY),
    (("up", "x" * 64), TSKEY), (("down", "--accept-risk=all"), ""),
    (("up", "piellybox"), ""), (("up", "piellybox"), "tskey with space"),
    (("up", "piellybox"), "file:/etc/shadow"), (("login",), TSKEY),
    (("set", "--ssh"), ""), ((), ""),
])
def test_ts_wrapper_refuses_anything_else(fakes, args, key):
    p = fakes.run(TS, *args, stdin=key)
    assert p.returncode == 2, (args, p.stderr)
    assert fakes.calls() == []


# ---------------------------------------------------------------------------
# install.sh: sudoers and the wrappers
# ---------------------------------------------------------------------------
def _sudoers() -> str:
    src = (ROOT / "scripts/install.sh").read_text()
    m = re.search(r"cat > \"\$SUDOERS_TMP\" <<'EOF'\n(.*?)\nEOF\n", src, re.S)
    assert m
    return m.group(1) + "\n"


def test_sudoers_has_no_wildcards_and_only_the_wrappers():
    text = _sudoers()
    assert "*" not in text
    assert "/usr/bin/tailscale" not in text
    assert text.splitlines()[0] == "piellybox ALL=(root) NOPASSWD: \\"
    cmds = [ln.strip().rstrip(" ,\\") for ln in text.splitlines()[1:]]
    assert cmds == [
        "/usr/bin/systemctl start piellybox-hostapd.service",
        "/usr/bin/systemctl stop piellybox-hostapd.service",
        "/usr/bin/systemctl start piellybox-dnsmasq.service",
        "/usr/bin/systemctl stop piellybox-dnsmasq.service",
        "/usr/bin/nmcli radio wifi on",
        "/usr/local/lib/piellybox/piellybox-nm",
        "/usr/local/lib/piellybox/piellybox-ts",
    ]


def _log_defaults() -> str:
    src = (ROOT / "scripts/install.sh").read_text()
    m = re.search(r"^SUDOERS_LOG_DEFAULTS='([^']*)'$", src, re.M)
    assert m
    return m.group(1)


def test_sudoers_log_defaults_are_optional_in_install_sh():
    """The !log_allowed line is defence in depth: install.sh adds it only when
    visudo accepts it (sudo-rs, e.g. GitHub's Ubuntu runners, rejects it), and
    must never abort the install over it."""
    src = (ROOT / "scripts/install.sh").read_text()
    assert _log_defaults() == "Defaults:piellybox !log_allowed, !log_input, !log_output"
    assert "log_allowed" not in _sudoers()       # not in the mandatory part
    assert 'if visudo -cf "$SUDOERS_TRY"' in src  # tried, with a fallback


def _visudo_check(tmp_path, text):
    visudo = shutil.which("visudo") or (os.path.exists("/usr/sbin/visudo") and "/usr/sbin/visudo")
    if not visudo:
        pytest.skip("visudo not installed")
    f = tmp_path / "sudoers"
    f.write_text(text)
    p = subprocess.run([visudo, "-cf", str(f)], capture_output=True, text=True)
    out = p.stdout + p.stderr
    if p.returncode != 0 and "ermission denied" in out and str(f) not in out:
        pytest.skip(f"visudo cannot run unprivileged here: {out.strip()}")
    return p.returncode, out


def test_sudoers_passes_visudo(tmp_path):
    # the rules that are always installed must pass any visudo
    rc, out = _visudo_check(tmp_path, _sudoers())
    assert rc == 0, out


def test_sudoers_with_log_defaults_passes_or_is_rejected_for_that_setting(tmp_path):
    # with the optional line: classic sudo accepts it; a sudo that doesn't know
    # the setting may reject it — that is the fallback install.sh handles
    rc, out = _visudo_check(tmp_path, _log_defaults() + "\n" + _sudoers())
    assert rc == 0 or "log_allowed" in out, out


def test_install_puts_the_wrappers_root_owned_outside_the_app_dir():
    src = (ROOT / "scripts/install.sh").read_text()
    assert 'WRAPPERS=/usr/local/lib/piellybox' in src
    assert ('install -m 755 -o root -g root "$SRC/scripts/lib/piellybox-nm.sh" '
            '"$WRAPPERS/piellybox-nm"') in src
    assert ('install -m 755 -o root -g root "$SRC/scripts/lib/piellybox-ts.sh" '
            '"$WRAPPERS/piellybox-ts"') in src


def test_wrappers_ignore_path_and_secret_dir_as_root():
    for f in (NM, TS):
        s = f.read_text()
        assert 'PATH=/usr/sbin:/usr/bin:/sbin:/bin' in s
        assert 'SECRET_DIR=/run/piellybox/secrets' in s
        assert os.access(f, os.X_OK)
        assert "set -x" not in s
