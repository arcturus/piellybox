"""Pointer injection — makes the phone act as a mouse for the kiosk Chrome.

Two sinks behind one router:
  CdpSink   (primary) Chromium --remote-debugging-port -> Input.dispatchMouseEvent
  XdoSink   (fallback) xdotool mousemove/click/when available (X11 only)

The phone sends absolute screen coordinates (the kiosk fills the whole screen,
so phone coords == screen coords == CDP viewport coords).
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import urllib.request

log = logging.getLogger("piellybox.pointer")

# CDP special-key values the phone keyboard may send (no `text` payload).
CDP_KEYS = {"Backspace", "Enter", "Tab", "Escape", "ArrowUp", "ArrowDown",
            "ArrowLeft", "ArrowRight", "Delete", "Home", "End"}


class CdpSink:
    """Dispatches pointer events through Chrome DevTools Protocol."""

    name = "cdp"

    def __init__(self, host: str = "127.0.0.1", port: int = 9222):
        self.base = f"http://{host}:{port}"
        self._ws_url: str | None = None
        self._target_id: str | None = None
        self._ws = None
        self._id = 0
        self.screen_w, self.screen_h = 1280, 720  # defaults until CDP reports

    # -- discovery ---------------------------------------------------------
    def _find_page_target(self) -> tuple[str | None, str | None]:
        """Return (webSocketDebuggerUrl, targetId) of the first page target."""
        try:
            with urllib.request.urlopen(self.base + "/json/list", timeout=3) as r:
                targets = json.loads(r.read().decode())
        except Exception:
            return None, None
        for t in targets:
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                return t["webSocketDebuggerUrl"], t.get("id")
        return None, None

    async def connect(self) -> bool:
        """Connect to the first CDP page target. Returns True on success."""
        if self._ws is not None:
            return True
        url, tid = await asyncio.to_thread(self._find_page_target)
        if not url:
            return False
        try:
            import websockets

            self._ws = await websockets.connect(url, max_size=None)
            self._ws_url = url
            self._target_id = tid
            log.info("CDP connected: %s", url)
            # learn the window size so relative moves start from the true center.
            # Browser.getWindowForTarget needs an explicit targetId on recent
            # Chrome — without it the call errors and we'd stay at 1280x720.
            try:
                res = await self._rpc("Browser.getWindowForTarget",
                                      {"targetId": tid} if tid else None)
                b = res.get("bounds", {})
                if b.get("width"):
                    self.screen_w, self.screen_h = int(b["width"]), int(b["height"])
            except Exception:  # noqa: BLE001
                pass
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("CDP connect failed: %s", e)
            self._ws = None
            return False

    async def _rpc(self, method: str, params: dict | None = None):
        """Request/response round-trip (used for window-bounds lookup)."""
        # one round-trip at a time: the overlay keeper and the WS handlers
        # share this socket, and websockets forbids concurrent recv()
        if self._rpc_lock is None:
            self._rpc_lock = asyncio.Lock()
        async with self._rpc_lock:
            ws = self._ws
            if ws is None:
                raise ConnectionError("CDP not connected")
            self._id += 1
            rid = self._id
            await ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
            while True:
                # also drains replies to fire-and-forget _send() calls + events
                raw = await asyncio.wait_for(ws.recv(), timeout=3)
                msg = json.loads(raw)
                if msg.get("id") == rid:
                    return msg.get("result", {})

    _rpc_lock: asyncio.Lock | None = None

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
        self._ws = None

    # -- navigation --------------------------------------------------------
    async def navigate(self, url: str) -> bool:
        """Send the kiosk tab to `url`. True when Chrome accepted the request."""
        for _ in range(2):  # second try after a dropped socket
            if self._ws is None and not await self.connect():
                return False
            try:
                res = await self._rpc("Page.navigate", {"url": url})
                # blocked/unresolvable URLs still navigate (to Chrome's error
                # page); only a refused request counts as a failure
                return "frameId" in res
            except Exception as e:  # noqa: BLE001
                log.warning("CDP navigate failed: %s", e)
                await self.close()
        return False

    def current_url(self) -> str | None:
        """URL the kiosk tab is showing now (blocking HTTP call to Chrome)."""
        try:
            with urllib.request.urlopen(self.base + "/json/list", timeout=3) as r:
                targets = json.loads(r.read().decode())
        except Exception:  # noqa: BLE001
            return None
        for t in targets:
            if t.get("type") == "page":
                return t.get("url")
        return None

    # -- dispatch ------------------------------------------------------------
    async def _send(self, method: str, params: dict) -> None:
        if self._ws is None:
            return
        self._id += 1
        try:
            await self._ws.send(json.dumps({"id": self._id, "method": method, "params": params}))
        except Exception as e:  # noqa: BLE001
            log.warning("CDP send failed (%s): %s", method, e)
            self._ws = None

    async def move(self, x: float, y: float) -> bool:
        if self._ws is None and not await self.connect():
            return False
        await self._send("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": int(x), "y": int(y)})
        return True

    async def click(self, x: float, y: float, button: str = "left") -> bool:
        if self._ws is None and not await self.connect():
            return False
        for etype in ("mousePressed", "mouseReleased"):
            await self._send("Input.dispatchMouseEvent", {
                "type": etype, "x": int(x), "y": int(y),
                "button": button, "clickCount": 1})
        return True

    async def wheel(self, x: float, y: float, dy: int) -> bool:
        if self._ws is None and not await self.connect():
            return False
        await self._send("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": int(x), "y": int(y),
            "deltaX": 0, "deltaY": int(dy)})
        return True

    # -- keyboard (virtual keys from the phone) ---------------------------
    # CDP Input.dispatchKeyEvent with `text` on keyDown delivers real typing
    # to whatever field has focus — including Jellyfin's login form. Special
    # keys (backspace/enter/...) carry no text; modifiers are tracked so a
    # held Shift reaches the page in the event's `modifiers` bitmask.

    # CDP Input.dispatchKeyEvent `modifiers`: Alt=1, Ctrl=2, Meta/Cmd=4, Shift=8
    CDP_MODS = {"alt": 1, "ctrl": 2, "meta": 4, "shift": 8}

    # special key -> (CDP code, virtual keycode). Printable keys derive
    # their code from the character (KeyA, Digit5, ...).
    KEY_CODES = {
        "Backspace": ("Backspace", 8),
        "Enter": ("Enter", 13),
        "Tab": ("Tab", 9),
        "Escape": ("Escape", 27),
        "Delete": ("Delete", 46),
        "Home": ("Home", 36),
        "End": ("End", 35),
        "ArrowUp": ("ArrowUp", 38),
        "ArrowDown": ("ArrowDown", 40),
        "ArrowLeft": ("ArrowLeft", 37),
        "ArrowRight": ("ArrowRight", 39),
    }

    def _key_code(self, key: str) -> tuple[str, int]:
        if key in self.KEY_CODES:
            return self.KEY_CODES[key]
        if len(key) == 1:
            c = key
            if c.isalpha():
                return "Key" + c.upper(), ord(c.upper())
            if c.isdigit():
                return "Digit" + c, ord(c)
            if c == " ":
                return "Space", 32
            return c, ord(c)
        return key, 0

    def _mod_bits(self) -> int:
        return sum(v for k, v in self.CDP_MODS.items() if k in self._mods)

    async def key(self, key: str, text: str = "", pressed: bool = True,
                  mods: tuple[str, ...] = ()) -> bool:
        """Inject one logical key press. `key` is a CDP key value (e.g.
        'Backspace', 'Enter', 'a'); `text` is the produced character.

        A full tap (pressed=True) sends keyDown AND keyUp — special keys
        like Backspace/Enter only act on the complete cycle, and Chromium
        wants a real `code` + virtual keycode for them.
        """
        if self._ws is None and not await self.connect():
            return False
        self._mods = set(mods)
        if key == "Enter" and not text:
            # without the "\r" char Chromium fires keydown but never the
            # keypress that activates a focused button/link or submits a form
            text = "\r"
        code, vk = self._key_code(key)
        base: dict = {"type": "keyDown", "key": key, "code": code,
                      "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
                      "modifiers": self._mod_bits()}
        if text:
            # unmodifiedText = the char without shift (what Chromium echoes);
            # for our purposes both equal the typed character.
            base["text"] = text
            base["unmodifiedText"] = text
        await self._send("Input.dispatchKeyEvent", base)
        if pressed:
            up = dict(base, type="keyUp")
            await self._send("Input.dispatchKeyEvent", up)
        return True

    _mods: set = set()

    # -- on-page pointer dot -------------------------------------------------
    # The TV dot in our SPA disappears once the kiosk navigates to Jellyfin.
    # To keep visible cursor feedback on ANY page, we inject a small overlay
    # element into every document the tab loads (Page.addScriptToEvaluateOnNew
    # Document) and move it with Runtime.evaluate. The CDP connection is per-
    # TARGET, not per-document, so it survives navigation to Jellyfin.

    OVERLAY_INSTALL = (
        "(function(){"
        "if(window.__jbptrInstalled)return;"
        "window.__jbptrInstalled=true;"
        "var d=document.createElement('div');"
        "d.id='__jbptr';"
        "d.style.cssText='position:fixed;left:0;top:0;width:22px;height:22px;"
        "margin:-11px 0 0 -11px;border-radius:50%;background:rgba(255,166,66,.9);"
        "border:2px solid #fff;box-shadow:0 0 8px rgba(0,0,0,.8);"
        "pointer-events:none;z-index:2147483647;display:none;';"
        "function add(){(document.body||document.documentElement).appendChild(d);}"
        "if(document.body){add();}"
        "else{document.addEventListener('DOMContentLoaded',add);};"
        "})();"
    )

    def _overlay_move_expr(self, x: float, y: float) -> str:
        return (
            "(function(){"
            "var d=document.getElementById('__jbptr');"
            "if(!d){return false;}"
            f"d.style.display='block';d.style.transform='translate({int(x)}px,{int(y)}px)';"
            "return true;"
            "})();"
        )

    async def install_overlay(self) -> bool:
        """Register the dot-injector for all future loads + inject into the
        current document. Idempotent; safe to call after every reconnect."""
        if self._ws is None and not await self.connect():
            return False
        try:
            await self._rpc("Page.enable")
            await self._rpc("Page.addScriptToEvaluateOnNewDocument",
                            {"source": self.OVERLAY_INSTALL, "runImmediately": True})
            # current document (may already be Jellyfin) — inject now too.
            await self._rpc("Runtime.evaluate",
                            {"expression": self.OVERLAY_INSTALL})
            log.info("pointer overlay installed on tab")
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("overlay install failed: %s", e)
            return False

    async def move_overlay(self, x: float, y: float) -> bool:
        """Move the injected dot on whatever page the tab currently shows."""
        if self._ws is None:
            return False
        try:
            await self._rpc("Runtime.evaluate",
                            {"expression": self._overlay_move_expr(x, y)})
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("overlay move failed: %s", e)
            self._ws = None
            return False


class XdoSink:
    """xdotool fallback (X11 only)."""

    name = "xdotool"

    def __init__(self):
        self._ok = shutil.which("xdotool") is not None

    async def move(self, x: float, y: float) -> bool:
        if not self._ok:
            return False
        await asyncio.to_thread(
            subprocess.run, ["xdotool", "mousemove", str(int(x)), str(int(y))],
            check=False, timeout=3)
        return True

    async def click(self, x: float, y: float, button: str = "left") -> bool:
        if not self._ok:
            return False
        btn = {"left": 1, "right": 3, "middle": 2}.get(button, 1)
        await asyncio.to_thread(
            subprocess.run, ["xdotool", "mousemove", str(int(x)), str(int(y)),
                             "click", str(btn)],
            check=False, timeout=3)
        return True

    async def wheel(self, x: float, y: float, dy: int) -> bool:
        if not self._ok:
            return False
        clicks = max(1, min(5, abs(dy) // 120))
        btn = "5" if dy > 0 else "4"  # deltaY>0 = scroll down = X11 button 5
        await asyncio.to_thread(
            subprocess.run, ["xdotool", "click", "--repeat", str(clicks), btn],
            check=False, timeout=3)
        return True


class PointerRouter:
    """Tries CDP first, falls back to xdotool. Thread-safe dispatch."""

    def __init__(self, cdp_port: int = 9222):
        self.cdp = CdpSink(port=cdp_port)
        self.xdo = XdoSink()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.active: str = "none"
        # last known cursor position (for relative touchpad moves); None until
        # the phone has moved anything (so the TV dot stays hidden pre-first-move)
        self.cx: float | None = None
        self.cy: float | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def _dispatch(self, action: str, x: float, y: float,
                        button: str, dy: int) -> bool:
        """x/y are ABSOLUTE screen coords (relative math done in dispatch())."""
        if action == "move":
            coro = self.cdp.move(x, y)
        elif action == "click":
            self.cx, self.cy = float(x), float(y)  # absolute; sync cursor pos
            coro = self.cdp.click(x, y, button)
        elif action == "wheel":
            coro = self.cdp.wheel(x, y, dy)
        else:
            return False
        if await coro:
            self.active = "cdp"
            return True
        # CDP unavailable -> xdotool fallback (X11 only)
        if action == "move":
            fb = self.xdo.move(x, y)
        elif action == "click":
            fb = self.xdo.click(x, y, button)
        else:
            fb = self.xdo.wheel(x, y, dy)
        if await fb:
            self.active = "xdotool"
            return True
        self.active = "none"
        return False

    def _resolve(self, action: str, x: float | None, y: float | None) -> tuple[float | None, float | None]:
        """Relative->absolute cursor math (pure; unit-tested).

        First move starts from screen center. Returns (None, None) when no
        position is known yet (e.g. a click before any move) — caller skips.
        """
        if action == "move":
            dx, dy = float(x or 0), float(y or 0)
            w, h = self.cdp.screen_w, self.cdp.screen_h
            cx = (self.cx if self.cx is not None else w / 2) + dx
            cy = (self.cy if self.cy is not None else h / 2) + dy
            self.cx = max(0.0, min(float(w), cx))
            self.cy = max(0.0, min(float(h), cy))
        elif x is None or y is None:
            pass  # use last tracked position (may be None)
        else:
            self.cx, self.cy = float(x), float(y)
        return self.cx, self.cy

    async def akey(self, key: str, text: str = "", pressed: bool = True,
                   mods: tuple[str, ...] = ()) -> bool:
        """Async keyboard entry point (WS callers). CDP first, xdotool fallback.

        `key` is the CDP key value ('a', 'Backspace', 'Enter', ...); `text`
        is the typed character for printable keys; `mods` are held modifiers.
        """
        if await self.cdp.key(key, text=text, pressed=pressed, mods=mods):
            self.active = "cdp"
            return True
        # xdotool fallback (X11 only): map a few specials, type chars via xdotool
        import subprocess

        async def _xdo() -> bool:
            if not self.xdo._ok:
                return False
            special = {"backspace": "BackSpace", "enter": "Return",
                       "tab": "Tab", "escape": "Escape", "delete": "Delete",
                       "arrowup": "Up", "arrowdown": "Down",
                       "arrowleft": "Left", "arrowright": "Right"}
            if text and key.lower() not in special:
                # xdotool type handles shift/uppercase/symbols for us
                cmd = ["xdotool", "type", "--clearmodifiers", "--delay", "0", text]
            else:
                kname = special.get(key.lower(), key)
                cmd = ["xdotool", "key", "--clearmodifiers", kname]
            await asyncio.to_thread(
                subprocess.run, cmd, check=False, timeout=3)
            return True

        if await _xdo():
            self.active = "xdotool"
            return True
        self.active = "none"
        return False

    def dispatch(self, action: str, x: float | None = None, y: float | None = None,
                 button: str = "left", dy: int = 0) -> bool:
        """Sync entry point — for callers on OTHER threads (e.g. CEC).

        move: x/y are RELATIVE deltas. click/wheel: x/y absolute; when absent,
        use the last tracked cursor position (phone taps don't carry coords).
        Callers already on the bound loop must use adispatch() instead —
        blocking here would deadlock the loop.
        """
        x, y = self._resolve(action, x, y)
        if x is None or y is None:
            return False  # no known position yet
        if self._loop is None or self._loop.is_closed():
            return False
        fut = asyncio.run_coroutine_threadsafe(
            self._dispatch(action, x, y, button, dy), self._loop)
        try:
            return fut.result(timeout=4)
        except Exception as e:  # noqa: BLE001
            log.warning("pointer dispatch failed: %s", e)
            return False

    async def adispatch(self, action: str, x: float | None = None, y: float | None = None,
                        button: str = "left", dy: int = 0) -> bool:
        """Async entry point — for callers running ON the bound loop (WS)."""
        # connect BEFORE _resolve: the first move must start from the TRUE
        # screen center, and bounds are only known once CDP is connected.
        await self.cdp.connect()
        x, y = self._resolve(action, x, y)
        if x is None or y is None:
            return False
        try:
            return await asyncio.wait_for(
                self._dispatch(action, x, y, button, dy), timeout=4)
        except Exception as e:  # noqa: BLE001
            log.warning("pointer dispatch failed: %s", e)
            return False
