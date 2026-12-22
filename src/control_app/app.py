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
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
import qrcode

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
# (a captive portal's sign-in page) and bring it back to its own UI.
# ---------------------------------------------------------------------------
HOME_URL = f"http://127.0.0.1:{PORT}/"
# True while the kiosk tab shows a captive portal's sign-in page instead of
# the PiellyBox UI.
_portal_open = False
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


async def _portal_keeper_tick() -> None:
    if _portal_open:
        # signed in, WiFi dropped, or another network picked: leave the page
        if sm.cur.state != State.PORTAL:
            await portal_close()
    elif sm.cur.state == State.PORTAL:
        # a portal session expired while Jellyfin was on screen: bring the
        # PiellyBox UI back so the TV can say what is going on
        url = await asyncio.to_thread(pointer.cdp.current_url)
        if _kiosk_elsewhere(url) and not _portal_open:
            await pointer.cdp.navigate(HOME_URL)


async def _portal_keeper() -> None:
    """Keep the kiosk tab on the right page for the portal state."""
    while True:
        await asyncio.sleep(1.0)
        try:
            await _portal_keeper_tick()
        except Exception:  # noqa: BLE001
            log.exception("portal keeper failed")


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


def _key_sink(ev: input_bridge.KeyEvent) -> None:
    """Remote keys (CEC / phone) on their way to the browser.

    While a sign-in page is on screen, Home leaves it; every other key goes to
    the page so its form can be used.
    """
    _note_input()
    if _portal_open and ev.key == "home":
        if ev.pressed and _loop is not None:
            asyncio.run_coroutine_threadsafe(portal_close(), _loop)
        return
    input_bridge.inject_xdotool(ev)


# input bridge: CEC on the Pi; inert in dev (no cec-client)
bridge = input_bridge.InputBridge(sink=_key_sink)
bridge.set_backend(input_bridge.CECBackend())


def _snap(d: dict) -> dict:
    """State snapshot for clients: machine state + where the kiosk is, the
    home node's name (status screen), settings config.yaml had to ignore (TV
    notice), and whether a network change is in flight (watchdog)."""
    snap = dict(d)
    snap["portal_open"] = _portal_open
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


app = FastAPI(title="PiellyBox control")


def _loopback(host: str | None) -> bool:
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return host == "localhost"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def _own_origins() -> set[str]:
    return {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}", f"http://[::1]:{PORT}"}


def _from_kiosk(request: Request) -> bool:
    """The request comes from the TV's own PiellyBox page (epic #1's rule).

    Loopback alone is not enough: pages from other sites shown in the kiosk
    (captive-portal sign-in pages, Jellyfin) also connect from loopback. A
    browser marks those: an `Origin` that is not the PiellyBox UI's, or
    `Sec-Fetch-Site` other than same-origin / none. Chromium sends no Origin
    on a same-origin GET, so its absence is fine; a request with neither
    header is a local program, not a web page.
    """
    if not _loopback(request.client.host if request.client else None):
        return False
    origin = request.headers.get("origin")
    if origin is not None and origin not in _own_origins():
        return False
    site = request.headers.get("sec-fetch-site")
    return site is None or site in ("same-origin", "none")


@app.middleware("http")
async def _count_remote_requests(request: Request, call_next):
    # a phone on the pairing page (or the LAN) counts as someone using the
    # box: keeps an unused setup hotspot from being stopped under it
    if not _loopback(request.client.host if request.client else None):
        _note_input()
    return await call_next(request)


@app.on_event("startup")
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


@app.on_event("shutdown")
async def _stop() -> None:
    await sm.stop()


# ---------------------------------------------------------------------------
# Kiosk SPA + live state
# ---------------------------------------------------------------------------
@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.websocket("/ws")
async def ws_state(socket: WebSocket) -> None:
    await socket.accept()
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
    t_state = t_action = t_rptr = None
    try:
        # initial snapshot
        snap = _snap(sm.cur.__dict__)
        if pointer.cx is not None:
            snap["px"], snap["py"] = pointer.cx, pointer.cy
        await socket.send_json({"state": snap})
        t_state = asyncio.create_task(q.get())
        t_action = asyncio.create_task(actions.get())
        t_rptr = asyncio.create_task(rptr_q.get())
        while True:
            # multiplex: push on state change, rptr move, OR handle an SPA action.
            # Each channel always holds exactly ONE live pending get() task; when
            # one completes we simply replace it with a fresh one. Losers are NOT
            # cancelled — they keep waiting on their queues (correct), so there is
            # no leak and no stale "done" cancelled task left in the wait set.
            done, _ = await asyncio.wait({t_state, t_action, t_rptr},
                                         return_when=asyncio.FIRST_COMPLETED)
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
    except WebSocketDisconnect:
        pass
    finally:
        for t in (t_state, t_action, t_rptr, rt):
            if t is not None:
                t.cancel()
        sm.unsubscribe(q)
        rptr_subs.discard(rptr_q)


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
    await socket.accept()
    try:
        while True:
            raw = await socket.receive_text()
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
    except WebSocketDisconnect:
        pass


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
            await asyncio.to_thread(_key_sink, ev)
        return True
    return False
