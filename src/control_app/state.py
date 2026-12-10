"""StateMachine — the spine of PiellyBox.

A background poller (default 3s) reads WiFi / Tailscale / Jellyfin reachability
and transitions between states. The SPA subscribes over WebSocket and re-renders
on change; when state == READY it navigates the kiosk to jellyfin_url.

States:
  SPLASH          boot, deciding what to do
  WIFI_SCAN       looking for a known network in range
  WIFI_NEEDED     no known network found -> show picker (pairing available)
  WIFI_CONNECTING connecting to a chosen SSID
  TS_CONNECTING   wifi up, waiting for tailscale home link
  READY           everything green -> launch Jellyfin
  ERROR           stuck; diagnostics screen shows the failing step

Transitions are pure functions of (state, observations) so they unit-test clean.
"""
from __future__ import annotations

import asyncio
import enum
import logging
import time
from dataclasses import dataclass, field


log = logging.getLogger("piellybox.state")


class State(str, enum.Enum):
    SPLASH = "splash"
    WIFI_SCAN = "wifi_scan"
    WIFI_NEEDED = "wifi_needed"
    WIFI_CONNECTING = "wifi_connecting"
    TS_CONNECTING = "ts_connecting"
    READY = "ready"
    ERROR = "error"


@dataclass
class Observation:
    wifi_connected: bool
    active_ssid: str | None = None
    known_in_range: list[str] = field(default_factory=list)
    ts_up: bool = False
    home_online: bool = False
    jellyfin_reachable: bool = False
    ap_on: bool = False  # setup hotspot currently up (phone pairing in flight)
    ts_ip: str | None = None  # this device's assigned Tailscale IP (banner)
    jellyfin_url: str = ""  # configured target, surfaced for the UI banner


@dataclass
class MachineState:
    state: State = State.SPLASH
    ssid: str | None = None
    error_step: str | None = None
    updated: float = field(default_factory=time.time)
    # live observation snapshot, so the UI can show per-step status (dots)
    ts_up: bool = False
    home_online: bool = False
    jellyfin_reachable: bool = False
    ap_on: bool = False  # setup hotspot is up -> TV shows the pairing screen
    ts_ip: str | None = None  # assigned tailnet IP -> top banner (fallback URL)
    jellyfin_url: str = ""


def transition(
    cur: MachineState, obs: Observation, stuck_timeout: float = 60.0
) -> MachineState:
    """Pure transition table. Side-effect free; the poller applies results.

    The returned state always carries the latest observation snapshot, so the
    UI's status dots update even when the *state* itself doesn't change.
    `stuck_timeout` bounds how long we wait in TS_CONNECTING / WIFI_CONNECTING
    before surfacing ERROR, and how long the boot splash waits for a known
    network to come up before falling through to the picker.
    """
    s = cur.state

    if s in (State.SPLASH, State.WIFI_SCAN):
        if obs.wifi_connected and obs.active_ssid:
            return _go(State.TS_CONNECTING, ssid=obs.active_ssid, obs=obs)
        # not yet connected: a known net is in range? give the connect attempt
        # (fired by the poller) up to stuck_timeout, otherwise drop to the
        # picker — a stale stored password must not strand us on the splash.
        if obs.known_in_range and time.time() - cur.updated <= stuck_timeout:
            return _stamp(cur, obs)
        return _go(State.WIFI_NEEDED, obs=obs)

    if s == State.WIFI_NEEDED:
        if obs.wifi_connected and obs.active_ssid:
            return _go(State.TS_CONNECTING, ssid=obs.active_ssid, obs=obs)
        return _stamp(cur, obs)  # user is picking; nothing else to do

    if s == State.WIFI_CONNECTING:
        # only the network we asked for counts: when re-picking while already
        # online, the old network is still active until the switch lands
        if obs.wifi_connected and obs.active_ssid and (
            cur.ssid is None or obs.active_ssid == cur.ssid
        ):
            return _go(State.TS_CONNECTING, ssid=obs.active_ssid, obs=obs)
        if time.time() - cur.updated > stuck_timeout:
            return _go(
                State.ERROR, ssid=cur.ssid,
                error_step="wifi connect timed out", obs=obs,
            )
        return _stamp(cur, obs)  # give the connect attempt a moment

    if s == State.TS_CONNECTING:
        if not obs.wifi_connected:
            return _go(State.WIFI_NEEDED, error_step="wifi dropped", obs=obs)
        if obs.ts_up and obs.home_online and obs.jellyfin_reachable:
            return _go(State.READY, ssid=obs.active_ssid or cur.ssid, obs=obs)
        if time.time() - cur.updated > stuck_timeout:
            return _go(
                State.ERROR, ssid=cur.ssid,
                error_step=_ts_error_step(obs), obs=obs,
            )
        return _stamp(cur, obs)

    if s == State.READY:
        if not (obs.wifi_connected and obs.ts_up and obs.jellyfin_reachable):
            return _go(
                State.TS_CONNECTING, ssid=obs.active_ssid or cur.ssid,
                error_step="link lost", obs=obs,
            )
        return _stamp(cur, obs)

    # ERROR: only leave when the thing that failed is actually green again
    # (or the user hits retry -> force_scan). Bouncing straight back to
    # TS_CONNECTING would hide the error screen after one poll.
    if s == State.ERROR:
        if obs.wifi_connected and obs.active_ssid:
            ts_failed = cur.error_step in _TS_ERROR_STEPS
            all_green = obs.ts_up and obs.home_online and obs.jellyfin_reachable
            if all_green or not ts_failed:
                return _go(State.TS_CONNECTING, ssid=obs.active_ssid, obs=obs)
            # still broken: keep the screen, but name the *current* failing step
            nxt = _stamp(cur, obs)
            nxt.error_step = _ts_error_step(obs)
            return nxt
        return _stamp(cur, obs)

    return _stamp(cur, obs)


