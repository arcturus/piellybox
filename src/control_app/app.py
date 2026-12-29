"""FastAPI control app — the single process on the Pi.

Serves:
  /            kiosk SPA (TV)
  /ws          WebSocket live state for the SPA
  /pair        phone-pairing page (served from the setup AP)
  /api/pair    POST {ssid, password} -> connect + remember
  /api/config  GET/PUT jellyfin_url, device_name, ts_auth_key (the hotspot
               passphrase only to the local kiosk, see _from_kiosk)
  /api/qr/hotspot  QR to join the setup hotspot (local kiosk only)
  /remote      phone touchpad/keyboard page, driven over /ws-remote
  /api/portal/{open,close}  show / leave a captive portal's sign-in page
  /api/kiosk/{menu,jellyfin}  PiellyBox menu on the TV / back to Jellyfin
  /api/auth/*  phone pairing: the code on the TV -> a device token (epic #1)
  /health      liveness, always open

Who may call what (epic #1, see _deny and docs/architecture.md): the TV's own
page (the "kiosk": loopback, the UI's own origin and Host) needs no token;
anything else needs a device token from pairing, unless require_pairing is
off in config.yaml. Requests from another site are refused either way, and
so are requests whose Host is not one of the box's own names or an IP
address on the pairing routes, and with pairing off on every API route
(_box_host: DNS rebinding).

On the Pi, piellybox-control.service runs this under systemd and
piellybox-kiosk.service points Chromium --kiosk at http://127.0.0.1:8080. The
app listens on all interfaces so the phone can reach /pair on the setup
hotspot (192.168.4.1:8080) and /remote on the LAN.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import socket
import time
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
from starlette.requests import HTTPConnection
import qrcode

import auth
import config as _config
from config import Config, ensure_ap_passphrase
from state import StateMachine, Observation, State, MachineState
from tailscale import TailscaleManager
from wifi import WRONG_PASSWORD, WifiManager, wifi_join_payload
import input_bridge
import jellyfin
from pointer import PointerRouter, CDP_KEYS as _CDP_KEYS

STATIC = Path(__file__).parent / "static"
PORT = int(os.environ.get("PIELLYBOX_PORT", "8080"))
log = logging.getLogger("piellybox.app")

cfg = Config.load()
if cfg.ap_passphrase_source != "file":
    # no passphrase in config.yaml (install.sh normally writes one): make this
    # box's own now and save it, so the TV shows what hostapd will use. Never
    # a shared fallback. A config.yaml the app could not use is never
    # rewritten with defaults: at most the passphrase is patched into it.
    try:
        if ensure_ap_passphrase(cfg) == "unsaved":
            log.error("config.yaml could not be used and the setup hotspot "
                      "passphrase could not be added to it safely: left the file "
                      "as it is (the hotspot will not start until it is fixed)")
        else:
            log.warning("config.yaml had no usable setup hotspot passphrase: "
                        "generated one for this box and saved it")
    except OSError as e:
        log.error("could not save the generated setup hotspot passphrase: %s", e)
wifi = WifiManager(ap_ssid=cfg.setup_ap_ssid, ap_ip=cfg.setup_ap_ip, port=PORT)
ts = TailscaleManager(hostname=cfg.ts_hostname)

# home node name we look for in `tailscale status` (MagicDNS host of jellyfin).
# Configurable via config.yaml (`tailscale.home_node`); env var still wins in dev.
# Read on every poll so a change through /api/config applies without a restart.
def home_node() -> str:
    return os.environ.get("PIELLYBOX_HOME_NODE") or cfg.home_node


def _jellyfin_reachable(url: str) -> bool:
    # Jellyfin's liveness endpoint is /health (200 "Healthy"), reached at the
    # pinned jellyfin_address when one is configured.
    return jellyfin.reachable(url, cfg.jellyfin_address)


# last captive-portal probe: (ssid, monotonic time, result)
_probe_last: tuple[str | None, float, str] = (None, 0.0, "full")


def _connectivity(active: str | None, all_green: bool) -> str:
    """Captive-portal probe for the network we are on.

    Skipped while the home link is fully up (nothing to explain, and playback
    should not share the link with probes). A "full" answer is trusted for a
    few polls; anything else is re-checked every poll so the TV reacts as soon
    as the sign-in page has been completed.
    """
    global _probe_last
    if not active or all_green or not cfg.portal_probe_url:
        return "full"
    ssid, at, res = _probe_last
    if ssid == active and res == "full" and time.monotonic() - at < 10:
        return res
    res = wifi.connectivity(cfg.portal_probe_url)
    _probe_last = (active, time.monotonic(), res)
    return res


def observe() -> Observation:
    """Read the world for the state machine. Runs in an executor thread."""
    global _ts_dns_name
    active = wifi.active_ssid()
    # While connected (i.e. during playback) nothing needs a fresh scan, and
    # scanning takes the single radio off-channel every few seconds.
    aps = wifi.last_scan if (active and wifi.last_scan) else wifi.scan()
    # Networks PiellyBox paired, and networks NetworkManager has a saved
    # profile for (e.g. set up in Raspberry Pi Imager): the boot splash waits
    # for those instead of showing the picker. Not looked up while connected.
    profiles = {} if active else wifi.saved_profiles()
    known_in_range = [
        a.ssid for a in aps
        if (a.ssid in cfg.known_networks or a.ssid in profiles)
        and a.ssid not in _failed
    ]
    if os.environ.get("PIELLYBOX_NO_AUTOCONNECT"):
        # demo/manual mode: don't treat any network as auto-connectable, so the
        # state machine falls through to the picker instead of scanning forever.
        known_in_range = []
    ts_up = ts.is_up()
    # read even when down: it says why (expired key, logged out, …)
    st = ts.status_json()
    home_online = ts.home_online(home_node(), st) if ts_up else False
    _ts_dns_name = ts.self_dns_name(st) or _ts_dns_name
    jellyfin_ok = _jellyfin_reachable(cfg.jellyfin_url) if (ts_up and home_online) else False
    return Observation(
        wifi_connected=active is not None,
        active_ssid=active,
        known_in_range=known_in_range,
        ts_up=ts_up,
        home_online=home_online,
        jellyfin_reachable=jellyfin_ok,
        ap_on=wifi.is_ap_on(),
        ts_ip=ts.self_ip(st) if ts_up else None,
        jellyfin_url=cfg.jellyfin_url,
        connectivity=_connectivity(active, bool(ts_up and home_online and jellyfin_ok)),
        ts_login="" if ts_up else ts.login_state(st),
    )


# ssid currently being attempted, so the 3s poller doesn't re-fire nmcli
# (re-deleting the profile every tick could prevent the connect from landing).
# Reset by every user-driven connect/retry (see _new_attempt).
_attempt: str | None = None
# known networks whose auto-connect failed this session (e.g. the password
# changed): skipped at boot so the splash falls through to the picker.
_failed: set[str] = set()
# passwords typed on the pairing page with "remember" off: used for the one
# connect, never written to config.
_pending_pw: dict[str, str] = {}
# networks paired with "remember" off: joined without a saved NetworkManager
# profile (in-memory only), so nothing rejoins them after a reboot
_unsaved: set[str] = set()
# networks known only through a saved NetworkManager profile (no password in
# config.yaml) whose profile failed to connect: picking one again goes to
# phone pairing, so a new password can be typed
_profile_failed: set[str] = set()
# a WifiManager.connect is running right now (the watchdog must not
# reconnect behind its back; see _wifi_busy)
_connecting = False
# tailscale auth key we already tried (don't burn CPU retrying a bad key)
_ts_key_tried: str | None = None
# the connect for the network in wifi_connecting: its SSID, when the last try
# ended (monotonic) and why it failed ("" = no failure yet). The poller retries
# "not found" / other failures until the state machine's 60 s window ends;
# a wrong password ends the attempt at once (state.transition).
_try: dict = {"ssid": None, "at": 0.0, "error": ""}
RETRY_SEEN_S = 3.0    # retry this soon once the network shows up in a scan
RETRY_BLIND_S = 10.0  # otherwise (the scan list may lag behind)
# networks whose password was just turned down: picking one on the TV goes to
# phone pairing (a new password) instead of trying the stored one again
_bad_password: set[str] = set()
# the network last sent from the pairing page with "remember" on: a wrong
# password for it is taken out of config.yaml again
_paired_ssid: str | None = None
# last TV-remote / phone input (monotonic): the setup hotspot starts by itself
# after cfg.setup_ap_auto_start seconds without any (see _hotspot_keeper_tick)
_last_input = time.monotonic()
# when the setup hotspot was first seen up (monotonic), for setup_ap.idle_stop
_ap_since: float | None = None
# no automatic hotspot start before this (monotonic): set when one failed or
# when the hotspot just went down
_auto_ap_after = 0.0
# the running hotspot was started by the keeper (not picked on the TV), and
# the box had networks it can join by itself (config.yaml or NetworkManager)
# when it did: then nobody using it stops it after AUTO_AP_UNUSED_S
_ap_auto = False
_ap_has_known = False
# the hotspot's DHCP leases and _last_input when it was first seen up: a new
# or changed lease (a phone joined) or newer input sets _ap_used
_ap_leases0: frozenset = frozenset()
_ap_input0 = 0.0
_ap_used = False
# an automatic hotspot on a box with known networks, with no input, no phone
# request and no phone joined, stops after this many seconds (or idle_stop if
# that is shorter): a router that is rebooting, or slower than the Pi to come
# back after a power cut, must not keep the box off it for idle_stop
AUTO_AP_UNUSED_S = 120


def _note_input() -> None:
    """Someone is using the box (TV remote, phone, pairing page)."""
    global _last_input
    _last_input = time.monotonic()


def _new_attempt() -> None:
    """A user asked for a (re)connect: forget what was tried before."""
    global _attempt, _probe_last, _ts_key_tried
    _attempt = None
    _try.update(ssid=None, at=0.0, error="")
    _failed.clear()
    _probe_last = (None, 0.0, "full")  # re-probe for a captive portal now
    # a first join that failed (e.g. tried before DHCP had finished) gets
    # another go with the same key, instead of needing an app restart
    _ts_key_tried = None


def _password_for(ssid: str) -> str:
    # a "remember off" password stays in memory for the retries of its
    # attempt; dropped when it worked or was turned down
    if ssid in _pending_pw:
        return _pending_pw[ssid]
    net = cfg.known_networks.get(ssid)
    return net.password if net else ""


def _wifi_connect(ssid: str) -> bool:
    """WifiManager.connect with this network's password and "remember" choice."""
    global _connecting
    pw = _password_for(ssid)
    _connecting = True
    try:
        if ssid in _unsaved:
            ok = wifi.connect(ssid, pw, save=False)
        else:
            ok = wifi.connect(ssid, pw)
    finally:
        _connecting = False
    if not ok and ssid not in cfg.known_networks and ssid not in _unsaved:
        _profile_failed.add(ssid)
    return ok


