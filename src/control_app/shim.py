"""Dev shims — canned hardware state so the full UI flow is testable on a box
without WiFi / Tailscale (the dev VM). The real modules are monkeypatched at
class level BEFORE app.py constructs its managers, so nothing else changes.

Enable per subsystem with env vars (all default off):
  PIELLYBOX_FAKE_WIFI=1        scan() returns a fixed network list; connect()
                              "succeeds" FAKE_WIFI_CONNECT_S seconds later.
                              saved_profiles() lists every network joined
                              since the app started, like nmcli's profile
                              list on the Pi: save=True is a saved profile,
                              save=False ("remember" off) an in-memory one
                              that the Pi lists too until it reboots (the
                              dev app never reboots, so it stays listed).
  PIELLYBOX_FAKE_TAILSCALE=1   is_up()/home_online() go green after short,
                              staggered delays measured from the moment WiFi
                              connects (so the status dots animate). The
                              Jellyfin reachability check stays REAL (HTTP to
                              cfg.jellyfin_url) — point it at demo.jellyfin.org
                              for a live handoff.

  PIELLYBOX_FAKE_PORTAL=<ssid[,ssid]>  (needs FAKE_WIFI) these networks sit
                              behind a captive portal: an open network with
                              that name is added to the scan, connectivity
                              reports "portal" and the fake tailnet stays down
                              until portal_accept() is called (dev/run_dev.py
                              serves the sign-in page at /dev/portal).

  PIELLYBOX_FAKE_LAN_IP=<addr> the app reports this as its own address, so
                              the TV's phone-remote URL reads
                              http://<addr>:<port>/remote instead of the dev
                              machine's real LAN address (screenshots use
                              192.0.2.10). Unset = the real address.

Usage:  dev/run_dev.py imports this and calls install() before `app`, then
install_app(app) after it.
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

# shared timeline: set when WiFi "connects"; TS delays are relative to it.
# "blocked" = the active network's captive portal has not been cleared yet.
_T = {"active_at": None, "blocked": False}

# captive-portal simulation
_PORTAL = {"ssids": set(), "cleared": set(), "active": None}


def portal_ssids() -> set[str]:
    return {x.strip() for x in os.environ.get("PIELLYBOX_FAKE_PORTAL", "").split(",") if x.strip()}


def portal_pending() -> bool:
    """The active fake network is behind a portal nobody has signed in to."""
    a = _PORTAL["active"]
    return bool(a and a in _PORTAL["ssids"] and a not in _PORTAL["cleared"])


def portal_accept() -> None:
    """The sign-in form was submitted: the network opens up."""
    if _PORTAL["active"]:
        _PORTAL["cleared"].add(_PORTAL["active"])
    _T["blocked"] = False
    _T["active_at"] = time.time()  # tailscale can start coming up from now


def portal_expire() -> None:
    """The portal session ran out: back behind the sign-in page."""
    _PORTAL["cleared"].clear()
    _T["blocked"] = portal_pending()


def install() -> None:
    """Patch WifiManager / TailscaleManager classes. Call before app import."""
    if os.environ.get("PIELLYBOX_FAKE_WIFI") == "1":
        _install_fake_wifi()
    if os.environ.get("PIELLYBOX_FAKE_TAILSCALE") == "1":
        _install_fake_tailscale()


def install_app(app_module) -> None:
    """Patch the imported app module. Call after app import."""
    fake_ip = os.environ.get("PIELLYBOX_FAKE_LAN_IP", "").strip()
    if fake_ip:
        app_module._lan_ip = lambda: fake_ip


def _install_fake_wifi() -> None:
    from wifi import WifiManager, WifiAp

    connect_s = float(os.environ.get("FAKE_WIFI_CONNECT_S", "4"))
    state = {"ssid": None, "ready_at": 0.0}
    # SSID -> profile names, as WifiManager.saved_profiles() returns them
    profiles: dict[str, list[str]] = {}

    _PORTAL["ssids"] = portal_ssids()

    def scan(self):
        have = {a[0] for a in FAKE_APS}
        aps = FAKE_APS + [(s, 64, False) for s in sorted(_PORTAL["ssids"] - have)]
        filt = os.environ.get("PIELLYBOX_FAKE_AP_FILTER")
        if filt:
            want = {x.strip() for x in filt.split(",")}
            aps = [a for a in aps if a[0] in want]
        # like the real scan: remember the list (the app looks networks up in
        # it, e.g. to connect to an open one without the pairing hotspot)
        self.last_scan = [
            WifiAp(ssid=s, signal=sig, secured=sec) for s, sig, sec in aps
        ]
        return list(self.last_scan)

    def connect(self, ssid: str, password: str = "", save: bool = True) -> bool:
        # same signature as WifiManager.connect. save=False ("remember" off)
        # makes an in-memory profile on the Pi (`connection add save no`):
        # not written to disk, but listed by saved_profiles() until a reboot
        profiles.setdefault(ssid, [ssid])
        state["ssid"] = ssid
        state["ready_at"] = time.time() + connect_s
        _T["active_at"] = state["ready_at"]  # TS clock starts at wifi-up
        _PORTAL["active"] = ssid
        _T["blocked"] = portal_pending()
        return True

    def saved_profiles(self):
        return {k: list(v) for k, v in profiles.items()}

    def connectivity(self, probe_url: str) -> str:
        return "portal" if (active_ssid(self) and portal_pending()) else "full"

    def portal_url(self, probe_url: str) -> str:
        return f"http://127.0.0.1:{self.port}/dev/portal"

    def active_ssid(self):
        if state["ssid"] and time.time() >= state["ready_at"]:
            return state["ssid"]
        return None

    WifiManager.scan = scan
    WifiManager.connect = connect
    WifiManager.saved_profiles = saved_profiles
    WifiManager.active_ssid = active_ssid
    WifiManager.connectivity = connectivity
    WifiManager.portal_url = portal_url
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
        return t is not None and not _T["blocked"] and time.time() >= t + up_after

    def home_online(self, name, data=None):
        t = _T["active_at"]
        return t is not None and not _T["blocked"] and time.time() >= t + home_after

    def self_ip(self, data=None):
        # assigned IP appears as soon as the fake tailnet is "up"
        return fake_ip if is_up(None) else None

    TailscaleManager.is_up = is_up
    TailscaleManager.home_online = home_online
    TailscaleManager.self_ip = self_ip
