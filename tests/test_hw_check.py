"""hw/check.sh, the read-only security check for a real box: each check says
PASS on a good box, FAIL on a bad one, and never prints a secret. The system
commands (sudo, journalctl, ss, curl, ip) are fakes first on PATH; the script
is sourced, so only its functions run.

Run (from the repo root):  python -m pytest tests -q
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "hw/check.sh"
WIFI = "correct horse battery"
NM_PSK = "another-wifi-secret"
AP = "k7wq-3hzp-c9ma"
ADDED = 'audit: op="connection-add" uuid="x" result="success"'

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@pytest.fixture
def box(tmp_path):
    """run(function, **fakes): the fakes are bash bodies, by command name."""
    conf, nm, logs, bind = (tmp_path / d for d in ("conf", "nm", "log", "bin"))
    for d in (conf, nm, logs, bind, tmp_path / "t"):
        d.mkdir()
    (conf / "config.yaml").write_text(
        f'setup_ap: {{passphrase: "{AP}"}}\n'
        f'known_networks:\n  Home: {{password: "{WIFI}"}}\n  Short: {{password: "abc"}}\n')
    (nm / "x.nmconnection").write_text(f"[wifi-security]\npsk={NM_PSK}\n")

    def run(call, **fakes):
        for name, body in fakes.items():
            (bind / name).write_text("#!/usr/bin/env bash\n" + body + "\n")
            (bind / name).chmod(0o755)
        out = subprocess.run(
            ["bash", "-c", f'. "{SCRIPT}"; PY="{sys.executable}"; CONF="{conf}"; NM_DIR="{nm}"; '
             f'LOG_DIR="{logs}"; TMP="{tmp_path / "t"}"; DEST="{tmp_path / "opt"}"; '
             f'UNITS="{tmp_path / "units"}"; {call}; echo "fails=$FAILS"'],
            capture_output=True, text=True, timeout=30,
            env={**os.environ, "PATH": f"{bind}:{os.environ['PATH']}"})
        text = out.stdout + out.stderr
        for secret in (WIFI, NM_PSK, AP):
            assert secret not in text
        return text
    run.tmp = tmp_path
    return run


def journal(boot, old="", nm=ADDED):
    """A fake journalctl: this boot, NetworkManager's part of it, everything."""
    return (f"case \"$*\" in *-u*) echo '{nm}' ;; "
            f"*-b*) printf '%s\\n' 'started' '{boot}' ;; "
            f"*) printf '%s\\n' 'started' '{boot}' '{old}' ;; esac")


def test_logs_pass_when_a_network_was_set_up_and_no_secret_is_there(box):
    out = box("check_logs", journalctl=journal("nothing here"))
    assert "PASS  no password or Tailscale key" in out
    assert "WARN" not in out and "fails=0" in out


@pytest.mark.parametrize("line", [
    f"COMMAND=/usr/bin/nmcli device wifi connect Home password {WIFI}",
    f"psk {NM_PSK}", f"ap {AP}", "tailscale up --auth-key=tskey-auth-abc123"])
def test_logs_fail_on_any_secret_since_boot(box, line):
    out = box("check_logs", journalctl=journal(line))
    assert "FAIL" in out and "fails=1" in out and "(1 lines)" in out


def test_logs_prove_nothing_when_no_network_was_set_up(box):
    out = box("check_logs", journalctl=journal("nothing", nm="NetworkManager started"))
    assert "SKIP  passwords in the log" in out and "PASS  no password" not in out


def test_an_unreadable_journal_is_not_a_pass(box):
    out = box("check_logs", journalctl="exit 1")
    assert "FAIL  could not read the system journal" in out


def test_a_secret_only_in_older_logs_is_a_warning(box):
    out = box("check_logs", journalctl=journal("nothing", old=f"password {WIFI}"))
    assert "WARN  older logs" in out and "fails=0" in out
    (box.tmp / "log/auth.log.1").write_text(f"password {WIFI}\n")
    out = box("check_logs", journalctl=journal("nothing"))
    assert "WARN  older logs" in out


def test_the_old_shared_passphrase_fails(box):
    (box.tmp / "conf/config.yaml").write_text("setup_ap: {passphrase: piellyboxsetup}\n")
    out = box("check_logs", journalctl=journal("nothing"))
    assert "FAIL  the hotspot still has the old shared passphrase" in out


def test_an_unreadable_config_is_not_a_pass(box):
    (box.tmp / "conf/config.yaml").unlink()
    out = box("check_logs", journalctl=journal("nothing"))
    assert "FAIL  could not read the passwords" in out and "PASS" not in out