def _try_connect(ssid: str) -> None:
    """One connect try for the network the TV waits for; records why it failed."""
    _try.update(ssid=ssid, at=time.monotonic(), error="")
    if _wifi_connect(ssid):
        return
    err = getattr(wifi, "last_error", "") or "failed"
    _try.update(at=time.monotonic(), error=err)
    log.warning("wifi connect to %r failed (%s)", ssid, err)
    if err == WRONG_PASSWORD:
        _wrong_password(ssid)


def _retry_due(ssid: str) -> bool:
    """Try again? Not after a wrong password; soon once the network is in the
    scan (the poller scans every tick while offline), otherwise now and then."""
    if _try["ssid"] != ssid or _try["error"] in ("", WRONG_PASSWORD):
        return False
    seen = any(a.ssid == ssid for a in wifi.last_scan)
    return time.monotonic() - _try["at"] >= (RETRY_SEEN_S if seen else RETRY_BLIND_S)


def _wrong_password(ssid: str) -> None:
    """The network turned the password down: don't keep using it."""
    global _paired_ssid
    _bad_password.add(ssid)
    _pending_pw.pop(ssid, None)
    if ssid == _paired_ssid:
        # just typed on the pairing page with "remember" on: don't keep a
        # password that never worked in config.yaml
        _paired_ssid = None
        if ssid in cfg.known_networks:
            cfg.forget_network(ssid)


def _connected(ssid: str) -> None:
    """The network the TV waited for is up."""
    global _paired_ssid
    _pending_pw.pop(ssid, None)
    _bad_password.discard(ssid)
    if ssid == _paired_ssid:
        _paired_ssid = None
    _try.update(ssid=None, at=0.0, error="")


def _wifi_busy() -> bool:
    """The app is changing networks: a connect is running, the TV waits for
    the picked network, or the setup hotspot is up. The watchdog reads this
    from /api/state and leaves the radio alone meanwhile."""
    return bool(_connecting or sm.cur.state == State.WIFI_CONNECTING or wifi.is_ap_on())


def _tailscale_bringup(obs: Observation) -> None:
    """First-run tailnet join with the one-time key from config.yaml."""
    global _ts_key_tried
    key = cfg.ts_auth_key
    if not (obs.wifi_connected and not obs.ts_up and key and key != _ts_key_tried):
        return
    if obs.connectivity == "portal":
        return  # no internet yet: don't burn the one try on this key
    _ts_key_tried = key
    if ts.up(key):
        cfg.ts_auth_key = ""  # single-use: don't keep it on disk
        cfg.save()
    else:
        log.warning("tailscale up with the configured auth key failed")


def _observe_with_side_effects() -> Observation:
    global _attempt
    obs = observe()
    cur = sm.cur
    if cur.state == State.WIFI_CONNECTING and cur.ssid:
        # also when another network is still active (re-pick while online)
        if obs.active_ssid == cur.ssid:
            _attempt = None
            _connected(cur.ssid)
        elif _attempt != cur.ssid:
            _attempt = cur.ssid
            _try_connect(cur.ssid)
        elif _retry_due(cur.ssid):
            # e.g. right after the pairing hotspot stopped, NetworkManager's
            # scan list does not have the network yet: "not found"
            _try_connect(cur.ssid)
        # the pure state machine turns this into the TV's error screen
        obs.connect_error = _try["error"] if _try["ssid"] == cur.ssid else ""
    elif obs.wifi_connected:
        _attempt = None
        _failed.clear()
    elif (
        sm.cur.state in (State.SPLASH, State.WIFI_SCAN)
        and obs.known_in_range
        and not os.environ.get("PIELLYBOX_NO_AUTOCONNECT")
    ):
        # boot with a known network in range: connect to the strongest one.
        # (We don't flip to WIFI_CONNECTING here — that's for picker flow —
        # so the UI just shows the splash until wifi comes up.)
        ssid = obs.known_in_range[0]
        if _attempt != ssid:
            _attempt = ssid
            if not _wifi_connect(ssid):
                log.warning("auto-connect to known network %r failed", ssid)
                _failed.add(ssid)  # next tick tries the next one / the picker
    _tailscale_bringup(obs)
    return obs


sm = StateMachine(observe=_observe_with_side_effects, interval=3.0)

# phone-as-mouse: pointer router (CDP primary, xdotool fallback)
pointer = PointerRouter(cdp_port=int(os.environ.get("PIELLYBOX_CDP_PORT", "9222")))

# ---------------------------------------------------------------------------
# Kiosk navigation: the control app can send the kiosk tab to another page
# (a captive portal's sign-in page) and bring it back to its own UI, from
# Jellyfin too (epic #2: the return key, the phone, auto-return).
# ---------------------------------------------------------------------------
HOME_URL = f"http://127.0.0.1:{PORT}/"
# True while the kiosk tab shows a captive portal's sign-in page instead of
# the PiellyBox UI.
_portal_open = False
# True while the PiellyBox screens were asked for on purpose (return key,
# phone): in `ready` the TV page then shows the status menu with "Back to
# Jellyfin" instead of handing off to Jellyfin by itself. In memory only: a
# control-app restart hands off again.
_menu_open = False
# monotonic time the state was first seen out of `ready` (None while ready):
# the auto-return waits kiosk.auto_return seconds from here
_not_ready_since: float | None = None
_loop: asyncio.AbstractEventLoop | None = None


async def portal_open() -> bool:
    """Show the network's sign-in page on the TV. Only valid in PORTAL."""
    global _portal_open
    if sm.cur.state != State.PORTAL:
        return False
    url = wifi.portal_url(cfg.portal_probe_url)
    if not url:
        return False
    _portal_open = True  # before navigating: the keeper must not undo it midway
    if not await pointer.cdp.navigate(url):
        _portal_open = False
        log.warning("could not open the captive portal page (%r)", url)
        return False
    return True


async def portal_close() -> bool:
    """Bring the kiosk back to the PiellyBox UI (sign-in done or abandoned)."""
    global _portal_open
    if not _portal_open:
        return True
    if not await pointer.cdp.navigate(HOME_URL):
        log.warning("could not navigate the kiosk back to %s", HOME_URL)
        return False
    _portal_open = False
    return True


