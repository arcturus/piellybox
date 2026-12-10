"""Dev shims — canned hardware state so the full UI flow is testable on a box
without WiFi / Tailscale (the dev VM). The real modules are monkeypatched at
class level BEFORE app.py constructs its managers, so nothing else changes.

Enable per subsystem with env vars (all default off):
  PIELLYBOX_FAKE_WIFI=1        scan() returns a fixed network list; connect()
                              "succeeds" FAKE_WIFI_CONNECT_S seconds later.
  PIELLYBOX_FAKE_TAILSCALE=1   is_up()/home_online() go green after short,
                              staggered delays measured from the moment WiFi
                              connects (so the status dots animate). The
                              Jellyfin reachability check stays REAL (HTTP to
                              cfg.jellyfin_url) — point it at demo.jellyfin.org
                              for a live handoff.

Usage:  dev/run_dev.py imports this and calls install() before `app`.
"""
from __future__ import annotations

import os
import time


# canned scan results, strongest first (mirrors WifiManager.scan ordering)
FAKE_APS = [
    ("Sky_5G", 92, True),
    ("BT-8F3A", 71, True),
    ("CoffeeShop_Guest", 55, False),
    ("eduroam", 38, True),
]

# shared timeline: set when WiFi "connects"; TS delays are relative to it
_T = {"active_at": None}


def install() -> None:
    """Patch WifiManager / TailscaleManager classes. Call before app import."""
    if os.environ.get("PIELLYBOX_FAKE_WIFI") == "1":
        _install_fake_wifi()
    if os.environ.get("PIELLYBOX_FAKE_TAILSCALE") == "1":
        _install_fake_tailscale()


def _install_fake_wifi() -> None:
    from wifi import WifiManager, WifiAp

    connect_s = float(os.environ.get("FAKE_WIFI_CONNECT_S", "4"))
    state = {"ssid": None, "ready_at": 0.0}

    def scan(self):
        aps = FAKE_APS
        filt = os.environ.get("PIELLYBOX_FAKE_AP_FILTER")
        if filt:
            want = {x.strip() for x in filt.split(",")}
            aps = [a for a in aps if a[0] in want]
        return [
            WifiAp(ssid=s, signal=sig, secured=sec) for s, sig, sec in aps
        ]

    def connect(self, ssid: str, password: str = "") -> bool:
        state["ssid"] = ssid
        state["ready_at"] = time.time() + connect_s
        _T["active_at"] = state["ready_at"]  # TS clock starts at wifi-up
        return True

    def active_ssid(self):
        if state["ssid"] and time.time() >= state["ready_at"]:
            return state["ssid"]
        return None

    WifiManager.scan = scan
    WifiManager.connect = connect
    WifiManager.active_ssid = active_ssid
    # AP mode in the VM: no wlan0, but track state so the TV pairing screen
    # (state.ap_on) and /api/pair flow are fully exercisable.
    ap_state = {"on": False}

    def start_ap(self):
        ap_state["on"] = True
        return True

    def stop_ap(self):
        ap_state["on"] = False
        return True

    WifiManager.start_ap = start_ap
    WifiManager.stop_ap = stop_ap
    WifiManager.is_ap_on = lambda self: ap_state["on"]


def _install_fake_tailscale() -> None:
    from tailscale import TailscaleManager

    up_after = float(os.environ.get("FAKE_TS_UP_S", "4"))
    home_after = float(os.environ.get("FAKE_HOME_ONLINE_S", "8"))
    fake_ip = os.environ.get("FAKE_TS_IP", "100.64.0.9")

    def is_up(self):
        t = _T["active_at"]
        return t is not None and time.time() >= t + up_after

    def home_online(self, name, data=None):
        t = _T["active_at"]
        return t is not None and time.time() >= t + home_after

    def self_ip(self, data=None):
        # assigned IP appears as soon as the fake tailnet is "up"
        return fake_ip if is_up(None) else None

    TailscaleManager.is_up = is_up
    TailscaleManager.home_online = home_online
    TailscaleManager.self_ip = self_ip
