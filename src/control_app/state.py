"""StateMachine — the spine of PiellyBox.

A background poller (default 3s) reads WiFi / Tailscale / Jellyfin reachability
and transitions between states. The SPA subscribes over WebSocket and re-renders
on change; when state == READY it navigates the kiosk to jellyfin_url.

States:
  SPLASH          boot, deciding what to do
  WIFI_SCAN       looking for a known network in range
  WIFI_NEEDED     no known network found -> show picker (pairing available)
  WIFI_CONNECTING connecting to a chosen SSID
  PORTAL          wifi up, but a captive portal blocks the internet: the user
                  must complete the network's sign-in page (no timeout)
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
    PORTAL = "portal"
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
    # full | portal | limited | none (connectivity.py). "full" also when the
    # probe is off or was skipped because the home link is already up.
    connectivity: str = "full"
    # TailscaleManager.login_state(): "" | key_expired | needs_login |
    # needs_approval — why the node is off the tailnet, if it's a login problem
    ts_login: str = ""
    # why the connect to the network asked for (wifi_connecting) failed so
    # far: "" | not_found | wrong_password | failed (wifi.classify_connect_error)
    connect_error: str = ""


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
    connectivity: str = "full"
    ts_login: str = ""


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
            return _online(obs)
        # not yet connected: a known net is in range? give the connect attempt
        # (fired by the poller) up to stuck_timeout, otherwise drop to the
        # picker — a stale stored password must not strand us on the splash.
        if obs.known_in_range and time.time() - cur.updated <= stuck_timeout:
            return _stamp(cur, obs)
        return _go(State.WIFI_NEEDED, obs=obs)

    if s == State.WIFI_NEEDED:
        if obs.wifi_connected and obs.active_ssid:
            return _online(obs)
        return _stamp(cur, obs)  # user is picking; nothing else to do

    if s == State.WIFI_CONNECTING:
        # only the network we asked for counts: when re-picking while already
        # online, the old network is still active until the switch lands
        if obs.wifi_connected and obs.active_ssid and (
            cur.ssid is None or obs.active_ssid == cur.ssid
        ):
            return _online(obs)
        if obs.connect_error == "wrong_password":
            # retrying won't help: say so now, not after the 60 s timeout
            return _go(State.ERROR, ssid=cur.ssid, error_step="wrong password", obs=obs)
        if time.time() - cur.updated > stuck_timeout:
            # the app retries "not found" / other failures until here
            step = ("network not found" if obs.connect_error == "not_found"
                    else "wifi connect timed out")
            return _go(State.ERROR, ssid=cur.ssid, error_step=step, obs=obs)
        return _stamp(cur, obs)  # give the connect attempt a moment

    if s == State.PORTAL:
        if not obs.wifi_connected:
            return _go(State.WIFI_NEEDED, error_step="wifi dropped", obs=obs)
        if _all_green(obs):
            # the probe says "portal" but home answers (e.g. the probe host is
            # blocked on this network): never hold the user here
            return _go(State.READY, ssid=obs.active_ssid or cur.ssid, obs=obs)
        if obs.connectivity != "portal":
            # signed in (or the portal went away): fresh timer for tailscale
            return _go(State.TS_CONNECTING, ssid=obs.active_ssid or cur.ssid, obs=obs)
        # no stuck timeout here: the user is working through the sign-in page
        return _stamp(cur, obs)

    if s == State.TS_CONNECTING:
        if not obs.wifi_connected:
            return _go(State.WIFI_NEEDED, error_step="wifi dropped", obs=obs)
        if _all_green(obs):
            return _go(State.READY, ssid=obs.active_ssid or cur.ssid, obs=obs)
        if obs.connectivity == "portal":
            # also how an expired portal session surfaces: READY -> link lost
            # -> here -> PORTAL, instead of the generic error after 60 s
            return _go(State.PORTAL, ssid=obs.active_ssid or cur.ssid, obs=obs)
        if (time.time() - cur.updated > stuck_timeout
                or (obs.ts_login == "key_expired" and not obs.ts_up)):
            # an expired node key won't fix itself: say so now, not in 60 s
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
            if obs.connectivity == "portal" and not _all_green(obs):
                return _go(State.PORTAL, ssid=obs.active_ssid, obs=obs)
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


def _all_green(obs: Observation) -> bool:
    return bool(obs.ts_up and obs.home_online and obs.jellyfin_reachable)


def _online(obs: Observation) -> MachineState:
    """WiFi just came up: straight to the portal screen when one is in the way."""
    if obs.connectivity == "portal" and not _all_green(obs):
        return _go(State.PORTAL, ssid=obs.active_ssid, obs=obs)
    return _go(State.TS_CONNECTING, ssid=obs.active_ssid, obs=obs)


# error_step for each TailscaleManager.login_state()
_TS_LOGIN_STEPS = {
    "key_expired": "tailscale key expired",
    "needs_login": "tailscale not logged in",
    "needs_approval": "tailscale device not approved",
}
_TS_ERROR_STEPS = ("tailscale not up", "home node offline", "jellyfin unreachable",
                   *_TS_LOGIN_STEPS.values())


def _ts_error_step(obs: Observation) -> str:
    """Name the failing step for the diagnostics screen."""
    if not obs.ts_up:
        return _TS_LOGIN_STEPS.get(obs.ts_login, "tailscale not up")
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
        connectivity=obs.connectivity if obs else "full",
        ts_login=obs.ts_login if obs else "",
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
        connectivity=obs.connectivity,
        ts_login=obs.ts_login,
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
        if self.cur.state in (State.WIFI_NEEDED, State.ERROR, State.PORTAL):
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