_TS_ERROR_STEPS = ("tailscale not up", "home node offline", "jellyfin unreachable")


def _ts_error_step(obs: Observation) -> str:
    """Name the failing step for the diagnostics screen."""
    if not obs.ts_up:
        return "tailscale not up"
    if not obs.home_online:
        return "home node offline"
    return "jellyfin unreachable"


def _go(
    state: State,
    ssid: str | None = None,
    error_step: str | None = None,
    obs: Observation | None = None,
) -> MachineState:
    return MachineState(
        state=state,
        ssid=ssid,
        error_step=error_step,
        updated=time.time(),
        ts_up=bool(obs.ts_up) if obs else False,
        home_online=bool(obs.home_online) if obs else False,
        jellyfin_reachable=bool(obs.jellyfin_reachable) if obs else False,
        ap_on=bool(obs.ap_on) if obs else False,
        ts_ip=obs.ts_ip if obs else None,
        jellyfin_url=obs.jellyfin_url if obs else "",
    )


def _stamp(cur: MachineState, obs: Observation) -> MachineState:
    """Same state/ssid/error_step (and entry time), fresh observation snapshot."""
    return MachineState(
        state=cur.state,
        ssid=cur.ssid,
        error_step=cur.error_step,
        updated=cur.updated,
        ts_up=obs.ts_up,
        home_online=obs.home_online,
        jellyfin_reachable=obs.jellyfin_reachable,
        ap_on=obs.ap_on,  # fresh: pairing done -> AP off -> TV leaves QR screen
        ts_ip=obs.ts_ip,
        jellyfin_url=obs.jellyfin_url,
    )


class StateMachine:
    """Owns the current state and runs the async poll loop."""

    def __init__(self, observe, interval: float = 3.0, stuck_timeout: float = 60.0):
        # observe() -> Observation (provided by app.py wiring managers)
        self.observe = observe
        self.interval = interval
        self.stuck_timeout = stuck_timeout
        self.cur = MachineState(state=State.SPLASH)
        self._obs: Observation | None = None
        self._listeners: list[asyncio.Queue] = []
        self._task: asyncio.Task | None = None
        # "Re-pick network" while online: keep showing the picker instead of
        # bouncing back to TS_CONNECTING because wifi is (still) connected.
        self.hold_picker = False

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._listeners.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._listeners:
            self._listeners.remove(q)

    def _publish(self) -> None:
        for q in list(self._listeners):
            try:
                q.put_nowait(dict(self.cur.__dict__))
            except asyncio.QueueFull:
                pass

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                obs = await asyncio.get_running_loop().run_in_executor(
                    None, self.observe
                )
                self._obs = obs
                seen = self.cur
                if self.hold_picker and seen.state == State.WIFI_NEEDED:
                    new = _stamp(seen, obs)
                else:
                    new = transition(seen, obs, self.stuck_timeout)
                # observe() runs in a thread and can take seconds: if a UI
                # action changed the state meanwhile, don't overwrite it with a
                # transition computed from the stale one
                if self.cur is seen and new != seen:
                    self.cur = new
                    self._publish()
            except Exception:
                # never let the poller die, but don't hide why a tick failed
                log.exception("state poll failed")
            await asyncio.sleep(self.interval)

    # -- actions driven by UI / pairing ---------------------------------
    def force_scan(self) -> None:
        self.hold_picker = False
        if self.cur.state in (State.WIFI_NEEDED, State.ERROR):
            self.cur = _go(State.WIFI_SCAN, obs=self._last_obs())
            self._publish()

    def repick(self) -> None:
        """Show the network picker now, even while a network is connected."""
        self.hold_picker = True
        self.cur = _go(State.WIFI_NEEDED, obs=self._last_obs())
        self._publish()

    def release_picker(self) -> None:
        """Leave a held picker (Back): the next poll resumes normal flow."""
        self.hold_picker = False

    def request_connect(self, ssid: str) -> None:
        # app.py's poller performs the actual WifiManager.connect; we set intent
        self.hold_picker = False
        self.cur = _go(State.WIFI_CONNECTING, ssid=ssid, obs=self._last_obs())
        self._publish()

    def _last_obs(self) -> Observation | None:
        return getattr(self, "_obs", None)
