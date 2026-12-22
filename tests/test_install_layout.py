"""Epic #17 (root-owned code, the kiosk as its own user) and #18 (install.sh
takes a tag or commit, runs nothing when cut short).

install.sh needs root, apt and systemd, so it is not run here as a whole: what
it sets up (owners, modes, users, groups) is read from the script, and the
parts that are plain functions (the tarball URL, moving the old home) are run
with their commands stubbed. The units are parsed to check that root runs
nothing from a place a service user can change, and kiosk-session.sh is run
with stub X / Chromium commands."""
from __future__ import annotations

import configparser
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts" / "install.sh"
KIOSK = ROOT / "scripts" / "kiosk-session.sh"
SERVICES = ROOT / "services"
LAST_LINE = 'main "$@" </dev/null; exit'

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _src() -> str:
    return INSTALL.read_text()


def _main_body() -> str:
    s = _src()
    return s[s.index("\nmain() {\n"):s.rindex("\n}\n")]


def _functions_only(tmp_path) -> Path:
    """install.sh without its last line: every definition, nothing run."""
    lines = _src().rstrip("\n").split("\n")
    assert lines[-1] == LAST_LINE
    f = tmp_path / "install-defs.sh"
    f.write_text("\n".join(lines[:-1]) + "\n")
    return f


def _var(name: str) -> str:
    m = re.search(rf"^{name}=(\S+)", _src(), re.M)
    assert m, name
    return m.group(1)


