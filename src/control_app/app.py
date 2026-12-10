"""FastAPI control app — the single process on the Pi.

Serves:
  /            kiosk SPA (TV)
  /ws          WebSocket live state for the SPA
  /pair        phone-pairing page (served from the setup AP)
  /api/pair    POST {ssid, password} -> connect + remember
  /api/config  GET/PUT jellyfin_url, device_name, ts_auth_key
  /remote      WebSocket web-remote seam (501 until WebRemoteBackend lands)

On the Pi, kiosk-launcher.service runs this under systemd and points Chromium
--kiosk at http://127.0.0.1:8080. While in setup-AP mode the app binds to
0.0.0.0 so the phone can reach /pair on 192.168.4.1.
"""
from __future__ import annotations

import asyncio
import json
import os
import urllib.request
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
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

cfg = Config.load()
wifi = WifiManager(ap_ssid=cfg.setup_ap_ssid, ap_ip=cfg.setup_ap_ip)
ts = TailscaleManager(hostname=cfg.ts_hostname)

# home node name we look for in `tailscale status` (MagicDNS host of jellyfin).
# Configurable via config.yaml (`tailscale.home_node`); env var still wins in dev.
HOME_NODE = os.environ.get("PIELLYBOX_HOME_NODE") or cfg.home_node


def _jellyfin_reachable(url: str) -> bool:
    try:
        req = urllib.request.Request(url + "/healthz", method="HEAD")
        with urllib.request.urlopen(req, timeout=3) as r:
            return 200 <= r.status < 400
    except Exception:
        return False


def observe() -> Observation:
    """Read the world for the state machine. Runs in an executor thread."""
    active = wifi.active_ssid()
    known_in_range = [a.ssid for a in wifi.scan() if a.ssid in cfg.known_networks]
    if os.environ.get("PIELLYBOX_NO_AUTOCONNECT"):
        # demo/manual mode: don't treat any network as auto-connectable, so the
        # state machine falls through to the picker instead of scanning forever.
        known_in_range = []
    ts_up = ts.is_up()
    st = ts.status_json() if ts_up else {}
    home_online = ts.home_online(HOME_NODE, st) if ts_up else False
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


# When the machine wants to connect (WIFI_CONNECTING), actually do it.
_connect_intent: asyncio.Event = asyncio.Event()

# ssid currently being attempted, so the 3s poller doesn't re-fire nmcli
# (re-deleting the profile every tick could prevent the connect from landing)
_attempt: str | None = None


def _observe_with_side_effects() -> Observation:
    global _attempt
    obs = observe()
    if obs.wifi_connected:
        _attempt = None
    elif sm.cur.state.value == "wifi_connecting" and sm.cur.ssid:
        if _attempt != sm.cur.ssid:
            net = cfg.known_networks.get(sm.cur.ssid)
            wifi.connect(sm.cur.ssid, net.password if net else "")
            _attempt = sm.cur.ssid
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
            net = cfg.known_networks.get(ssid)
            wifi.connect(ssid, net.password if net else "")
            _attempt = ssid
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
            asyncio.create_task(_overlay_keeper())
            return
        await asyncio.sleep(0.5)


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
                px, py = t_rptr.result()
                snap = dict(sm.cur.__dict__)
                snap["px"], snap["py"] = px, py
                await socket.send_json({"state": snap})
                t_rptr = asyncio.create_task(rptr_q.get())
            if t_state in done:
                snap = dict(t_state.result())
                # carry the remote-pointer position so the TV can draw a dot
                if pointer.cx is not None:
                    snap["px"], snap["py"] = pointer.cx, pointer.cy
                await socket.send_json({"state": snap})
                t_state = asyncio.create_task(q.get())
            if t_action in done:
                handle_action(t_action.result())
                t_action = asyncio.create_task(actions.get())
    except WebSocketDisconnect:
        pass
    finally:
        for t in (t_state, t_action, t_rptr, rt):
            t.cancel()
        sm.unsubscribe(q)
        rptr_subs.discard(rptr_q)


def handle_action(raw: str) -> None:
    """SPA -> control-app actions (TV remote / on-screen)."""
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        return
    t = msg.get("type")
    if t == "connect" and msg.get("ssid"):
        ssid = msg["ssid"]
        net = cfg.known_networks.get(ssid)
        # known network: connect with stored password; unknown: needs pairing
        if net:
            sm.request_connect(ssid)  # poller performs the actual connect
        else:
            wifi.start_ap()           # flip to setup AP for phone pairing
            sm.cur = MachineState(state=State.WIFI_NEEDED, ssid=ssid, ap_on=True)
            sm._publish()             # TV flips to the QR/pairing screen now
    elif t == "rescan":
        wifi.stop_ap()
        sm.force_scan()
    elif t == "home":
        # return from Jellyfin to the status screen (SPA handles the nav)
        pass
    elif t == "retry":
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


@app.post("/api/pair")
async def api_pair(p: PairPayload) -> JSONResponse:
    if p.remember:
        cfg.add_network(p.ssid, p.password)
    ok = wifi.connect(p.ssid, p.password)
    # tear down AP so we can use wlan0 as a client again
    wifi.stop_ap()
    # route the connect through the state machine: WIFI_CONNECTING resets the
    # attempt guard (so the poller fires the connect) and the TV shows the
    # "Connecting to <ssid>" overlay instead of staying on the QR screen.
    sm.request_connect(p.ssid)
    return JSONResponse({"ok": ok, "ssid": p.ssid})


@app.post("/api/ap")
async def api_toggle_ap(on: bool = True) -> JSONResponse:
    if on:
        ok = wifi.start_ap()
    else:
        ok = wifi.stop_ap()
    return JSONResponse({"ok": ok, "ap_on": on})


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
        ok = ts.up(p.ts_auth_key)
        if ok:
            cfg.ts_auth_key = ""
        cfg.save()
        return {"ok": ok, "jellyfin_url": cfg.jellyfin_url}
    cfg.save()
    return {"ok": True, "jellyfin_url": cfg.jellyfin_url}


@app.get("/api/scan")
async def api_scan() -> list[dict]:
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
            if msg.get("type") == "ping":
                await socket.send_text(json.dumps({"type": "pong"}))
                continue
            t = msg.get("type")
            if t == "move":
                ok = await pointer.adispatch("move", float(msg.get("x", 0)), float(msg.get("y", 0)))
            elif t == "click":
                x = msg.get("x"); y = msg.get("y")
                ok = await pointer.adispatch("click",
                                             None if x is None else float(x),
                                             None if y is None else float(y),
                                             str(msg.get("button", "left")))
            elif t == "wheel":
                ok = await pointer.adispatch("wheel", float(msg.get("x", 0)), float(msg.get("y", 0)),
                                             int(msg.get("dy", 0)))
            elif t == "key":
                key = str(msg.get("key", ""))
                text = str(msg.get("text", ""))
                if key in _CDP_KEYS or text:
                    # printable char / CDP special -> virtual keyboard path
                    ok = await pointer.akey(key, text=text, pressed=True)
                else:
                    ev = input_bridge.parse_remote_message(raw)
                    if ev is not None:
                        input_bridge.inject_xdotool(ev)
                    ok = True
            else:
                ok = False
            _publish_rptr()  # TV dot follows the phone in real time
            await socket.send_json({"ok": ok, "via": pointer.active})
    except WebSocketDisconnect:
        pass
