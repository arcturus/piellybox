"""Input layer — the growth seam.

All remote input funnels through InputBridge.inject(KeyEvent). Two backends:

  CECBackend        (v1) TV remote via HDMI-CEC -> cecctl -> uinput/xdotool
  WebRemoteBackend  (later) WebSocket pushes mouse/keyboard; same inject path

Adding the web-remote "project" later = implement WebRemoteBackend + one WS
route. Nothing else changes — that's the point of this seam.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import re
import shutil
from dataclasses import dataclass
from typing import Callable, Protocol

_CEC_RE = re.compile(r"0x([0-9a-fA-F]{2})")


@dataclass
class KeyEvent:
    key: str          # normalized name: up/down/left/right/select/back/home/enter...
    pressed: bool = True
    repeat: int = 1


# CEC key codes (0x40 block) -> normalized names. This is the TV-remote map.
CEC_KEY_MAP: dict[int, str] = {
    0x46: "up",
    0x47: "down",
    0x48: "right",
    0x49: "left",
    0x4A: "back",     # back/home on most remotes
    0x4B: "select",   # enter/OK
    0x4C: "home",
    0x4D: "info",
    0x8C: "enter",
}

# normalized name -> xdotool keyname (what Chromium actually receives)
XDO_KEY_MAP: dict[str, str] = {
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "select": "Return",
    "enter": "Return",
    "back": "Escape",
    "home": "Home",
    "info": "F1",
}


class InputBackend(Protocol):
    name: str

    def start(self, inject: Callable[[KeyEvent], None]) -> None: ...
    def stop(self) -> None: ...


class CECBackend:
    """Listens to cecctl output and maps CEC key codes to KeyEvents.

    Real hardware path (on the Pi):
      1. enable HDMI-CEC in /boot/firmware/config.txt (cec_enable=1,
         dtoverlay=disable-bt; hdmi_blanking=2) — see hw/cec.md
      2. `cec-client` (or cecctl monitor) emits lines like:
             [<0.0>] CEC key pressed: 0x46
      3. we map the code and inject via xdotool (X11) or uinput (Wayland).

    Here it shells out to `cec-client --log-level=keys -p` and reads lines, so
    tests can feed synthetic lines through the same parser.
    """

    name = "cec"

    def __init__(self, cec_cmd=None):
        # cec_cmd defaults to the real cec-client; override for tests/fake-cec.
        import os

        self.cec_cmd = tuple(cec_cmd) if cec_cmd else (
            os.environ.get("PIELLYBOX_CEC_CMD", "cec-client"),
        )
        self._proc: subprocess.Popen | None = None
        self._task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None

    # -- pure parser (unit-tested) --------------------------------------
    @staticmethod
    def parse_line(line: str) -> KeyEvent | None:
        """Parse one cec-client line into a KeyEvent, or None."""
        line = line.strip()
        m = _CEC_RE.search(line)
        if not m:
            return None
        code = int(m.group(1), 16)
        name = CEC_KEY_MAP.get(code)
        if not name:
            return None
        pressed = "pressed" in line and "released" not in line
        return KeyEvent(key=name, pressed=pressed)

    # -- lifecycle -------------------------------------------------------
    def start(self, inject: Callable[[KeyEvent], None]) -> None:
        """Start the pump. Safe to call from sync or async context."""
        try:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self._pump(inject))
        except RuntimeError:
            # sync caller: run the pump on its own event loop in a thread

            def _run():
                asyncio.run(self._pump(inject))

            self._thread = threading.Thread(target=_run, daemon=True)
            self._thread.start()

    async def _pump(self, inject: Callable[[KeyEvent], None]) -> None:
        # only probe for cec-client when that's actually what we're running
        if self.cec_cmd[0] == "cec-client" and not shutil.which("cec-client"):
            return  # no CEC on this box (dev mode); backend stays inert
        try:
            cmd = list(self.cec_cmd)
            # real cec-client needs these flags; fake-cec takes no args
            if self.cec_cmd[0] == "cec-client":
                cmd += ["--log-level=keys", "-p"]
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError:
            return
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            ev = self.parse_line(line)
            if ev is not None:
                inject(ev)

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._proc:
            # terminate, then reap — an orphaned emitter holds its FIFO and
            # swallows keypresses meant for later instances
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except Exception:
                self._proc.kill()
            self._proc = None
        if self._thread:
            self._thread.join(timeout=2)


# xdotool injection (X11). On Wayland this would be a uinput write instead.
def inject_xdotool(ev: KeyEvent) -> None:
    key = XDO_KEY_MAP.get(ev.key, ev.key)
    if not ev.pressed:
        return
    try:
        subprocess.run(
            ["xdotool", "key", "--clearmodifiers", key],
            check=False,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class InputBridge:
    """Holds the active backend and the inject sink."""

    def __init__(self, sink: Callable[[KeyEvent], None] = inject_xdotool):
        self.sink = sink
        self.backend: InputBackend | None = None

    def set_backend(self, backend: InputBackend) -> None:
        if self.backend:
            self.backend.stop()
        self.backend = backend
        backend.start(self.sink)


# ---------------------------------------------------------------------------
# WebRemote seam (the "second project"). Reserved now, implemented later.
# A WS client connects to /remote and sends JSON like:
#   {"type": "key",   "key": "up",     "pressed": true}
#   {"type": "mouse", "x": 120, "y": 340, "button": "left", "down": true}
# The future WebRemoteBackend parses these and calls the SAME inject sink.
# ---------------------------------------------------------------------------
def parse_remote_message(raw: str) -> KeyEvent | None:
    """Parse one web-remote WS message into a KeyEvent (keys only for now)."""
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if msg.get("type") != "key":
        return None  # mouse events handled by the future backend
    key = msg.get("key")
    if not key:
        return None
    return KeyEvent(key=key, pressed=bool(msg.get("pressed", True)))
