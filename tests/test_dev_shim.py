"""The dev app (dev/run_dev.py: the real app.py on top of shim.py's fake
WifiManager) must keep working when app.py calls the real WifiManager API —
e.g. connect(save=False) from the pairing page with "remember" off."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "control_app"))

import state as S  # noqa: E402
from test_portal import A, sim  # noqa: E402,F401  (fixtures)


@pytest.mark.parametrize("remember", [True, False])
def test_dev_app_pairing_with_remember_on_and_off(A, sim, monkeypatch, remember):  # noqa: F811
    shim, w, _ = sim
    monkeypatch.setattr(A, "wifi", w)            # the shim's fake WiFi, not FakeWifi

    async def no_sleep(_):
        return None
    monkeypatch.setattr(A.asyncio, "sleep", no_sleep)

    async def pair():
        w.start_ap()
        await A.api_pair(A.PairPayload(ssid="Sky_5G", password="pw", remember=remember))
        await asyncio.gather(*A._bg_tasks)
    asyncio.run(pair())
    assert not w.is_ap_on()
    assert A.sm.cur.state == S.State.WIFI_CONNECTING and A.sm.cur.ssid == "Sky_5G"

    A._observe_with_side_effects()                # fires the connect
    obs = A.observe()
    assert obs.wifi_connected and obs.active_ssid == "Sky_5G"
    assert ("Sky_5G" in A.cfg.known_networks) is remember
    # either way NetworkManager lists a profile for it until the Pi reboots
    # (remember off: in memory only, not on disk), so the shim lists one too
    assert w.saved_profiles() == {"Sky_5G": ["Sky_5G"]}
    assert S.transition(A.sm.cur, obs).state != S.State.WIFI_CONNECTING


def test_shim_saved_profiles_list_saved_and_in_memory_connects(sim):
    # like `nmcli connection show` on the Pi before a reboot: a save=False
    # join (`connection add save no`) is listed as well as a saved one
    _, w, _ = sim
    assert w.saved_profiles() == {}
    w.connect("BT-8F3A", "pw", save=False)
    assert w.saved_profiles() == {"BT-8F3A": ["BT-8F3A"]}
    assert w.active_ssid() == "BT-8F3A"
    w.connect("Sky_5G", "pw")
    assert w.saved_profiles() == {"BT-8F3A": ["BT-8F3A"], "Sky_5G": ["Sky_5G"]}
    assert w.has_profile("Sky_5G") and w.has_profile("BT-8F3A")


def test_fake_lan_ip_only_when_set(A, monkeypatch):  # noqa: F811
    """PIELLYBOX_FAKE_LAN_IP (dev only) replaces the phone-remote address, so
    screenshots don't show the capturing machine's LAN address; unset, the
    app's own _lan_ip is left alone."""
    import shim
    monkeypatch.setattr(A, "_lan_ip", lambda: "10.0.0.7")
    monkeypatch.delenv("PIELLYBOX_FAKE_LAN_IP", raising=False)
    shim.install_app(A)
    assert A._remote_url() == f"http://10.0.0.7:{A.PORT}/remote"
    monkeypatch.setenv("PIELLYBOX_FAKE_LAN_IP", "192.0.2.10")
    shim.install_app(A)
    assert A._remote_url() == f"http://192.0.2.10:{A.PORT}/remote"


def test_fake_lan_ip_docs_match_where_it_applies():
    """Only dev/run_dev.py loads the shim, so PIELLYBOX_FAKE_LAN_IP works for
    `dev.sh run` (and the shot scripts built on it) but not in the dev VM:
    `dev.sh shot` screenshots the installed app, which never imports shim.
    docs/development.md must say so rather than "before any other capture"."""
    import re
    root = Path(__file__).resolve().parents[1]
    installed = [*root.glob("src/control_app/*.py"), *root.glob("scripts/*"),
                 *root.glob("services/*")]
    importers = [
        p.relative_to(root).as_posix() for p in installed
        if p.is_file() and p.name != "shim.py"
        and re.search(r"^\s*(import shim|from shim import)", p.read_text(errors="ignore"), re.M)
    ]
    assert importers == []   # the installed app never loads the shim
    callers = [p.relative_to(root).as_posix() for p in root.glob("dev/*.py")
               if "shim.install_app(" in p.read_text()]
    assert callers == ["dev/run_dev.py"]
    doc = " ".join((root / "docs/development.md").read_text().split())
    assert "before any other capture," not in doc
    assert "no effect in the dev VM" in doc