# ---------------------------------------------------------------------------
# #18: PIELLYBOX_REF takes a branch, a tag or a commit
# ---------------------------------------------------------------------------
def _tarball_url(tmp_path, repo, ref):
    defs = _functions_only(tmp_path)
    return subprocess.run(["bash", "-c", f'source "{defs}"; tarball_url "$1" "$2"', "x", repo, ref],
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("repo,ref,url", [
    ("https://github.com/o/r", "main", "https://github.com/o/r/archive/main.tar.gz"),
    ("https://github.com/o/r/", "v0.1.0", "https://github.com/o/r/archive/v0.1.0.tar.gz"),
    ("https://github.com/o/r.git", "v0.1.0", "https://github.com/o/r/archive/v0.1.0.tar.gz"),
    ("https://github.com/o/r", "0123456789abcdef0123456789abcdef01234567",
     "https://github.com/o/r/archive/0123456789abcdef0123456789abcdef01234567.tar.gz"),
    ("https://github.com/o/r", "29c2cbe", "https://github.com/o/r/archive/29c2cbe.tar.gz"),
    ("https://github.com/o/r", "refs/tags/v0.1.0",
     "https://github.com/o/r/archive/refs/tags/v0.1.0.tar.gz"),
    ("https://github.com/o/r", "refs/heads/feature/x",
     "https://github.com/o/r/archive/refs/heads/feature/x.tar.gz"),
])
def test_tarball_url_takes_branch_tag_or_commit(tmp_path, repo, ref, url):
    p = _tarball_url(tmp_path, repo, ref)
    assert p.returncode == 0, p.stderr
    assert p.stdout == url + "\n"


@pytest.mark.parametrize("ref", ["", "-x", "--help", "a..b", "a b", "x;id", "$(id)", "/main",
                                 "main/", "a//b", "x.lock", "v1?", "a\nb"])
def test_tarball_url_refuses_what_is_not_a_ref(tmp_path, ref):
    p = _tarball_url(tmp_path, "https://github.com/o/r", ref)
    assert p.returncode != 0 and p.stdout == ""


def test_download_uses_tarball_url_and_not_only_branches():
    body = _main_body()
    assert 'REF="${PIELLYBOX_REF:-main}"' in body
    assert 'TARBALL="$(tarball_url "$REPO" "$REF")"' in body
    assert "refs/heads/$REF" not in _src()


# ---------------------------------------------------------------------------
# #18: everything in main(), called on the last line
# ---------------------------------------------------------------------------
STUBBED = ("apt-get curl systemctl useradd usermod gpasswd install mkdir cp rm chown chmod "
           "id python3 tar mktemp ln find visudo getent date mv cat sed grep tr").split()


def _run_piped(tmp_path, text):
    stubs = tmp_path / "stubs"
    stubs.mkdir(exist_ok=True)
    log = tmp_path / "ran.log"
    for name in STUBBED:
        f = stubs / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\nexit 1\n')
        f.chmod(0o755)
    bash = shutil.which("bash")
    p = subprocess.run([bash], input=text, capture_output=True, text=True, timeout=30, cwd=tmp_path,
                       env={"PATH": str(stubs), "HOME": str(tmp_path)})
    return p, (log.read_text() if log.exists() else "")


def test_install_sh_ends_by_calling_main():
    s = _src()
    assert s.rstrip("\n").split("\n")[-1] == LAST_LINE
    # nothing at the top level runs a command: only assignments and definitions
    top = s[:s.index("\nmain() {\n")]
    code = [ln for ln in top.split("\n") if ln.strip() and not ln.lstrip().startswith("#")]
    assert code[0] == "set -euo pipefail"


def test_truncated_piped_download_runs_nothing(tmp_path):
    s = _src()
    cuts = list(range(200, len(s) - len(LAST_LINE) - 1, 613)) + [len(s) - len(LAST_LINE) - 1]
    for cut in cuts:
        p, ran = _run_piped(tmp_path, s[:cut])
        assert ran == "", (cut, ran)
        assert "command not found" not in p.stderr, (cut, p.stderr)


def test_whole_piped_script_does_run(tmp_path):
    # the check above would pass for a script that never runs: this one does
    p, ran = _run_piped(tmp_path, _src())
    assert "curl is required" in p.stderr or ran, p.stderr


# ---------------------------------------------------------------------------
# #17: code and venv root-owned, data with the service users
# ---------------------------------------------------------------------------
def test_users_and_homes():
    assert _var("DEST") == "/opt/piellybox"
    assert _var("APP_USER") == "piellybox"
    assert _var("KIOSK_USER") == "piellybox-kiosk"
    assert _var("APP_HOME") == "/var/lib/piellybox"
    assert _var("KIOSK_HOME") == "/var/lib/piellybox-kiosk"
    body = _main_body()
    assert ('useradd --system --home-dir "$APP_HOME" --no-create-home '
            '--shell /usr/sbin/nologin "$APP_USER"') in body
    assert ('useradd --system --home-dir "$KIOSK_HOME" --no-create-home '
            '--shell /usr/sbin/nologin "$KIOSK_USER"') in body
    # an old box's home was the code tree: moved
    assert 'usermod -d "$APP_HOME" "$APP_USER"' in body
    assert 'install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$APP_HOME"' in body
    assert 'install -d -m 700 -o "$KIOSK_USER" -g "$KIOSK_USER" "$KIOSK_HOME"' in body
    assert '--home "$DEST"' not in body and "--home-dir \"$DEST\"" not in body


def test_groups_kiosk_gets_display_and_sound_app_only_cec():
    body = _main_body()
    m = re.search(r'for g in ([a-z ]+); do\n  if getent group "\$g" >/dev/null; then '
                  r'usermod -aG "\$g" "\$KIOSK_USER"; fi', body)
    assert m and m.group(1).split() == ["video", "render", "audio", "input", "tty"]
    assert 'usermod -aG video "$APP_USER"' in body
    m = re.search(r'for g in ([a-z ]+); do\n  case " \$\(id -nG "\$APP_USER"\) " in\n'
                  r'    \*" \$g "\*\) gpasswd -d "\$APP_USER" "\$g"', body)
    assert m and m.group(1).split() == ["render", "audio", "input", "tty"]
    assert "usermod -aG \"$g\" piellybox" not in body


def test_code_tree_is_made_root_owned_after_the_last_write():
    body = _main_body()
    own = body.index('chown -R root:root "$DEST"')
    assert body.index('chmod -R a+rX,go-w "$DEST"') > own
    for write in ('cp -R "$SRC/src/control_app/." "$DEST/src/control_app/"',
                  'cp -R "$SRC/scripts/."         "$DEST/scripts/"',
                  'python3 -m venv "$DEST/venv"',
                  '"$DEST/venv/bin/pip" install --quiet -r',
                  '-m compileall -q "$DEST/src/control_app"'):
        assert body.index(write) < own, write
    # nothing after it writes into $DEST
    after = body[own:]
    assert not re.search(r'(cp|mv|install|ln|chown|tee)\b[^\n]*"\$DEST/', after.replace(
        '"$DEST/services/"piellybox-*.service /etc/systemd/system/', ""))
    # never handed to a service user again
    assert not re.search(r"chown[^\n]*(piellybox|APP_USER|KIOSK_USER)[^\n]*\$DEST", body)
    assert "cp -r" not in _src()


def test_code_is_copied_fresh_and_an_old_venv_rebuilt():
    body = _main_body()
    assert 'rm -rf "$DEST/src" "$DEST/scripts" "$DEST/services"' in body
    # a venv the service user owned (or a link) is rebuilt, never reused
    assert ('if [ -L "$DEST/venv" ] || { [ -e "$DEST/venv" ] && '
            '[ -n "$(find "$DEST/venv" ! -user root -print -quit)" ]; }; then') in body
    assert body.index('rm -rf "$DEST/venv"') < body.index('python3 -m venv "$DEST/venv"')
    # never installed from $DEST itself (its code is deleted first)
    assert 'die "run install.sh from a checkout or a download, not from $DEST"' in body


def test_config_stays_with_the_app_user_only():
    body = _main_body()
    assert 'chown -R "$APP_USER:$APP_USER" "$CONF"' in body
    assert 'chmod 700 "$CONF"' in body
    assert 'chmod 600 "$CONF/config.yaml"' in body
    # root writes there before the app's user can redirect it
    assert '[ ! -L "$CONF/config.yaml" ] || die' in body
    assert body.index('rm -f "$CONF/config.yaml.tmp"') < body.index("ensure-passphrase")


def test_services_are_stopped_before_homes_move():
    body = _main_body()
    stop = body.index('systemctl stop "$u.service"')
    assert "for u in piellybox-kiosk piellybox-control; do" in body
    assert stop < body.index('usermod -d "$APP_HOME"')
    assert stop < body.index('migrate_old_home "$DEST" "$KIOSK_HOME" "$KIOSK_USER" "$OLD_HOME_BACKUP"')
    assert body.index("migrate_old_home \"$DEST\"") < body.index('rm -rf "$DEST/src"')


def test_sudo_rules_are_only_for_the_app_user():
    m = re.search(r"cat > \"\$SUDOERS_TMP\" <<'EOF'\n(.*?)\nEOF\n", _src(), re.S)
    assert m and "kiosk" not in m.group(1)


def test_kiosk_packages_and_runtime_dir():
    s = _src()
    assert re.search(r"\bxinit xauth x11-xserver-utils\b", s)   # xauth: the X cookie
    assert "d /run/piellybox 0755 root root -" in s
    assert "systemd-tmpfiles --create /etc/tmpfiles.d/piellybox.conf" in s


def test_piellybox_config_link_points_into_root_owned_code():
    assert 'ln -sfn "$DEST/scripts/piellybox-config" /usr/local/bin/piellybox-config' in _main_body()


# ---------------------------------------------------------------------------
# upgrade: the old home inside /opt/piellybox
# ---------------------------------------------------------------------------
def _migrate(tmp_path, old, new, backup):
    defs = _functions_only(tmp_path)
    log = tmp_path / "calls.log"
    script = f'''
set -euo pipefail
source "{defs}"
install() {{
  echo "install $*" >> "{log}"
  while [ $# -gt 0 ]; do
    case "$1" in -m|-o|-g) shift 2 ;; -d) shift ;; *) mkdir -p "$1"; shift ;; esac
  done
}}
chown() {{ echo "chown $*" >> "{log}"; }}
migrate_old_home "$1" "$2" piellybox-kiosk "$3"
'''
    p = subprocess.run(["bash", "-c", script, "x", str(old), str(new), str(backup)],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    return p.stdout, (log.read_text() if log.exists() else "")


def _old_box(tmp_path):
    old = tmp_path / "opt"
    (old / ".chromium-kiosk/Default").mkdir(parents=True)
    (old / ".chromium-kiosk/Default/Cookies").write_text("jellyfin token")
    (old / ".pki/nssdb").mkdir(parents=True)
    (old / ".local/state/wireplumber").mkdir(parents=True)
    (old / ".local/state/wireplumber/default-routes").write_text("hdmi")
    (old / ".cache/chromium").mkdir(parents=True)
    (old / ".bash_history").write_text("x")
    for d in ("src/control_app", "scripts", "services", "venv/bin"):
        (old / d).mkdir(parents=True)
    (old / "src/control_app/app.py").write_text("app")
    (old / ".installed").write_text("")
    (old / ".evil").symlink_to("/etc")
    new = tmp_path / "home"
    new.mkdir()
    return old, new, tmp_path / "backup"


def test_upgrade_moves_profile_and_sound_state_to_the_kiosk_home(tmp_path):
    old, new, backup = _old_box(tmp_path)
    out, calls = _migrate(tmp_path, old, new, backup)
    # the Jellyfin login and the sound state go with the kiosk
    assert (new / ".chromium-kiosk/Default/Cookies").read_text() == "jellyfin token"
    assert (new / ".pki/nssdb").is_dir()
    assert (new / ".local/state/wireplumber/default-routes").read_text() == "hdmi"
    assert f"chown -R piellybox-kiosk:piellybox-kiosk {new}/.chromium-kiosk" in calls
    assert f"chown -R piellybox-kiosk:piellybox-kiosk {new}/.local/state/wireplumber" in calls
    assert f"install -d -m 700 -o piellybox-kiosk -g piellybox-kiosk {new}/.local {new}/.local/state" in calls
    # the app's own files stay; everything else leaves the code tree, root only
    assert sorted(p.name for p in old.iterdir()) == [".installed", "scripts", "services", "src", "venv"]
    assert (old / "src/control_app/app.py").read_text() == "app"
    left = sorted(p.name.rsplit(".", 1)[0] for p in backup.iterdir())
    assert left == [".bash_history", ".cache", ".evil", ".local"]
    assert f"install -d -m 700 -o root -g root {backup}" in calls
    # a link is moved as a link, never followed
    evil = next(p for p in backup.iterdir() if p.name.startswith(".evil"))
    assert evil.is_symlink() and os.readlink(evil) == "/etc"
    assert "/etc" not in calls


def test_upgrade_run_twice_changes_nothing_more(tmp_path):
    old, new, backup = _old_box(tmp_path)
    _migrate(tmp_path, old, new, backup)
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    out, calls = _migrate(tmp_path, old, new, backup)
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before
    assert out == ""


def test_upgrade_keeps_a_profile_already_in_the_kiosk_home(tmp_path):
    old, new, backup = _old_box(tmp_path)
    (new / ".chromium-kiosk").mkdir()
    (new / ".chromium-kiosk/Cookies").write_text("newer")
    _migrate(tmp_path, old, new, backup)
    assert (new / ".chromium-kiosk/Cookies").read_text() == "newer"
    assert any(p.name.startswith(".chromium-kiosk.") for p in backup.iterdir())


def test_upgrade_does_not_follow_a_linked_profile(tmp_path):
    old, new, backup = _old_box(tmp_path)
    shutil.rmtree(old / ".chromium-kiosk")
    target = tmp_path / "elsewhere"
    target.mkdir()
    (old / ".chromium-kiosk").symlink_to(target)
    out, calls = _migrate(tmp_path, old, new, backup)
    assert not (new / ".chromium-kiosk").exists()
    assert "chromium" not in calls
    assert target.is_dir()


def test_fresh_box_has_nothing_to_move(tmp_path):
    out, calls = _migrate(tmp_path, tmp_path / "none", tmp_path / "home", tmp_path / "b")
    assert out == "" and calls == ""


# ---------------------------------------------------------------------------
# units: root runs nothing a service user can change
# ---------------------------------------------------------------------------
# Paths root may run code from: system dirs, the wrappers, and the code tree
# install.sh makes root's (test_code_tree_is_made_root_owned_after_the_last_write).
ROOT_OWNED = ("/usr/bin/", "/usr/sbin/", "/bin/", "/sbin/", "/usr/local/lib/piellybox/",
              "/opt/piellybox/venv/", "/opt/piellybox/src/", "/opt/piellybox/scripts/",
              "/opt/piellybox-src/")
EXEC_KEYS = ("execstartpre", "execstart", "execstartpost", "execstop", "execstoppost",
             "execreload", "execcondition")


def _unit(path: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str.lower
    # repeated keys (two ExecStartPre=): keep them all, one per line
    seen: dict[str, int] = {}
    lines = []
    for ln in path.read_text().splitlines():
        m = re.match(r"^(\w+)=(.*)$", ln)
        if m:
            k = m.group(1)
            seen[k] = seen.get(k, 0) + 1
            ln = f"{k}#{seen[k]}={m.group(2)}"
        lines.append(ln)
    cp.read_string("\n".join(lines))
    return cp


def _get(cp, key):
    return [v for k, v in cp["Service"].items() if k.split("#")[0] == key.lower()]


def _units():
    return sorted(SERVICES.glob("*.service")) + [ROOT / "scripts/lib/piellybox-firstboot.service"]


def test_every_root_step_runs_root_owned_code():
    checked = 0
    for path in _units():
        cp = _unit(path)
        user = (_get(cp, "User") or ["root"])[-1]
        for key in EXEC_KEYS:
            for cmd in _get(cp, key):
                prefix = re.match(r"^[-+@:!]*", cmd).group(0)
                if user != "root" and "+" not in prefix:
                    continue
                words = cmd[len(prefix):].split()
                # the program, and every script it is given (absolute paths that
                # are code, not the /run config files hostapd/dnsmasq read)
                code = [w for w in words if w.startswith("/") and not w.startswith("/run/")]
                assert code, (path.name, cmd)
                for w in code:
                    assert w.startswith(ROOT_OWNED), (path.name, cmd, w)
                checked += 1
    assert checked >= 7


def test_unit_users():
    assert _get(_unit(SERVICES / "piellybox-kiosk.service"), "User") == ["piellybox-kiosk"]
    assert _get(_unit(SERVICES / "piellybox-control.service"), "User") == ["piellybox"]
    assert _get(_unit(SERVICES / "piellybox-watchdog.service"), "User") == ["root"]
    assert _get(_unit(SERVICES / "piellybox-hostapd.service"), "User") == []


def test_kiosk_unit():
    cp = _unit(SERVICES / "piellybox-kiosk.service")
    assert _get(cp, "PAMName") == ["login"]          # PipeWire starts in this session
    assert _get(cp, "WorkingDirectory") == ["~"]      # its home, not the code tree
    assert _get(cp, "RuntimeDirectory") == ["piellybox-kiosk"]
    assert _get(cp, "RuntimeDirectoryMode") == ["0700"]
    assert _get(cp, "ExecStartPre") == ["+/usr/bin/chvt 7",
                                        "-+/opt/piellybox/scripts/kiosk-session.sh prepare"]
    assert _get(cp, "ExecStart") == ["/opt/piellybox/scripts/kiosk-session.sh xinit"]
    # the kiosk gets no config path: it cannot read config.yaml anyway
    assert "/etc/piellybox" not in (SERVICES / "piellybox-kiosk.service").read_text()


def test_control_unit_writes_no_bytecode_into_the_code_tree():
    env = _get(_unit(SERVICES / "piellybox-control.service"), "Environment")
    assert '"PYTHONDONTWRITEBYTECODE=1"' in env
    assert '"DISPLAY=:0"' in env


def test_hostapd_unit_writes_only_config_and_run_dir():
    cp = _unit(SERVICES / "piellybox-hostapd.service")
    assert _get(cp, "ProtectSystem") == ["strict"]
    assert _get(cp, "ProtectHome") == ["yes"]
    assert _get(cp, "ReadWritePaths") == ["-/etc/piellybox -/run/piellybox"]


# ---------------------------------------------------------------------------
# the hotspot unit: root reads and writes nothing in /etc/piellybox
# ---------------------------------------------------------------------------
# `piellybox` owns /etc/piellybox and may start the hotspot unit. config.py
# used to write config.yaml through config.yaml.tmp, following a link put at
# that name (and chowning through it); it no longer does (see the config-write
# tests below), but root still writes nothing there from this unit: with
# ReadWritePaths covering /run/piellybox, a link to dnsmasq.conf would hand
# `piellybox` root's DHCP config (and dnsmasq runs dhcp-script as root).
HOTSPOT_CONFIG = ROOT / "scripts/lib/hotspot-config.sh"
APCONF_PY = ROOT / "src/control_app/apconf.py"
PRIVATE_DIR = "/run/piellybox-hotspot"


def test_hostapd_unit_root_uses_only_its_own_copy_of_the_config():
    cp = _unit(SERVICES / "piellybox-hostapd.service")
    assert _get(cp, "Environment") == [f'"PIELLYBOX_CONFIG_DIR={PRIVATE_DIR}"']
    assert _get(cp, "RuntimeDirectory") == ["piellybox-hotspot"]
    assert _get(cp, "RuntimeDirectoryMode") == ["0700"]
    assert _get(cp, "ExecStartPre") == [
        "/bin/sh /opt/piellybox/scripts/lib/hotspot-config.sh",
        "/opt/piellybox/venv/bin/python /opt/piellybox/src/control_app/apconf.py up"]
    assert _get(cp, "ExecStopPost") == [
        "-/opt/piellybox/venv/bin/python /opt/piellybox/src/control_app/apconf.py down"]
    for key in EXEC_KEYS:
        for cmd in _get(cp, key):
            assert "/etc/piellybox" not in cmd, cmd
    # the script's defaults are the unit's paths
    src = HOTSPOT_CONFIG.read_text()
    assert 'APP_CONF="${PIELLYBOX_APP_CONFIG_DIR:-/etc/piellybox}"' in src
    assert 'APP_USER="${PIELLYBOX_APP_USER:-piellybox}"' in src
    assert "PY=/opt/piellybox/venv/bin/python\n" in src
    assert "APCONF=/opt/piellybox/src/control_app/apconf.py\n" in src
    assert os.access(HOTSPOT_CONFIG, os.X_OK)


def _setpriv_stub(d: Path, log: Path, ensure: str = "run") -> None:
    """setpriv that logs its options and runs the command as this user, with
    the unit's /opt/piellybox paths mapped onto this checkout. ensure="noop"
    makes `apconf.py ensure-passphrase` do nothing (a passphrase removed again
    after it ran), "fail" makes it fail."""
    import sys
    stub = d / "setpriv"
    stub.write_text(f"""#!{sys.executable}
import subprocess, sys
args = sys.argv[1:]
i = args.index("--")
cmd = args[i + 1:]
with open({str(log)!r}, "a") as f:
    f.write("setpriv " + " ".join(args[:i]) + " :: " + " ".join(cmd) + "\\n")
cmd = [{sys.executable!r} if w == "/opt/piellybox/venv/bin/python" else
       {str(APCONF_PY)!r} if w == "/opt/piellybox/src/control_app/apconf.py" else w
       for w in cmd]
if "ensure-passphrase" in cmd and {ensure!r} != "run":
    sys.exit(0 if {ensure!r} == "noop" else 1)
sys.exit(subprocess.run(cmd).returncode)
""")
    stub.chmod(0o755)


def _hotspot_config(tmp_path, ensure="run"):
    log = tmp_path / "setpriv.log"
    d = tmp_path / "stubs"
    d.mkdir(exist_ok=True)
    _setpriv_stub(d, log, ensure)
    private = tmp_path / "private"
    private.mkdir(exist_ok=True)
    env = {"PATH": f"{d}:/usr/bin:/bin", "PIELLYBOX_APP_CONFIG_DIR": str(tmp_path / "etc"),
           "PIELLYBOX_CONFIG_DIR": str(private)}
    p = subprocess.run(["sh", str(HOTSPOT_CONFIG)], capture_output=True, text=True,
                       cwd=tmp_path, timeout=60, env=env)
    return p, (log.read_text() if log.exists() else ""), private


def _apconf_up_as_root(tmp_path, config_dir):
    """apconf.py up as the unit runs it (nmcli / rfkill / ip stubbed)."""
    import sys
    d = tmp_path / "stubs"
    d.mkdir(exist_ok=True)
    for name in ("nmcli", "rfkill", "ip"):
        (d / name).write_text("#!/bin/sh\nexit 0\n")
        (d / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{d}:{os.environ['PATH']}",
           "PIELLYBOX_CONFIG_DIR": str(config_dir),
           "PIELLYBOX_RUN_DIR": str(tmp_path / "run"), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(APCONF_PY), "up"], capture_output=True,
                          text=True, timeout=60, env=env)


def _passphrase(path):
    import yaml
    return (yaml.safe_load(Path(path).read_text()).get("setup_ap") or {}).get("passphrase")


def test_hotspot_config_saves_the_passphrase_as_the_app_user_and_copies_for_root(tmp_path):
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/config.yaml").write_text("setup_ap:\n  ssid: X\n")
    p, log, private = _hotspot_config(tmp_path)
    assert p.returncode == 0, p.stderr
    pw = _passphrase(tmp_path / "etc/config.yaml")
    assert pw and pw not in p.stdout + p.stderr           # saved, not printed
    assert "generated a new one" in p.stdout
    # both steps as `piellybox`, the passphrase one first
    steps = log.splitlines()
    assert len(steps) == 2
    assert all(s.startswith("setpriv --reuid=piellybox --regid=piellybox --init-groups ::")
               for s in steps)
    assert f"PIELLYBOX_CONFIG_DIR={tmp_path / 'etc'} " in steps[0]
    assert steps[0].endswith("ensure-passphrase")
    assert steps[1].endswith(f":: cat {tmp_path / 'etc/config.yaml'}")
    # root's copy: the same file, owner-only, nothing left over
    copy = private / "config.yaml"
    assert copy.read_text() == (tmp_path / "etc/config.yaml").read_text()
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert sorted(x.name for x in private.iterdir()) == ["config.yaml"]
    # and `up` renders the passphrase the TV shows
    p = _apconf_up_as_root(tmp_path, private)
    assert p.returncode == 0, p.stderr
    assert f"wpa_passphrase={pw}\n" in (tmp_path / "run/hostapd.conf").read_text()


def test_hotspot_up_as_root_follows_no_link_the_app_user_planted(tmp_path):
    """The attack from review: no passphrase in config.yaml (removed after the
    first step) and config.yaml.tmp a link to a root file in /run/piellybox.
    Root's `up` saves the passphrase it generates in its own copy only."""
    etc, run = tmp_path / "etc", tmp_path / "run"
    etc.mkdir()
    run.mkdir()
    cfg_text = "setup_ap:\n  ssid: X\n"
    (etc / "config.yaml").write_text(cfg_text)
    secret = run / "secrets-file"
    secret.write_text("root's\n")
    (etc / "config.yaml.tmp").symlink_to(secret)
    p, _, private = _hotspot_config(tmp_path, ensure="noop")
    assert p.returncode == 0, p.stderr
    p = _apconf_up_as_root(tmp_path, private)
    assert p.returncode == 0, p.stderr
    assert secret.read_text() == "root's\n"                  # not truncated or rewritten
    assert (etc / "config.yaml.tmp").is_symlink()
    assert (etc / "config.yaml").read_text() == cfg_text     # root wrote nothing there
    pw = _passphrase(private / "config.yaml")                # but in its own copy
    assert pw and f"wpa_passphrase={pw}\n" in (run / "hostapd.conf").read_text()
    assert not (run / "dnsmasq.conf").is_symlink()


def test_hotspot_config_fails_when_no_passphrase_could_be_saved(tmp_path):
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc/config.yaml").write_text("setup_ap:\n  ssid: X\n")
    p, log, private = _hotspot_config(tmp_path, ensure="fail")
    assert p.returncode != 0
    assert "cat" not in log                                # stopped before the copy
    assert list(private.iterdir()) == []


def test_hotspot_config_fails_without_a_readable_config(tmp_path):
    (tmp_path / "etc").mkdir()
    p, _, private = _hotspot_config(tmp_path, ensure="noop")
    assert p.returncode != 0
    assert list(private.iterdir()) == []                   # no half-written copy


def test_hotspot_config_refuses_the_app_users_directory_as_roots_copy(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "PIELLYBOX_APP_CONFIG_DIR": str(tmp_path),
           "PIELLYBOX_CONFIG_DIR": str(tmp_path)}
    p = subprocess.run(["sh", str(HOTSPOT_CONFIG)], capture_output=True, text=True,
                       timeout=30, env=env)
    assert p.returncode == 1 and "root's own copy" in p.stderr


def test_config_write_does_not_follow_a_link_at_the_tmp_name(tmp_path):
    import sys
    (tmp_path / "config.yaml").write_text("jellyfin_url: http://m:8096\n")
    target = tmp_path / "elsewhere"
    target.write_text("not config\n")
    (tmp_path / "config.yaml.tmp").symlink_to(target)
    code = ("import sys; sys.path.insert(0, 'src/control_app'); import config; "
            "config.Config.load().save()")
    p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True,
                       timeout=60, text=True,
                       env={**os.environ, "PIELLYBOX_CONFIG_DIR": str(tmp_path),
                            "PYTHONDONTWRITEBYTECODE": "1"})
    assert p.returncode == 0, p.stderr
    assert target.read_text() == "not config\n"
    assert (tmp_path / "config.yaml.tmp").is_symlink()       # left alone
    assert "http://m:8096" in (tmp_path / "config.yaml").read_text()
    assert not (tmp_path / "config.yaml").is_symlink()
    assert sorted(f.name for f in tmp_path.iterdir()) == [
        "config.yaml", "config.yaml.tmp", "elsewhere"]        # no temp file left over
    assert (tmp_path / "config.yaml").stat().st_mode & 0o777 == 0o600


def test_config_write_replaces_a_link_at_config_yaml(tmp_path):
    """A link at config.yaml itself is replaced by the file, not written through."""
    import sys
    target = tmp_path / "elsewhere"
    target.write_text("jellyfin_url: http://m:8096\n")
    (tmp_path / "config.yaml").symlink_to(target)
    code = ("import sys; sys.path.insert(0, 'src/control_app'); import config; "
            "config.Config.load().save()")
    p = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True,
                       timeout=60, text=True,
                       env={**os.environ, "PIELLYBOX_CONFIG_DIR": str(tmp_path),
                            "PYTHONDONTWRITEBYTECODE": "1"})
    assert p.returncode == 0, p.stderr
    assert target.read_text() == "jellyfin_url: http://m:8096\n"
    assert not (tmp_path / "config.yaml").is_symlink()


