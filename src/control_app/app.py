"""FastAPI control app — the single process on the Pi.

Serves:
  /            kiosk SPA (TV)
  /ws          WebSocket live state for the SPA
  /pair        phone-pairing page (served from the setup AP)
  /api/pair    POST {ssid, password} -> connect + remember
  /api/config  GET/PUT jellyfin_url, device_name, ts_auth_key
  /remote      phone touchpad/keyboard page, driven over /ws-remote

On the Pi, piellybox-control.service runs this under systemd and
piellybox-kiosk.service points Chromium --kiosk at http://127.0.0.1:8080. The
app listens on all interfaces so the phone can reach /pair on the setup
hotspot (192.168.4.1:8080) and /remote on the LAN.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.request
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel
import qrcode

from config import Config
from state import StateMachine, Observation, State, MachineState
from tailscale import TailscaleManager
from wifi import WifiManager
import input_bridge
from pointer import PointerRouter, CDP_KEYS as _CDP_KEYS

STATIC = Path(__file__).parent / "static"
PORT = int(os.environ.get("PIELLYBOX_PORT", "8080"))
log = logging.getLogger("piellybox.app")

cfg = Config.load()
wifi = WifiManager(ap_ssid=cfg.setup_ap_ssid, ap_ip=cfg.setup_ap_ip, port=PORT)
ts = TailscaleManager(hostname=cfg.ts_hostname)

# home node name we look for in `tailscale status` (MagicDNS host of jellyfin).
# Configurable via config.yaml (`tailscale.home_node`); env var still wins in dev.
# Read on every poll so a change through /api/config applies without a restart.
def home_node() -> str:
    return os.environ.get("PIELLYBOX_HOME_NODE") or cfg.home_node


def _jellyfin_reachable(url: str) -> bool:
    # Jellyfin's liveness endpoint is /health (200 "Healthy"); GET, because
    # not every reverse proxy in front of it answers HEAD.
    try:
        req = urllib.request.Request(url.rstrip("/") + "/health", method="GET")
        with urllib.request.urlopen(req, timeout=3) as r:
            return 200 <= r.status < 400
    except Exception:
        return False


def observe() -> Observation:
    """Read the world for the state machine. Runs in an executor thread."""
    active = wifi.active_ssid()
    # While connected (i.e. during playback) nothing needs a fresh scan, and
    # scanning takes the single radio off-channel every few seconds.
    aps = wifi.last_scan if (active and wifi.last_scan) else wifi.scan()
    known_in_range = [
        a.ssid for a in aps
        if a.ssid in cfg.known_networks and a.ssid not in _failed
    ]
    if os.environ.get("PIELLYBOX_NO_AUTOCONNECT"):
        # demo/manual mode: don't treat any network as auto-connectable, so the
        # state machine falls through to the picker instead of scanning forever.
        known_in_range = []
    ts_up = ts.is_up()
    st = ts.status_json() if ts_up else {}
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
# tailscale auth key we already tried (don't burn CPU retrying a bad key)
_ts_key_tried: str | None = None


def _new_attempt() -> None:
    """A user asked for a (re)connect: forget what was tried before."""
    global _attempt
    _attempt = None
    _failed.clear()


def _password_for(ssid: str) -> str:
    if ssid in _pending_pw:
        return _pending_pw.pop(ssid)
    net = cfg.known_networks.get(ssid)
    return net.password if net else ""


def _tailscale_bringup(obs: Observation) -> None:
    """First-run tailnet join with the one-time key from config.yaml."""
    global _ts_key_tried
    key = cfg.ts_auth_key
    if not (obs.wifi_connected and not obs.ts_up and key and key != _ts_key_tried):
        return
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
        elif _attempt != cur.ssid:
            _attempt = cur.ssid
            if not wifi.connect(cur.ssid, _password_for(cur.ssid)):
                log.warning("wifi connect to %r failed", cur.ssid)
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
            if not wifi.connect(ssid, _password_for(ssid)):
                log.warning("auto-connect to known network %r failed", ssid)
                _failed.add(ssid)  # next tick tries the next one / the picker
    _tailscale_bringup(obs)
    return obs


sm = StateMachine(observe=_observe_with_side_effects, interval=3.0)

# input bridge: CEC on the Pi; inert in dev (no cec-client)
bridge = input_bridge.InputBridge(sink=input_bridge.inject_xdotool)
bridge.set_backend(input_bridge.CECBackend())

# phone-as-mouse: pointer router (CDP primary, xdotool fallback)
pointer = PointerRouter(cdp_port=int(os.environ.get("PIELLYBOX_CDP_PORT", "9222")))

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


@app.on_event("startup")
async def _start() -> None:
    pointer.bind_loop(asyncio.get_running_loop())
    await sm.start()
    asyncio.create_task(_cdp_watcher())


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
        snap = dict(sm.cur.__dict__)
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
                snap = dict(t_state.result())
                # carry the remote-pointer position so the TV can draw a dot
                if pointer.cx is not None:
                    snap["px"], snap["py"] = pointer.cx, pointer.cy
                await socket.send_json({"state": snap})
                t_state = asyncio.create_task(q.get())
            if t_action in done:
                try:
                    await handle_action(t_action.result())
                except Exception:  # a bad message must not drop the TV socket
                    log.exception("SPA action failed")
                t_action = asyncio.create_task(actions.get())
    except WebSocketDisconnect:
        pass
    finally:
        for t in (t_state, t_action, t_rptr, rt):
            if t is not None:
                t.cancel()
        sm.unsubscribe(q)
        rptr_subs.discard(rptr_q)


async def handle_action(raw: str) -> None:
    """SPA -> control-app actions (TV remote / on-screen).

    nmcli/systemctl calls take seconds: they run in a thread so the event loop
    (all WebSockets) keeps breathing.
    """
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        return
    if not isinstance(msg, dict):
        return
    t = msg.get("type")
    if t == "connect" and msg.get("ssid"):
        ssid = str(msg["ssid"])
        seen = next((a for a in wifi.last_scan if a.ssid == ssid), None)
        _new_attempt()
        # known network: stored password. Open network: nothing to type.
        # Anything else needs the phone to enter the password -> pairing AP.
        if ssid in cfg.known_networks or (seen is not None and not seen.secured):
            sm.request_connect(ssid)  # poller performs the actual connect
        elif await asyncio.to_thread(wifi.start_ap):
            sm.hold_picker = False
            sm.cur = MachineState(state=State.WIFI_NEEDED, ssid=ssid, ap_on=True)
            sm._publish()             # TV flips to the QR/pairing screen now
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
        sm.force_scan()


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
    return dict(sm.cur.__dict__)


@app.get("/api/qr")
async def api_qr(text: str = "") -> Response:
    """Render a QR code PNG for the TV pairing screen (scan with phone)."""
    import io

    buf = io.BytesIO()
    qrcode.make(text or wifi.qr_payload()).save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png")


async def _finish_pairing(ssid: str) -> None:
    # let the HTTP response reach the phone before its hotspot disappears
    await asyncio.sleep(1.0)
    # wlan0 can't join a network while it is the AP: tear the AP down first
    await asyncio.to_thread(wifi.stop_ap)
    # route the connect through the state machine: the poller fires it and the
    # TV shows the "Connecting to <ssid>" overlay instead of the QR screen.
    _new_attempt()
    sm.request_connect(ssid)


_bg_tasks: set[asyncio.Task] = set()


@app.post("/api/pair")
async def api_pair(p: PairPayload) -> JSONResponse:
    """Accept credentials from the phone. The connect itself happens after the
    hotspot is down, so the result is reported on the TV, not to the phone."""
    if not p.ssid:
        return JSONResponse({"ok": False, "error": "ssid required"}, status_code=400)
    if p.remember:
        await asyncio.to_thread(cfg.add_network, p.ssid, p.password)
    else:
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
async def api_get_config() -> dict:
    return {
        "jellyfin_url": cfg.jellyfin_url,
        "device_name": cfg.device_name,
        "home_node": cfg.home_node,
        "ts_hostname": cfg.ts_hostname,
        "known_networks": list(cfg.known_networks.keys()),
        "ap_ssid": cfg.setup_ap_ssid,
        "ap_ip": cfg.setup_ap_ip,
        "ap_passphrase": cfg.setup_ap_passphrase,
        "pair_url": wifi.qr_payload(),
    }


@app.put("/api/config")
async def api_put_config(p: ConfigPayload) -> dict:
    if p.jellyfin_url is not None:
        cfg.jellyfin_url = p.jellyfin_url.rstrip("/")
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
    return [
        {
            "ssid": a.ssid,
            "signal": a.signal,
            "bars": a.bars,
            "secured": a.secured,
            "known": a.ssid in cfg.known_networks,
        }
        for a in wifi.scan()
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
            await asyncio.to_thread(input_bridge.inject_xdotool, ev)
        return True
    return False