def _kiosk_elsewhere(url: str | None) -> bool:
    """The kiosk tab shows a web page that is not the PiellyBox UI."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    return urllib.parse.urlsplit(url).hostname not in ("127.0.0.1", "localhost")


async def _portal_keeper_tick() -> bool:
    """One look at the portal side; True when it navigated the kiosk."""
    if _portal_open:
        # signed in, WiFi dropped, or another network picked: leave the page
        if sm.cur.state != State.PORTAL:
            await portal_close()
            return True
    elif sm.cur.state == State.PORTAL:
        # a portal session expired while Jellyfin was on screen: bring the
        # PiellyBox UI back so the TV can say what is going on
        url = await asyncio.to_thread(pointer.cdp.current_url)
        if _kiosk_elsewhere(url) and not _portal_open:
            await pointer.cdp.navigate(HOME_URL)
            return True
    return False


async def _auto_return_tick() -> bool:
    """Jellyfin on screen while the box is out of `ready` (WiFi lost,
    Tailscale down, home node gone): after kiosk.auto_return seconds of that,
    show the PiellyBox screen that says what failed. Shorter blips (a poll or
    two) leave Jellyfin alone. The menu flag stays off, so the TV page hands
    off to Jellyfin again once the box is back in `ready`. True when it
    navigated the kiosk."""
    global _not_ready_since
    state = sm.cur.state
    if state == State.READY or _portal_open:
        _not_ready_since = None
        return False
    now = time.monotonic()
    if _not_ready_since is None:
        _not_ready_since = now
    wait = cfg.kiosk_auto_return
    # the portal state has its own, immediate return (_portal_keeper_tick)
    if not wait or state == State.PORTAL or now - _not_ready_since < wait:
        return False
    url = await asyncio.to_thread(pointer.cdp.current_url)
    if not _on_jellyfin(url):
        return False
    log.info("box out of ready for %.0f s (%s) with Jellyfin on screen: "
             "showing the PiellyBox screen", now - _not_ready_since, state.value)
    return await pointer.cdp.navigate(HOME_URL)


async def _portal_keeper() -> None:
    """Keep the kiosk tab on the right page: the portal state's sign-in page,
    and the PiellyBox screen when the box is not ready (auto-return)."""
    while True:
        await asyncio.sleep(1.0)
        try:
            # one navigation per tick at most
            if not await _portal_keeper_tick():
                await _auto_return_tick()
        except Exception:  # noqa: BLE001
            log.exception("kiosk keeper failed")


def _on_jellyfin(url: str | None) -> bool:
    """The kiosk shows a foreign page that is not a sign-in page we opened:
    that is Jellyfin (the only other page the kiosk is sent to)."""
    return _kiosk_elsewhere(url) and not _portal_open


def return_action(key: str, *, portal_open: bool, url: str | None, state: State,
                  menu_open: bool, return_key: str) -> str | None:
    """What a pressed remote key does to the kiosk's page (pure).

    "close_portal" (leave a sign-in page: Home, or the return key),
    "menu" (Jellyfin -> the PiellyBox screens), "jellyfin" (the menu ->
    Jellyfin), or None: the key goes to the page as usual. `url` is the
    kiosk tab's URL (None: Chrome not answering -> let the key through).
    """
    if portal_open:
        return "close_portal" if key in ("home", return_key) else None
    if key != return_key or url is None:
        return None
    if _kiosk_elsewhere(url):
        return "menu"
    if state == State.READY:
        # on the PiellyBox page: the menu, or the hand-off about to happen
        return "jellyfin" if menu_open else "menu"
    return None   # PiellyBox is already on screen, explaining a problem


def _set_menu(on: bool) -> None:
    global _menu_open
    _menu_open = on


async def kiosk_menu() -> bool:
    """Show the PiellyBox screens (return key, phone). In `ready` they are
    kept up as the menu (the flag); out of `ready` they already explain what
    is wrong, so the flag stays off and the TV page hands off to Jellyfin by
    itself once the box is back. False when Chrome's DevTools endpoint does
    not answer: then nobody knows what the TV shows."""
    if _portal_open:
        return await portal_close()   # the portal screen is the PiellyBox one
    url = await asyncio.to_thread(pointer.cdp.current_url)
    if url is None:
        log.warning("kiosk menu: Chrome's DevTools endpoint did not answer")
        return False
    was = _menu_open
    if sm.cur.state == State.READY:
        _set_menu(True)
        sm._publish()   # an open TV page switches to the menu at once
    if _kiosk_elsewhere(url) and not await pointer.cdp.navigate(HOME_URL):
        _set_menu(was)
        sm._publish()
        log.warning("could not navigate the kiosk back to %s", HOME_URL)
        return False
    return True


async def kiosk_jellyfin() -> bool:
    """Leave the PiellyBox menu for Jellyfin. Only in `ready`: the TV page
    then hands off by itself, exactly as after boot."""
    if sm.cur.state != State.READY:
        return False
    _set_menu(False)
    sm._publish()
    return True


async def _run_return(action: str) -> bool:
    if action == "close_portal":
        return await portal_close()
    if action == "menu":
        return await kiosk_menu()
    if action == "jellyfin":
        return await kiosk_jellyfin()
    return False


async def _adopt_kiosk_page() -> None:
    """After a control-app restart: a kiosk left on a foreign page that is not
    Jellyfin can only be a sign-in page we opened — treat it as one, so the
    keeper (or the user) can bring the UI back."""
    global _portal_open
    url = await asyncio.to_thread(pointer.cdp.current_url)
    if not url:
        return
    if url.startswith("chrome-error://"):
        _portal_open = True  # a sign-in page that failed to load
        return
    if not url.startswith(("http://", "https://")):
        return
    host = urllib.parse.urlsplit(url).hostname
    ours = {"127.0.0.1", "localhost", urllib.parse.urlsplit(cfg.jellyfin_url).hostname}
    if host not in ours:
        _portal_open = True


async def _start_ap_now(ssid: str | None = None, auto: bool = False) -> bool:
    """Start the setup hotspot and put the TV on the pairing screen.

    auto: started by the hotspot keeper, not picked on the TV."""
    global _ap_auto
    if not await asyncio.to_thread(wifi.start_ap):
        return False
    _ap_auto = auto
    sm.hold_picker = False
    sm.cur = MachineState(state=State.WIFI_NEEDED, ssid=ssid, ap_on=True)
    sm._publish()             # TV flips to the QR/pairing screen now
    return True


async def _hotspot_keeper_tick() -> None:
    """Start the setup hotspot when nobody can reach the box; stop an unused one.

    - Auto start: offline, on the picker (or a WiFi error screen), and no
      TV-remote / phone input for setup_ap.auto_start seconds -> start the
      hotspot, so a phone can set the box up without the TV remote. Input
      restarts the countdown; it does not cancel it.
    - Idle stop: a hotspot with no input and no request from a phone for
      setup_ap.idle_stop seconds is stopped and the box scans again (a known
      network back in range is joined). Otherwise an automatic hotspot would
      hold the radio for ever: the watchdog leaves it alone.
    - Quick stop: an automatic hotspot on a box that has networks it can join
      by itself (e.g. the router was slower than the Pi after a power cut, or
      rebooted) stops after AUTO_AP_UNUSED_S if nobody touched it: no input,
      no request from a phone, no phone joined (DHCP lease). The box scans and
      rejoins its network; if none is back, the hotspot starts again after
      another auto_start.
    Works from the last poll's state; no shell-out unless it acts (the lease
    file is read while the hotspot is up).
    """
    global _ap_since, _auto_ap_after, _ap_auto, _ap_leases0, _ap_input0, _ap_used
    now = time.monotonic()
    cur, obs = sm.cur, sm._obs
    wait = cfg.setup_ap_auto_start
    if cur.ap_on:
        if _ap_since is None:
            _ap_since = now   # also a hotspot left running by an earlier process
            _ap_leases0, _ap_input0, _ap_used = wifi.ap_leases(), _last_input, False
        elif not _ap_used and wifi.ap_leases() - _ap_leases0:
            _ap_used = True   # a phone joined the hotspot
        if _last_input > _ap_input0:
            _ap_used = True   # TV-remote / phone input, or a phone's request
        idle = cfg.setup_ap_idle_stop
        quick = idle and _ap_auto and _ap_has_known and not _ap_used
        if quick:
            idle = min(idle, AUTO_AP_UNUSED_S)
        if idle and now - max(_ap_since, _last_input) >= idle:
            if quick:
                log.info("automatic setup hotspot not used for %d s and the box "
                         "has known networks: stopping it, looking for them again",
                         idle)
            else:
                log.info("setup hotspot unused for %d s: stopping it, looking for "
                         "networks again", idle)
            await asyncio.to_thread(wifi.stop_ap)
            _ap_since, _ap_auto = None, False
            _auto_ap_after = now + wait
            _new_attempt()
            sm.force_scan()
        return
    if _ap_since is not None:
        # it just went down (cancelled, paired, or hostapd exited): a full
        # quiet period again before an automatic start, so a hostapd that
        # keeps dying is not restarted every few seconds
        _ap_since, _ap_auto = None, False
        _auto_ap_after = now + wait
    if (not wait or obs is None or obs.wifi_connected or _connecting
            or sm.hold_picker or now < _auto_ap_after
            or cur.state not in (State.WIFI_NEEDED, State.ERROR)):
        return
    if now - _last_input < wait or time.time() - cur.updated < wait:
        return
    log.info("no input for %d s and no network: starting the setup hotspot", wait)
    await asyncio.to_thread(_note_known_networks)  # nmcli (cached)
    if not await _start_ap_now(auto=True):
        log.warning("could not start the setup hotspot automatically")
        _auto_ap_after = now + wait


def _note_known_networks() -> None:
    """Before an automatic start: can the box join a network by itself?"""
    global _ap_has_known
    try:
        _ap_has_known = bool(cfg.known_networks) or bool(wifi.saved_profiles())
    except Exception:  # noqa: BLE001 — unknown: treat as a new box (idle_stop)
        _ap_has_known = False


async def _hotspot_keeper() -> None:
    while True:
        await asyncio.sleep(1.0)
        try:
            await _hotspot_keeper_tick()
        except Exception:  # noqa: BLE001
            log.exception("hotspot keeper failed")


def _key_sink(ev: input_bridge.KeyEvent, return_key: str | None = None) -> None:
    """Remote keys (CEC / phone) on their way to the browser.

    Runs on a thread (the CEC pump, or asyncio.to_thread for the phone): it
    may ask Chrome for the tab's URL. While a sign-in page is on screen, Home
    (or the return key) leaves it and every other key goes to the page so its
    form can be used. Otherwise the return key (kiosk.return_key) switches
    between Jellyfin and the PiellyBox menu (return_action); everything else,
    Back included, goes to the page.

    return_key: overrides kiosk.return_key, which names a key the TV passes
    on; the phone's own Home button always works, so it passes "home".
    """
    _note_input()
    rk = return_key or cfg.kiosk_return_key
    if ev.key in ("home", rk):
        if not ev.pressed:
            if _portal_open:
                return
        else:
            url = None if _portal_open else pointer.cdp.current_url()
            act = return_action(ev.key, portal_open=_portal_open, url=url,
                                state=sm.cur.state, menu_open=_menu_open,
                                return_key=rk)
            if act:
                if _loop is not None:
                    asyncio.run_coroutine_threadsafe(_run_return(act), _loop)
                return
    if ev.key == "back_long":
        # a long Back that had nothing to switch: still a Back for the page
        ev = input_bridge.KeyEvent("back", ev.pressed)
    input_bridge.inject_xdotool(ev)


# input bridge: CEC on the Pi; inert in dev (no cec-client). With the return
# key "back_long", short and long presses of Back are told apart first.
bridge = input_bridge.InputBridge(
    sink=_key_sink,
    long_key="back" if cfg.kiosk_return_key == "back_long" else None)
bridge.set_backend(input_bridge.CECBackend())


def _snap(d: dict) -> dict:
    """State snapshot for clients: machine state + where the kiosk is, the
    home node's name (status screen), settings config.yaml had to ignore (TV
    notice), and whether a network change is in flight (watchdog)."""
    snap = dict(d)
    snap["portal_open"] = _portal_open
    snap["menu_open"] = _menu_open
    snap["return_key"] = cfg.kiosk_return_key
    snap["home_node"] = home_node()
    snap["config_errors"] = list(cfg.errors)
    snap["wifi_busy"] = _wifi_busy()
    # seconds without input before the setup hotspot starts itself, when it
    # would (offline, picker not held open): the TV picker says so. 0 = not.
    obs = sm._obs
    offline = not (obs is not None and obs.wifi_connected)
    snap["ap_auto_start"] = (cfg.setup_ap_auto_start
                             if offline and not sm.hold_picker else 0)
    return snap


def _lan_ip() -> str | None:
    """This box's address on the current network (for the phone-remote URL)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("192.0.2.1", 9))  # no packet is sent for UDP connect
            return sk.getsockname()[0]
    except OSError:
        return None