GOOD_SUDO = ('case "$*" in *"-U piellybox-kiosk"*) echo "User piellybox-kiosk is not allowed to run sudo on box." ;; '
             '*piellybox-hostapd.service|*/piellybox-nm|*/piellybox-ts) exit 0 ;; *) exit 1 ;; esac')


def test_sudo_rules_pass(box):
    out = box("check_sudo", sudo=GOOD_SUDO)
    assert out.count("PASS") == 8 and "fails=0" in out


def test_sudo_only_asks(box):
    log = box.tmp / "calls"
    box("check_sudo", sudo=f'echo "$*" >> "{log}"; ' + GOOD_SUDO)
    calls = log.read_text().splitlines()
    assert len(calls) == 8 and all(c.startswith("-n -l -U piellybox") for c in calls)


def test_sudo_that_allows_everything_fails(box):
    out = box("check_sudo", sudo="exit 0")
    assert "FAIL  sudo allows piellybox: a root shell" in out and "fails=5" in out


def test_sudo_that_refuses_everything_proves_nothing(box):
    out = box("check_sudo", sudo="exit 1")
    assert "SKIP  commands sudo must refuse" in out and "PASS  sudo refuses" not in out


def test_the_real_wrappers_refuse_and_run_nothing(box):
    wr = box.tmp / "wr"
    wr.mkdir()
    for n in ("nm", "ts"):
        shutil.copy(ROOT / f"scripts/lib/piellybox-{n}.sh", wr / f"piellybox-{n}")
        (wr / f"piellybox-{n}").chmod(0o755)
    ran = box.tmp / "ran"
    out = box(f'WRAPPERS="{wr}"; check_wrappers', nmcli=f'touch "{ran}"', tailscale=f'touch "{ran}"')
    assert out.count("PASS") == 2 and "fails=0" in out and not ran.exists()


@pytest.mark.parametrize("addrs, want", [
    (["127.0.0.1:9222"], "PASS"), (["127.0.0.1:9222", "[::1]:9222"], "PASS"),
    (["0.0.0.0:9222"], "FAIL"), (["127.0.0.1:9222", "192.0.2.7:9222"], "FAIL"),
    (["*:9222"], "FAIL"), ([], "SKIP")])
def test_debug_port(box, addrs, want):
    lines = "".join(f"echo 'LISTEN 0 10 {a} 0.0.0.0:*'\n" for a in addrs)
    out = box("check_debug_port", ss=lines or "true")
    assert out.startswith(want) and "192.0.2.7" not in out


def api(box, open_code="401", other="401", pairing="on"):
    d = box.tmp / "opt/scripts"
    d.mkdir(parents=True)
    (d / "piellybox-config").write_text(f"#!/bin/sh\necho 'phone pairing: {pairing}'\n")
    (d / "piellybox-config").chmod(0o755)
    return box("check_api",
               ip="echo '2: wlan0    inet 192.0.2.10/24 brd 192.0.2.255 scope global wlan0'",
               curl=f'case "$*" in */health*) printf 200 ;; *other-site*) printf {other} ;; '
                    f'*//192.0.2.10:8080/*) printf {open_code} ;; *) printf 000 ;; esac')


def test_api_refuses_strangers(box):
    out = api(box)
    assert out.count("PASS") == 5 and "fails=0" in out and "192.0.2.10" not in out


@pytest.mark.parametrize("kw, n", [({"open_code": "200"}, 3), ({"other": "200"}, 1)])
def test_api_open_to_strangers_fails(box, kw, n):
    assert f"fails={n}" in api(box, **kw)


def test_api_with_pairing_off_is_a_warning(box):
    out = api(box, open_code="200", pairing="off")
    assert "WARN  phone pairing is off" in out and "fails=0" in out


def test_version_check_sees_a_stale_install(box):
    opt, units = box.tmp / "opt", box.tmp / "units"
    (opt / "src").mkdir(parents=True)
    units.mkdir()
    skip = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / "src/control_app", opt / "src/control_app", ignore=skip)
    shutil.copytree(ROOT / "scripts", opt / "scripts", ignore=skip)
    for u in (ROOT / "services").glob("piellybox-*.service"):
        shutil.copy(u, units)
    assert "PASS  the installed code is the same" in box("check_version")
    (opt / "src/control_app/app.py").write_text("old\n")
    assert "differs from this checkout (run install.sh again): src/control_app" in box("check_version")


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="runs as root")
def test_needs_root():
    p = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True)
    assert p.returncode == 2 and "run as root" in p.stderr