def _pbconfig(tmp_path, cfg_dir, *args):
    """scripts/piellybox-config on cfg_dir; systemctl and python3 are stubs."""
    import sys
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "systemctl").write_text("#!/bin/sh\nexit 0\n")
    (bin_ / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for f in bin_.iterdir():
        f.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}",
               PIELLYBOX_CONFIG_DIR=str(cfg_dir), HOME=str(tmp_path))
    return subprocess.run(["bash", str(ROOT / "scripts/piellybox-config"), *args],
                          env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("args, name", [
    (("set", "home_node", "media"), "config.yaml"),
    (("pairing", "off"), "config.yaml"),
    (("new-ap-passphrase",), "config.yaml"),
    (("forget-phones",), "paired-phones.json"),
])
def test_piellybox_config_does_not_follow_a_link_at_the_tmp_name(tmp_path, args, name):
    """`sudo piellybox-config …` writes in the app user's directory: a link that
    user put at <file>.tmp must not be written or chowned through."""
    cfg = tmp_path / "etc"
    cfg.mkdir()
    (cfg / "config.yaml").write_text("jellyfin_url: http://m:8096\n")
    target = tmp_path / "elsewhere"
    target.write_text("root's\n")
    target.chmod(0o644)
    (cfg / f"{name}.tmp").symlink_to(target)
    p = _pbconfig(tmp_path, cfg, *args)
    assert p.returncode == 0, p.stderr
    assert target.read_text() == "root's\n"
    assert target.stat().st_mode & 0o777 == 0o644
    assert (cfg / f"{name}.tmp").is_symlink()
    assert not (cfg / name).is_symlink() and (cfg / name).stat().st_mode & 0o777 == 0o600
    assert sorted(f.name for f in cfg.iterdir()) == sorted(
        {"config.yaml", name, f"{name}.tmp"})                     # nothing left over


def test_piellybox_config_runs_python_only_from_the_installed_venv():
    src = (ROOT / "scripts/piellybox-config").read_text()
    assert "jellybox-deploy" not in src and "$HOME" not in src
    assert "PY=/opt/piellybox/venv/bin/python" in src


# ---------------------------------------------------------------------------
# kiosk-session.sh, with stub X / Chromium / setpriv
# ---------------------------------------------------------------------------
def _stubs(tmp_path, log):
    d = tmp_path / "stubs"
    d.mkdir(exist_ok=True)
    scripts = {
        "xhost": f'echo "xhost $*" >> "{log}"',
        "xset": "exit 0",
        "xrandr": 'echo "   1280x720     60.00*+"',
        "curl": "exit 0",
        "chromium": f'for a in "$@"; do echo "chromium-arg $a"; done >> "{log}"',
        "xauth": (f'echo "xauth $*" >> "{log}"; while read -r l; do echo "xauth-stdin $l" '
                  f'>> "{log}"; done; : > "$3"'),
        "xinit": f'echo "xinit $* XAUTHORITY=$XAUTHORITY" >> "{log}"',
    }
    for name, body in scripts.items():
        (d / name).write_text(f"#!/bin/sh\n{body}\n")
        (d / name).chmod(0o755)
    return d


def _kiosk(tmp_path, *args, env_extra=None, stubs_extra=None):
    log = tmp_path / "kiosk.log"
    d = _stubs(tmp_path, log)
    for name, body in (stubs_extra or {}).items():
        (d / name).write_text(f"#!/bin/sh\n{body}\n")
        (d / name).chmod(0o755)
    env = {"PATH": f"{d}:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
           "PIELLYBOX_KIOSK_RULES": str(tmp_path / "run/kiosk-host-rules"),
           "RUNTIME_DIRECTORY": str(tmp_path / "kiosk-run"), **(env_extra or {})}
    p = subprocess.run(["sh", str(KIOSK), *args], capture_output=True, text=True, cwd=tmp_path,
                       timeout=30, env=env)
    return p, (log.read_text() if log.exists() else "")


def test_session_profile_cdp_loopback_and_app_user_on_the_display(tmp_path):
    (tmp_path / "run").mkdir()
    (tmp_path / "run/kiosk-host-rules").write_text("MAP jf.example 100.64.0.7\n")
    p, log = _kiosk(tmp_path)
    assert p.returncode == 0, p.stderr
    args = [ln[len("chromium-arg "):] for ln in log.splitlines() if ln.startswith("chromium-arg ")]
    assert f"--user-data-dir={tmp_path}/home/.chromium-kiosk" in args
    assert "--remote-debugging-address=127.0.0.1" in args
    assert "--remote-debugging-port=9222" in args
    assert not [a for a in args if a.startswith("--remote-debugging-address=")
                and a != "--remote-debugging-address=127.0.0.1"]
    assert "--host-resolver-rules=MAP jf.example 100.64.0.7" in args
    assert "--window-size=1280,720" in args
    assert args[-1] == "http://127.0.0.1:8080/"
    assert "xhost +si:localuser:piellybox" in log
    assert log.index("xhost") < log.index("chromium-arg")


def test_session_without_a_pin(tmp_path):
    p, log = _kiosk(tmp_path)
    assert p.returncode == 0, p.stderr
    assert "host-resolver-rules" not in log


def test_xinit_starts_x_with_a_fresh_cookie(tmp_path):
    run = tmp_path / "kiosk-run"
    run.mkdir()
    (run / "Xauthority").write_text("stale")
    p, log = _kiosk(tmp_path, "xinit")
    assert p.returncode == 0, p.stderr
    auth = run / "Xauthority"
    m = re.search(r"^xauth-stdin add :0 \. ([0-9a-f]{32})$", log, re.M)
    assert m, log
    cookie = m.group(1)
    xauth_argv = next(ln for ln in log.splitlines() if ln.startswith("xauth "))
    assert xauth_argv == f"xauth -q -f {auth} source -"   # the cookie is not on argv
    assert cookie not in xauth_argv
    assert stat.S_IMODE(auth.stat().st_mode) == 0o600
    xinit = next(ln for ln in log.splitlines() if ln.startswith("xinit "))
    assert xinit == (f"xinit {KIOSK} -- :0 vt7 -nolisten tcp -nocursor -auth {auth} "
                     f"XAUTHORITY={auth}")


def test_prepare_reads_the_pin_as_the_app_user(tmp_path):
    log = tmp_path / "kiosk.log"
    p, out = _kiosk(tmp_path, "prepare", env_extra={"PIELLYBOX_DIR": "/opt/pb"}, stubs_extra={
        "setpriv": f'echo "setpriv $*" >> "{log}"; echo "MAP jf.example 100.64.0.7"'})
    assert p.returncode == 0, p.stderr
    assert ("setpriv --reuid=piellybox --regid=piellybox --init-groups -- "
            "/opt/pb/venv/bin/python /opt/pb/src/control_app/jellyfin.py chromium-rule") in out
    rules = tmp_path / "run/kiosk-host-rules"
    assert rules.read_text() == "MAP jf.example 100.64.0.7\n"
    assert stat.S_IMODE(rules.stat().st_mode) == 0o644
    assert [f.name for f in (tmp_path / "run").iterdir()] == ["kiosk-host-rules"]


@pytest.mark.parametrize("stub", ["exit 1", 'printf "MAP a 1.2.3.4\\nMAP b 5.6.7.8\\n"'])
def test_prepare_never_fails_and_writes_no_bad_pin(tmp_path, stub):
    (tmp_path / "run").mkdir()
    (tmp_path / "run/kiosk-host-rules").write_text("MAP old 1.1.1.1\n")
    p, _ = _kiosk(tmp_path, "prepare", stubs_extra={"setpriv": stub})
    assert p.returncode == 0, p.stderr
    assert (tmp_path / "run/kiosk-host-rules").read_text() == "\n"


def test_kiosk_session_rejects_unknown_modes(tmp_path):
    p, _ = _kiosk(tmp_path, "bogus")
    assert p.returncode == 2


def test_kiosk_waits_for_the_app_on_the_open_health_endpoint():
    """/api/state needs the kiosk, a token or the local-program rule; the start
    script only needs to know the app answers: /health is open to everyone."""
    src = KIOSK.read_text()
    assert "curl -sf -o /dev/null http://127.0.0.1:8080/health" in src
    assert "/api/state" not in src