# broadcast channel for the remote-pointer position: TV UI wants the dot to
# follow the phone in real time, not on the 3s state-poll cadence.
rptr_subs: set[asyncio.Queue] = set()
_rptr_last = 0.0


def _publish_rptr() -> None:
    """Push the pointer position to all TV sockets (throttled to ~15Hz)."""
    global _rptr_last
    if not rptr_subs or pointer.cx is None:
        return
    now = asyncio.get_event_loop().time()
    if now - _rptr_last < 0.06:
        return
    _rptr_last = now
    for q in list(rptr_subs):
        try:
            q.put_nowait((pointer.cx, pointer.cy))
        except asyncio.QueueFull:
            pass


@asynccontextmanager
async def _lifespan(_app):
    await _start()
    try:
        yield
    finally:
        await _stop()


app = FastAPI(title="PiellyBox control", lifespan=_lifespan)


# ---------------------------------------------------------------------------
# Who is calling (epic #1)
#
# - the kiosk: the TV's own PiellyBox page. Loopback alone is not enough:
#   pages from other sites shown in the kiosk (captive-portal sign-in pages,
#   Jellyfin) also connect from loopback, and a page whose own name was
#   re-pointed at 127.0.0.1 (DNS rebinding) is "same-origin" with itself. So:
#   loopback AND the UI's own origin AND a Host header naming loopback with
#   this app's port. Requests tunnelled or proxied in (an SSH tunnel to
#   another port, `tailscale serve`) carry another Host and are not the kiosk.
# - a paired device: presents a device token (cookie set by /api/auth/pair,
#   or `Authorization: Bearer`).
# - anybody else: only the pages, /health and the pairing endpoints.
# Requests from another site (Origin / Sec-Fetch-Site) are refused on every
# API route and WebSocket, also when require_pairing is off. A page that
# re-points its own name at the box (DNS rebinding) is same-origin with
# itself, so on the pairing routes (it must not get a token or spend codes
# from a phone's address), and with pairing off on every route, the Host
# must also name the box (_box_host).
# ---------------------------------------------------------------------------
auth_store = auth.TokenStore(lambda: _config.CONFIG_DIR / auth.TOKENS_FILE)


def _pair_changed(why: str) -> None:
    """The code on the TV was used, replaced or locked: redraw it."""
    _publish_pair({"changed": why})
    if _pair_overlay_on and why in ("used", "locked", "expired"):
        try:
            task = asyncio.get_running_loop().create_task(_tv_overlay(None))
        except RuntimeError:
            return    # not on the event loop: the overlay times out by itself
        _bg_tasks.add(task)
        task.add_done_callback(_bg_tasks.discard)


pairing = auth.Pairing(on_change=_pair_changed)
# TV sockets (kiosk only) that get {"pair": …} messages
pair_subs: set[asyncio.Queue] = set()
# sockets let in by a device token: closed when the tokens are revoked
_token_sockets: dict[WebSocket, str] = {}
# the pairing code is drawn over a Jellyfin page (see _show_code_on_tv)
_pair_overlay_on = False
# last time a phone asked for the code on the TV (rate limit)
_show_code_at = 0.0
SHOW_CODE_EVERY = 10.0     # seconds between two "show the code" requests
SHOW_CODE_FOR = 120        # seconds the code stays up when a phone asked


def _publish_pair(msg: dict) -> None:
    for q in list(pair_subs):
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            pass


def _loopback(host: str | None) -> bool:
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return host == "localhost"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


_LOCAL_NAMES = ("127.0.0.1", "localhost", "[::1]")


def _own_origins() -> set[str]:
    return {f"http://{h}:{PORT}" for h in _LOCAL_NAMES}


def _local_host_header(conn: HTTPConnection) -> bool:
    """Host names loopback with this app's port (the DNS-rebinding guard)."""
    return conn.headers.get("host", "").lower() in {f"{h}:{PORT}" for h in _LOCAL_NAMES}


def _peer_loopback(conn: HTTPConnection) -> bool:
    return _loopback(conn.client.host if conn.client else None)


def _from_kiosk(conn: HTTPConnection) -> bool:
    """The request comes from the TV's own PiellyBox page (epic #1's rule).

    Loopback peer, a Host header naming loopback with our port, and the UI's
    own origin: `Origin` when the browser sends one (every POST/PUT and
    WebSocket), else `Sec-Fetch-Site: same-origin` (Chromium sends no Origin
    on a same-origin GET). A request with neither is a local program, not
    the kiosk page.
    """
    if not (_peer_loopback(conn) and _local_host_header(conn)):
        return False
    origin = conn.headers.get("origin")
    if origin is not None:
        return origin in _own_origins()
    return conn.headers.get("sec-fetch-site") == "same-origin"


def _local_program(conn: HTTPConnection) -> bool:
    """A program on the box itself (watchdog, kiosk start script: curl), not a
    web page: loopback, local Host, and none of the headers browsers add."""
    if not (_peer_loopback(conn) and _local_host_header(conn)):
        return False
    return not any(h in conn.headers for h in
                   ("origin", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest"))


def _same_origin(conn: HTTPConnection) -> bool:
    """Not sent by a page from another site.

    A browser sends `Origin` on every POST/PUT and WebSocket: it must be the
    address the request was sent to (its Host). Without Origin, a browser's
    `Sec-Fetch-Site` must not say another site. Programs (curl) send neither.
    """
    origin = conn.headers.get("origin")
    if origin is not None:
        try:
            o = urllib.parse.urlsplit(origin)
        except ValueError:
            return False
        return (o.scheme in ("http", "https") and bool(o.netloc)
                and o.netloc.lower() == conn.headers.get("host", "").lower())
    return conn.headers.get("sec-fetch-site") in (None, "same-origin", "none")


# what may follow one of the box's own names (`piellybox.local`): mDNS and
# home-router names. None of these can be registered in public DNS, so a
# rebinding page cannot have such a name. Not ts.net: <node>.<tailnet>.ts.net
# is public DNS for whoever owns that tailnet, so only the box's own full
# MagicDNS name is accepted (_ts_dns_name).
_LOCAL_SUFFIXES = {"local", "lan", "home.arpa", "internal"}


def _host_name(conn: HTTPConnection) -> str:
    """The name in the Host header, without the port, lower case."""
    h = conn.headers.get("host", "").strip().lower()
    if h.startswith("["):                       # [v6]:port
        return h[1:h.find("]")] if "]" in h else ""
    return h.rsplit(":", 1)[0].rstrip(".") if h.count(":") <= 1 else h


# the box's own MagicDNS name ("piellybox-1.tailnet-name.ts.net"), from
# `tailscale status` (kept by the poller in observe()). Its first label differs
# from tailscale.hostname when Tailscale de-duplicated the name or it was
# renamed in the admin console.
_ts_dns_name = ""


def _box_names() -> set[str]:
    names = {"localhost", socket.gethostname().split(".")[0], cfg.device_name,
             cfg.ts_hostname, _ts_dns_name.split(".", 1)[0]}
    return {n.strip().lower() for n in names if n and n.strip()}


def _box_host(conn: HTTPConnection) -> bool:
    """Does the Host header name this box? (The DNS-rebinding guard: on the
    pairing routes always, on every API route when pairing is off.)

    Yes for any IP address (a rebinding page has a name, not an address: its
    origin would be the address itself, i.e. the box), the box's whole
    MagicDNS name as `tailscale status` reports it
    (`piellybox.tail1234.ts.net`), and `localhost`, the system host name,
    `device_name`, `tailscale.hostname` and the first label of the MagicDNS
    name, each alone or followed by exactly one of _LOCAL_SUFFIXES
    (`piellybox.local`, not `piellybox.evil.local`). No for any other name,
    and for no Host."""
    name = _host_name(conn)
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    if _ts_dns_name and name == _ts_dns_name:
        return True
    names = _box_names()
    if name in names:
        return True
    first, _, rest = name.partition(".")
    return first in names and rest in _LOCAL_SUFFIXES


def _token(conn: HTTPConnection) -> str | None:
    h = conn.headers.get("authorization", "")
    if h[:7].lower() == "bearer ":
        return h[7:].strip() or None
    return conn.cookies.get(auth.COOKIE) or None


def _authorized(conn: HTTPConnection) -> bool:
    """May use the API: pairing off, the kiosk, or a valid device token."""
    return (not cfg.require_pairing) or _from_kiosk(conn) or auth_store.valid(_token(conn))


# paths anyone may load: the pages themselves hold no secrets, /health is for
# monitoring, /dev/* only exists in the dev app (simulated captive portal)
_OPEN_PATHS = {"/", "/pair", "/remote", "/health", "/favicon.ico"}
# API routes for phones that are not paired yet (still same-origin only)
_PAIRING_API = {"/api/auth/status", "/api/auth/pair", "/api/auth/show-code"}
# API routes only the TV's own page may use (they show the code, clear a
# pairing lockout, or hold the hotspot passphrase). /api/auth/forget is not
# here: a paired phone may forget every paired phone too (itself included),
# so a lost phone can be revoked while the TV shows Jellyfin.
_KIOSK_API = {"/api/auth/code", "/api/qr/pair", "/api/qr/hotspot"}


def _deny(conn: HTTPConnection) -> Response | None:
    """The access rule for an HTTP request; None = let it through."""
    path = conn.url.path
    if path in _OPEN_PATHS or path.startswith("/dev/"):
        return None
    if not _same_origin(conn):
        return JSONResponse({"ok": False, "error": "request from another site refused"},
                            status_code=403)
    # pairing off: every API route; pairing on: the routes that hand out a
    # token (a rebinding page must not spend codes or get a cookie)
    if (not cfg.require_pairing or path in _PAIRING_API) and not _box_host(conn):
        return JSONResponse({"ok": False, "error": "unknown host name; use the box's "
                             "address or name"}, status_code=403)
    if path in _PAIRING_API:
        return None
    if path in _KIOSK_API:
        if _from_kiosk(conn):
            return None
        return JSONResponse({"ok": False, "error": "only the TV's own page"},
                            status_code=403)
    if path == "/api/state" and _local_program(conn):
        return None   # the watchdog reads wifi_busy (the kiosk script uses /health)
    if _authorized(conn):
        return None
    return JSONResponse({"ok": False, "error": "not paired", "pair": True},
                        status_code=401)


@app.middleware("http")
async def _guard(request: Request, call_next):
    denied = _deny(request)
    if denied is not None:
        return denied
    return await call_next(request)


@app.middleware("http")
async def _count_remote_requests(request: Request, call_next):
    # a phone on the pairing page (or the LAN) counts as someone using the
    # box: keeps an unused setup hotspot from being stopped under it
    if not _loopback(request.client.host if request.client else None):
        _note_input()
    return await call_next(request)


# Clickjacking: no other site may show these pages in a frame (and trick a
# paired phone into pressing buttons). Registered last, so it is the outermost
# middleware and also marks pages the guard answers itself.
_NO_FRAMING = {"X-Frame-Options": "DENY",
               "Content-Security-Policy": "frame-ancestors 'none'"}


@app.middleware("http")
async def _no_framing(request: Request, call_next):
    response = await call_next(request)
    if response.headers.get("content-type", "").startswith("text/html"):
        for k, v in _NO_FRAMING.items():
            response.headers.setdefault(k, v)
    return response


async def _ws_admit(socket: WebSocket) -> tuple[bool, bool, str | None]:
    """Let a WebSocket in, or refuse it: (admitted, from the kiosk, token).

    From another site: refused before the upgrade (HTTP 403). Not paired:
    accepted and closed at once with code 4401, so the page can tell "pair
    again" apart from a dropped connection.
    """
    if not _same_origin(socket) or not (cfg.require_pairing or _box_host(socket)):
        await socket.close(code=4403)
        return False, False, None
    kiosk = _from_kiosk(socket)
    tok = _token(socket)
    await socket.accept()
    if kiosk or not cfg.require_pairing:
        return True, kiosk, None
    if not auth_store.valid(tok):
        await socket.close(code=4401)
        return False, False, None
    _token_sockets[socket] = tok
    return True, False, tok


def _still_paired(tok: str | None) -> bool:
    """A socket let in by a token: is that token still valid (not revoked)?"""
    return tok is None or not cfg.require_pairing or auth_store.valid(tok)


async def _close_token_sockets(dev_id: str | None = None) -> None:
    """Close the sockets device tokens opened: every one, or one device's."""
    for s, tok in list(_token_sockets.items()):
        if dev_id is not None and auth.device_id(auth.hash_token(tok)) != dev_id:
            continue
        _token_sockets.pop(s, None)
        try:
            await s.close(code=4401)
        except Exception:  # noqa: BLE001 — already gone
            pass


async def _forget_phones() -> int:
    """Revoke every device token and close the sockets they opened."""
    n = await asyncio.to_thread(auth_store.revoke_all)
    await _close_token_sockets()
    log.info("forgot %d paired phone(s)", n)
    return n


async def _forget_phone(dev_id: str) -> bool:
    """Revoke one device's token and close the sockets it opened."""
    if not await asyncio.to_thread(auth_store.revoke, dev_id):
        return False
    await _close_token_sockets(dev_id)
    log.info("forgot paired phone %s", dev_id)
    return True


def _set_token_cookie(resp: Response, token: str) -> None:
    # HttpOnly: page scripts never see it; SameSite=Strict: other sites'
    # pages cannot make the phone's browser send it. Kept per address (the
    # hotspot's 192.168.4.1 and the LAN address are two cookies). No Secure
    # flag: there is no TLS (a known limit).
    resp.set_cookie(auth.COOKIE, token, max_age=400 * 86400, httponly=True,
                    samesite="strict", path="/")


async def _start() -> None:
    global _loop
    _loop = asyncio.get_running_loop()
    pointer.bind_loop(_loop)
    await sm.start()
    asyncio.create_task(_cdp_watcher())
    asyncio.create_task(_portal_keeper())
    asyncio.create_task(_hotspot_keeper())


async def _cdp_watcher() -> None:
    """Connect the CDP sink as soon as the kiosk Chrome exposes its debug port.

    Chrome starts after the app, so keep retrying until it answers — this
    learns the true window bounds before the first phone move arrives (the
    cursor must start from the real screen center, not the 1280x720 default).
    """
    for _ in range(120):  # up to ~60s of retries
        if await pointer.cdp.connect():
            # keep a visible dot even after the kiosk leaves our SPA (Jellyfin).
            await pointer.cdp.install_overlay()
            await _adopt_kiosk_page()
            break
        await asyncio.sleep(0.5)
    # start the keeper even if Chrome wasn't up in time: it reconnects itself
    asyncio.create_task(_overlay_keeper())


async def _overlay_keeper() -> None:
    """Move the injected on-page dot to follow the phone cursor (~15Hz).

    Runs for the app's lifetime; re-installs the overlay whenever the CDP
    connection drops (Chrome restart, target swap).
    """
    last = (-1.0, -1.0)
    while True:
        await asyncio.sleep(0.06)
        if pointer.cx is None or pointer.cy is None:
            continue
        x, y = int(pointer.cx), int(pointer.cy)
        if (x, y) == last:
            continue
        last = (x, y)
        if pointer.cdp._ws is None:  # noqa: SLF001 — reconnected below
            if not await pointer.cdp.connect():
                continue
            await pointer.cdp.install_overlay()
        await pointer.cdp.move_overlay(float(x), float(y))


async def _stop() -> None:
    await sm.stop()


@app.get("/health")
async def health() -> dict:
    """Liveness for monitoring: open to everyone, says nothing else."""
    return {"ok": True}


# ---------------------------------------------------------------------------
# Kiosk SPA + live state
# ---------------------------------------------------------------------------
@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.websocket("/ws")
async def ws_state(socket: WebSocket) -> None:
    admitted, kiosk, tok = await _ws_admit(socket)
    if not admitted:
        return
    q = sm.subscribe()
    actions: asyncio.Queue = asyncio.Queue()

    async def recv_loop():
        # forward incoming action messages onto a queue
        try:
            while True:
                raw = await socket.receive_text()
                actions.put_nowait(raw)
        except Exception:
            pass

    rt = asyncio.create_task(recv_loop())
    rptr_q = asyncio.Queue(maxsize=1)
    rptr_subs.add(rptr_q)
    # pairing-code news ({"pair": …}) only for the TV's own page
    pair_q: asyncio.Queue = asyncio.Queue(maxsize=8)
    if kiosk:
        pair_subs.add(pair_q)
    t_state = t_action = t_rptr = t_pair = None
    try:
        # initial snapshot
        snap = _snap(sm.cur.__dict__)
        if pointer.cx is not None:
            snap["px"], snap["py"] = pointer.cx, pointer.cy
        await socket.send_json({"state": snap})
        t_state = asyncio.create_task(q.get())
        t_action = asyncio.create_task(actions.get())
        t_rptr = asyncio.create_task(rptr_q.get())
        t_pair = asyncio.create_task(pair_q.get())
        while True:
            # multiplex: push on state change, rptr move, OR handle an SPA action.
            # Each channel always holds exactly ONE live pending get() task; when
            # one completes we simply replace it with a fresh one. Losers are NOT
            # cancelled — they keep waiting on their queues (correct), so there is
            # no leak and no stale "done" cancelled task left in the wait set.
            done, _ = await asyncio.wait({t_state, t_action, t_rptr, t_pair, rt},
                                         return_when=asyncio.FIRST_COMPLETED)
            if rt in done:
                break     # the page went away (or the socket was closed)
            if not _still_paired(tok):
                await socket.close(code=4401)   # forgotten (piellybox-config)
                break
            if t_pair in done:
                await socket.send_json({"pair": t_pair.result()})
                t_pair = asyncio.create_task(pair_q.get())
            if t_rptr in done:
                # own message type: a pointer move is not a state change, and
                # the SPA re-scans / re-renders on every state message
                px, py = t_rptr.result()
                await socket.send_json({"rptr": [px, py]})
                t_rptr = asyncio.create_task(rptr_q.get())
            if t_state in done:
                snap = _snap(t_state.result())
                # carry the remote-pointer position so the TV can draw a dot
                if pointer.cx is not None:
                    snap["px"], snap["py"] = pointer.cx, pointer.cy
                await socket.send_json({"state": snap})
                t_state = asyncio.create_task(q.get())
            if t_action in done:
                try:
                    reply = await handle_action(t_action.result())
                except Exception:  # a bad message must not drop the TV socket
                    log.exception("SPA action failed")
                    reply = None
                if reply:
                    await socket.send_json(reply)
                t_action = asyncio.create_task(actions.get())
    except (WebSocketDisconnect, RuntimeError):
        pass   # RuntimeError: sending on a socket closed by _forget_phones
    finally:
        for t in (t_state, t_action, t_rptr, t_pair, rt):
            if t is not None:
                t.cancel()
        sm.unsubscribe(q)
        rptr_subs.discard(rptr_q)
        pair_subs.discard(pair_q)
        _token_sockets.pop(socket, None)


def _known(ssid: str, profiles: dict | None = None) -> bool:
    """PiellyBox can join this network without asking for a password."""
    if ssid in _bad_password:
        return False  # its stored password was just turned down: ask the phone
    if ssid in cfg.known_networks:
        return True
    if profiles is None:
        profiles = wifi.saved_profiles()
    return ssid in profiles and ssid not in _profile_failed


async def handle_action(raw: str) -> dict | None:
    """SPA -> control-app actions (TV remote / on-screen).

    May return a message for the socket that sent the action (e.g. a notice).

    nmcli/systemctl calls take seconds: they run in a thread so the event loop
    (all WebSockets) keeps breathing.
    """
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(msg, dict):
        return None
    _note_input()  # any action from the TV page (key, click) is someone there
    t = msg.get("type")
    if t == "activity":
        # a key press on the TV page that is no action of its own (arrows in
        # the picker): only restarts the hotspot countdown
        return None
    if t == "portal_open":
        # the page unloads when this works, so only failure needs a reply
        if not await portal_open():
            return {"notice": "Could not open the sign-in page on this screen."}
        return None
    if t == "jellyfin":
        # "Back to Jellyfin" on the menu: this page hands off on the next state
        if not await kiosk_jellyfin():
            return {"notice": "Jellyfin can't be reached right now."}
        return None
    if t == "menu":
        await kiosk_menu()
        return None
    if t in ("connect", "rescan"):
        # a network change: once the box is ready again, go on to Jellyfin
        _set_menu(False)
    if t == "connect" and msg.get("ssid"):
        ssid = str(msg["ssid"])
        seen = next((a for a in wifi.last_scan if a.ssid == ssid), None)
        _new_attempt()
        # known network: stored password, or a saved NetworkManager profile
        # (e.g. from Raspberry Pi Imager) that has not failed. Open network:
        # nothing to type. Anything else needs the phone to enter the
        # password -> pairing AP.
        known = await asyncio.to_thread(_known, ssid)
        if known or (seen is not None and not seen.secured):
            sm.request_connect(ssid)  # poller performs the actual connect
        elif await _start_ap_now(ssid):
            pass
        else:
            sm.cur = MachineState(state=State.ERROR, ssid=ssid,
                                  error_step="could not start the setup hotspot")
            sm._publish()
    elif t == "rescan":
        # "Re-pick network" (status screen) / cancel pairing (QR screen)
        _new_attempt()
        if wifi.is_ap_on():
            await asyncio.to_thread(wifi.stop_ap)
        if sm.cur.state in (State.WIFI_NEEDED, State.ERROR):
            sm.force_scan()
        else:
            sm.repick()
    elif t == "home":
        # Back: leave a held picker; the next poll resumes the normal flow
        sm.release_picker()
    elif t == "retry":
        _new_attempt()
        if sm.cur.state == State.PORTAL:
            # "Check again": probe now and stay on the screen (a rescan would
            # flash the splash); when it has cleared the next poll moves on
            res = await asyncio.to_thread(wifi.connectivity, cfg.portal_probe_url)
            if res == "portal":
                return {"notice": "This network still needs sign-in."}
            return None
        sm.force_scan()
    return None


# ---------------------------------------------------------------------------
# Phone pairing (served from the setup AP)
# ---------------------------------------------------------------------------
class PairPayload(BaseModel):
    ssid: str
    password: str = ""
    remember: bool = True


@app.get("/pair")
async def pair_page() -> FileResponse:
    return FileResponse(STATIC / "pair.html")


@app.get("/api/state")
async def api_state() -> dict:
    """Current machine state (polling-friendly mirror of the WebSocket feed)."""
    return _snap(sm.cur.__dict__)


# ---------------------------------------------------------------------------
# Captive portal: show / leave the network's sign-in page on the TV
# ---------------------------------------------------------------------------
@app.post("/api/portal/open")
async def api_portal_open() -> JSONResponse:
    if sm.cur.state != State.PORTAL:
        return JSONResponse({"ok": False, "portal_open": _portal_open,
                             "error": "no captive portal pending"}, status_code=409)
    ok = await portal_open()
    return JSONResponse({"ok": ok, "portal_open": _portal_open},
                        status_code=200 if ok else 502)


@app.post("/api/portal/close")
async def api_portal_close() -> JSONResponse:
    ok = await portal_close()
    return JSONResponse({"ok": ok, "portal_open": _portal_open},
                        status_code=200 if ok else 502)


# ---------------------------------------------------------------------------
# Return from Jellyfin (epic #2): the PiellyBox menu on the TV, and back.
# Same access rule as every other API route (_deny: kiosk or paired phone);
# they navigate the kiosk no further than /api/portal/* already does.
# ---------------------------------------------------------------------------
@app.post("/api/kiosk/menu")
async def api_kiosk_menu() -> JSONResponse:
    ok = await kiosk_menu()
    return JSONResponse({"ok": ok, "menu_open": _menu_open},
                        status_code=200 if ok else 502)


@app.post("/api/kiosk/jellyfin")
async def api_kiosk_jellyfin() -> JSONResponse:
    ok = await kiosk_jellyfin()
    body = {"ok": ok, "menu_open": _menu_open}
    if not ok:
        body["error"] = "the box is not ready (Jellyfin not reachable)"
    return JSONResponse(body, status_code=200 if ok else 409)


@app.get("/api/qr")
async def api_qr(text: str = "") -> Response:
    """Render a QR code PNG for the TV pairing screen (scan with phone)."""
    import io

    buf = io.BytesIO()
    qrcode.make(text or wifi.qr_payload()).save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png")


@app.get("/api/qr/hotspot")
async def api_qr_hotspot(request: Request) -> Response:
    """QR a phone camera scans to join the setup hotspot (WIFI:… payload).

    It holds the passphrase, so only the TV's own page gets it; rendered here
    rather than passed in /api/qr?text=, which would put the passphrase in the
    access log.
    """
    import io

    if not _from_kiosk(request):
        return Response(status_code=403)
    buf = io.BytesIO()
    qrcode.make(wifi_join_payload(cfg.setup_ap_ssid, cfg.setup_ap_passphrase)).save(
        buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Phone pairing (epic #1): the code on the TV -> a device token
#   GET  /api/auth/status     anyone: is pairing needed, is this device paired
#   POST /api/auth/pair       anyone: {code} -> token cookie (rate limited)
#   POST /api/auth/show-code  anyone: put the code on the TV (rate limited)
#   GET  /api/auth/code       TV only: the code, how long it lives
#   POST /api/auth/code       TV only: someone at the TV pressed *Pair a phone*
#                             (or the hotspot / sign-in screen came up): end
#                             any lockout, new code
#   GET  /api/qr/pair         TV only: QR of the setup page / remote + code
#   POST /api/auth/forget     TV or a paired phone: forget every paired phone
#   GET  /api/auth/devices    TV or a paired phone: the paired phones
#   POST /api/auth/devices/forget  TV or a paired phone: forget one phone {id}
# The code travels in the QR's #fragment, which browsers never send to the
# server: it does not end up in any access log.
# ---------------------------------------------------------------------------
class CodePayload(BaseModel):
    code: str = ""
    name: str = ""       # what the person calls this phone (optional)


def _client(conn: HTTPConnection) -> str | None:
    return conn.client.host if conn.client else None


@app.get("/api/auth/status")
async def api_auth_status(request: Request) -> JSONResponse:
    tok = _token(request)
    valid = auth_store.valid(tok)
    resp = JSONResponse({
        "required": cfg.require_pairing,
        "paired": (not cfg.require_pairing) or _from_kiosk(request) or valid,
        "retry_after": pairing.retry_after(_client(request)),
    })
    if valid and tok and request.cookies.get(auth.COOKIE) == tok:
        _set_token_cookie(resp, tok)   # in use: keep it from running out
    return resp


@app.post("/api/auth/pair")
async def api_auth_pair(p: CodePayload, request: Request) -> JSONResponse:
    addr = _client(request)
    res = pairing.attempt(p.code, addr)
    if res == "locked":
        wait = pairing.retry_after(addr)
        return JSONResponse({"ok": False, "error": "too many wrong codes",
                             "retry_after": wait},
                            status_code=429, headers={"Retry-After": str(wait)})
    if res != "ok":
        return JSONResponse({"ok": False, "error": "wrong or expired code",
                             "retry_after": pairing.retry_after(addr)}, status_code=401)
    token = await asyncio.to_thread(
        auth_store.issue, request.headers.get("user-agent", ""), p.name)
    log.info("a phone was paired (%d paired now)", auth_store.count())
    resp = JSONResponse({"ok": True})
    _set_token_cookie(resp, token)
    return resp


@app.get("/api/auth/code")
async def api_auth_code() -> dict:
    return _code_info(*pairing.current())


@app.post("/api/auth/code")
async def api_auth_code_fresh() -> dict:
    """The TV asks for a fresh code because someone there wants to pair.

    Clears a lockout too: wrong codes from the LAN (another guest, a page
    using DNS rebinding) could otherwise keep pairing refused, and at a new
    network the phone must pair again before it can sign in to a captive
    portal. Kiosk only (_KIOSK_API): a phone's show-code request never gets
    here, so the limiter still holds whoever is guessing."""
    return _code_info(*pairing.reset())


def _code_info(code: str, left: float) -> dict:
    return {"code": code, "expires_in": int(left), "retry_after": pairing.retry_after(),
            "required": cfg.require_pairing, "paired": auth_store.count(),
            "remote_url": _remote_url(), "pair_url": wifi.qr_payload()}


@app.get("/api/qr/pair")
async def api_qr_pair(target: str = Query("remote", alias="for")) -> Response:
    """QR of the setup page (`for=setup`) or the phone remote, with the code."""
    import io

    base = wifi.qr_payload() if target == "setup" else _remote_url()
    if not base:
        return Response(status_code=404)
    code, _ = pairing.current()
    buf = io.BytesIO()
    qrcode.make(f"{base}#code={code}").save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/auth/forget")
async def api_auth_forget() -> dict:
    return {"ok": True, "forgotten": await _forget_phones()}


class DevicePayload(BaseModel):
    id: str = ""


@app.get("/api/auth/devices")
async def api_auth_devices(request: Request) -> dict:
    """The paired phones (id, name, paired, last_seen) and which one is the
    caller ("this", null for the TV). Never a token or a whole hash."""
    tok = _token(request)
    mine = auth.device_id(auth.hash_token(tok)) if tok and auth_store.valid(tok) else None
    return {"devices": auth_store.devices(), "this": mine}


@app.post("/api/auth/devices/forget")
async def api_auth_device_forget(p: DevicePayload) -> JSONResponse:
    if not await _forget_phone(p.id):
        return JSONResponse({"ok": False, "error": "no such paired phone"}, status_code=404)
    return JSONResponse({"ok": True})


@app.post("/api/auth/show-code")
async def api_auth_show_code() -> JSONResponse:
    """A phone that is not paired asks to see the code on the TV."""
    global _show_code_at
    now = time.monotonic()
    if now - _show_code_at < SHOW_CODE_EVERY:
        return JSONResponse({"ok": False, "error": "asked a moment ago: look at the TV"},
                            status_code=429)
    _show_code_at = now
    err = await _show_code_on_tv()
    return JSONResponse({"ok": not err, "error": err}, status_code=200 if not err else 409)


async def _show_code_on_tv() -> str:
    """Show the code on whatever the TV shows now; "" or why it could not.

    The PiellyBox UI draws it itself. Over Jellyfin (the configured server,
    trusted) it is drawn with CDP. Never over another site's page (a
    captive-portal sign-in page): that page could read it.
    """
    url =await asyncio.to_thread(pointer.cdp.current_url)
    if _kiosk_elsewhere(url):
        if (urllib.parse.urlsplit(url).hostname
                != urllib.parse.urlsplit(cfg.jellyfin_url).hostname):
            return ("The TV is showing another web page. Press Home on the TV "
                    "remote, then try again.")
        code, left = pairing.current()
        if not await _tv_overlay(code, min(int(left), SHOW_CODE_FOR)):
            return "Could not show the code on the TV."
        return ""
    if not pair_subs:
        return "The TV screen is not connected to PiellyBox right now."
    _publish_pair({"show": SHOW_CODE_FOR})
    return ""


def _overlay_js(code: str | None, secs: int = 0) -> str:
    """Page script drawing (or, with no code, removing) the code box."""
    return (
        "(function(c,s){var id='__pbpair',d=document.getElementById(id);"
        "if(d)d.remove();if(!c)return true;"
        "d=document.createElement('div');d.id=id;"
        "d.style.cssText='position:fixed;right:3vw;top:3vh;z-index:2147483647;"
        "background:#121922;color:#e8eef5;border:2px solid #ffb020;border-radius:12px;"
        "padding:2vh 2.4vw;font:600 2.4vh system-ui,sans-serif;text-align:center;"
        "pointer-events:none';"
        "var t=document.createElement('div');t.textContent='PiellyBox: code to pair a phone';"
        "var b=document.createElement('div');b.textContent=c.slice(0,3)+' '+c.slice(3);"
        "b.style.cssText='font:700 7vh monospace;letter-spacing:.12em;margin-top:1vh;"
        "color:#ffb020';"
        "d.appendChild(t);d.appendChild(b);"
        "(document.body||document.documentElement).appendChild(d);"
        "setTimeout(function(){d.remove()},s*1000);return true})"
        f"({json.dumps(code)},{int(secs)})"
    )


async def _tv_overlay(code: str | None, secs: int = 0) -> bool:
    """Draw / remove the pairing code over the page in the kiosk tab (CDP)."""
    global _pair_overlay_on
    cdp = pointer.cdp
    try:
        if getattr(cdp, "_ws", None) is None and not await cdp.connect():
            return False
        await cdp._rpc("Runtime.evaluate", {"expression": _overlay_js(code, secs)})  # noqa: SLF001
    except Exception as e:  # noqa: BLE001
        log.warning("could not draw the pairing code on the TV: %s", e)
        return False
    _pair_overlay_on = code is not None
    return True


async def _finish_pairing(ssid: str) -> None:
    # let the HTTP response reach the phone before its hotspot disappears
    await asyncio.sleep(1.0)
    # wlan0 can't join a network while it is the AP: tear the AP down first
    await asyncio.to_thread(wifi.stop_ap)
    # NetworkManager has the radio back: let it scan before the first try
    # (the poller retries a "not found" within the attempt window anyway)
    await asyncio.to_thread(wifi.scan)
    # route the connect through the state machine: the poller fires it and the
    # TV shows the "Connecting to <ssid>" overlay instead of the QR screen.
    _new_attempt()
    sm.request_connect(ssid)


_bg_tasks: set[asyncio.Task] = set()


@app.post("/api/pair")
async def api_pair(p: PairPayload) -> JSONResponse:
    """Accept credentials from the phone. The connect itself happens after the
    hotspot is down, so the result is reported on the TV, not to the phone."""
    global _paired_ssid
    if not p.ssid:
        return JSONResponse({"ok": False, "error": "ssid required"}, status_code=400)
    _profile_failed.discard(p.ssid)  # new credentials: try them
    _bad_password.discard(p.ssid)
    _paired_ssid = p.ssid if p.remember else None
    if p.remember:
        _unsaved.discard(p.ssid)
        await asyncio.to_thread(cfg.add_network, p.ssid, p.password)
    else:
        # used for this one connect: not in config.yaml, and no NetworkManager
        # profile on disk (see WifiManager.connect(save=False))
        _unsaved.add(p.ssid)
        _pending_pw[p.ssid] = p.password
    task = asyncio.create_task(_finish_pairing(p.ssid))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return JSONResponse({"ok": True, "ssid": p.ssid})


@app.post("/api/ap")
def api_toggle_ap(on: bool = True) -> JSONResponse:
    if on:
        ok = wifi.start_ap()
    else:
        ok = wifi.stop_ap()
    return JSONResponse({"ok": ok, "ap_on": wifi.is_ap_on()})


# ---------------------------------------------------------------------------
# Config (jellyfin url, device name, tailscale key)
# ---------------------------------------------------------------------------
class ConfigPayload(BaseModel):
    jellyfin_url: str | None = None
    device_name: str | None = None
    home_node: str | None = None
    ts_auth_key: str | None = None


@app.get("/api/config")
async def api_get_config(request: Request) -> dict:
    out = {
        "jellyfin_url": cfg.jellyfin_url,
        "jellyfin_address": cfg.jellyfin_address,
        "device_name": cfg.device_name,
        "home_node": cfg.home_node,
        "ts_hostname": cfg.ts_hostname,
        "known_networks": list(cfg.known_networks.keys()),
        "ap_ssid": cfg.setup_ap_ssid,
        "ap_ip": cfg.setup_ap_ip,
        "ap_open": not cfg.setup_ap_passphrase,  # visible to anyone in range anyway
        "pair_url": wifi.qr_payload(),
        "remote_url": _remote_url(),
        "config_errors": list(cfg.errors),
    }
    # the hotspot passphrase is the only thing between a stranger nearby and
    # the pairing page: only the TV's own page gets it (#4, until #1)
    if _from_kiosk(request):
        out["ap_passphrase"] = cfg.setup_ap_passphrase
    return out


def _remote_url() -> str | None:
    """Phone-remote address on the network the box is on now."""
    ip = _lan_ip()
    return f"http://{ip}:{PORT}/remote" if ip else None


@app.put("/api/config")
async def api_put_config(p: ConfigPayload) -> dict:
    if p.jellyfin_url is not None:
        new = p.jellyfin_url.rstrip("/")
        if urllib.parse.urlsplit(new).hostname != urllib.parse.urlsplit(cfg.jellyfin_url).hostname:
            # the pinned address belonged to the old host: don't send the new
            # one there (the kiosk's Chromium keeps the old, now unused, rule
            # until it restarts — harmless)
            cfg.jellyfin_address = ""
        cfg.jellyfin_url = new
    if p.device_name is not None:
        cfg.device_name = p.device_name
    if p.home_node is not None and p.home_node.strip():
        cfg.home_node = p.home_node.strip()
    if p.ts_auth_key is not None and p.ts_auth_key:
        # first-run bring-up; clear the key after success (single-use)
        ok = await asyncio.to_thread(ts.up, p.ts_auth_key)
        if ok:
            cfg.ts_auth_key = ""
        cfg.save()
        return {"ok": ok, "jellyfin_url": cfg.jellyfin_url}
    cfg.save()
    return {"ok": True, "jellyfin_url": cfg.jellyfin_url}


@app.get("/api/scan")
def api_scan() -> list[dict]:
    aps = wifi.scan()
    profiles = wifi.saved_profiles()
    return [
        {
            "ssid": a.ssid,
            "signal": a.signal,
            "bars": a.bars,
            "secured": a.secured,
            # paired, or NetworkManager has a profile for it: joins directly
            "known": _known(a.ssid, profiles),
        }
        for a in aps
    ]


# ---------------------------------------------------------------------------
# Web remote — phone as mouse/keyboard (the "second project").
#   /remote   touchpad page (phone)
#   /ws-remote WS: {type:"move",dx,dy} | {type:"click",button} | {type:"wheel",dy}
#             | {type:"key",key}  -> pointer router (CDP / xdotool)
# ---------------------------------------------------------------------------
@app.get("/remote")
async def remote_page() -> FileResponse:
    return FileResponse(STATIC / "remote.html")


@app.websocket("/ws-remote")
async def ws_remote(socket: WebSocket) -> None:
    admitted, _, tok = await _ws_admit(socket)
    if not admitted:
        return
    try:
        while True:
            raw = await socket.receive_text()
            if not _still_paired(tok):
                # tokens revoked (TV or piellybox-config) while connected
                await socket.close(code=4401)
                return
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("type") == "ping":
                await socket.send_text(json.dumps({"type": "pong"}))
                continue
            try:
                ok = await _remote_event(msg, raw)
            except (TypeError, ValueError):
                ok = False  # malformed numbers etc.: ignore, keep the socket
            _publish_rptr()  # TV dot follows the phone in real time
            await socket.send_json({"ok": ok, "via": pointer.active})
    except (WebSocketDisconnect, RuntimeError):
        pass   # RuntimeError: closed by _forget_phones meanwhile
    finally:
        _token_sockets.pop(socket, None)


async def _remote_event(msg: dict, raw: str) -> bool:
    _note_input()
    t = msg.get("type")
    if t == "move":
        return await pointer.adispatch(
            "move", float(msg.get("x", 0)), float(msg.get("y", 0)))
    if t == "click":
        x, y = msg.get("x"), msg.get("y")
        return await pointer.adispatch(
            "click",
            None if x is None else float(x),
            None if y is None else float(y),
            str(msg.get("button", "left")))
    if t == "portal":
        # {"type":"portal","action":"open"|"close"}: the phone can show the
        # sign-in page on the TV and bring the PiellyBox UI back
        if msg.get("action") == "close":
            return await portal_close()
        return await portal_open()
    if t == "kiosk":
        # {"type":"kiosk","action":"menu"|"jellyfin"}: the PiellyBox menu on
        # the TV, and back to Jellyfin from it (epic #2)
        if msg.get("action") == "jellyfin":
            return await kiosk_jellyfin()
        return await kiosk_menu()
    if t == "wheel":
        # scroll at the tracked cursor position: the phone pad's own
        # coordinates are not screen coordinates
        return await pointer.adispatch(
            "wheel", None, None, dy=int(float(msg.get("dy", 0))))
    if t == "key":
        key = str(msg.get("key", ""))
        text = str(msg.get("text", ""))
        if key in _CDP_KEYS or text:
            # printable char / CDP special -> virtual keyboard path
            return await pointer.akey(key, text=text, pressed=True)
        ev = input_bridge.parse_remote_message(raw)
        if ev is not None:
            await asyncio.to_thread(_key_sink, ev, "home")
        return True
    return False
