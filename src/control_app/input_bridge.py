"""Input layer — the growth seam.

All remote input funnels through InputBridge.inject(KeyEvent). Two backends:

  CECBackend   TV remote via HDMI-CEC -> cec-client -> xdotool
  web remote   phone keys arrive on /ws-remote (app.py) and use the same sink
"""
from __future__ import annotations

import json
import subprocess
import logging
import threading
import time
import re
import shutil
from dataclasses import dataclass
from typing import Callable, Protocol

log = logging.getLogger("piellybox.input")

_CEC_RE = re.compile(r"0x([0-9a-fA-F]{2})")
# what libcec's cec-client really prints (debug log level):
#     DEBUG:   [   12345]	key pressed: up (1)
#     DEBUG:   [   12470]	key released: up (1)
_CEC_NAMED_RE = re.compile(r"key (pressed|released): ([^(]+?) \(([0-9a-fA-F]+)")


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

# libcec key names (cec-client "key pressed: <name> (<code>)") -> normalized.
# NOTE: not yet verified against a real TV remote; see hw/cec.md.
CEC_NAME_MAP: dict[str, str] = {
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "select": "select",
    "enter": "enter",
    "exit": "back",
    "return (samsung)": "back",
    "root menu": "home",
    "display information": "info",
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
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None

    # -- pure parser (unit-tested) --------------------------------------
    @staticmethod
    def parse_line(line: str) -> KeyEvent | None:
        """Parse one cec-client line into a KeyEvent, or None."""
        line = line.strip()
        named = _CEC_NAMED_RE.search(line)
        if named:
            name = CEC_NAME_MAP.get(named.group(2).strip().lower())
            if not name:
                return None
            return KeyEvent(key=name, pressed=named.group(1) == "pressed")
        # legacy "... 0x46" form (dev/fake-cec*.py)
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
        """Start the pump on its own daemon thread.

        Always a thread, never a task: reading the child's stdout blocks, and
        doing that on the server's event loop would freeze every WebSocket.
        """
        self._stopping.clear()
        self._thread = threading.Thread(
            target=self._pump, args=(inject,), daemon=True, name="cec-pump")
        self._thread.start()

    def _pump(self, inject: Callable[[KeyEvent], None]) -> None:
        # only probe for cec-client when that's actually what we're running
        if self.cec_cmd[0] == "cec-client" and not shutil.which("cec-client"):
            return  # no CEC on this box (dev mode); backend stays inert
        cmd = list(self.cec_cmd)
        # real cec-client: -d 8 = debug log level, where key presses are
        # reported; fake-cec takes no args
        if self.cec_cmd[0] == "cec-client":
            cmd += ["-d", "8"]
        backoff = 1.0
        while not self._stopping.is_set():
            started = time.monotonic()
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            except OSError as e:
                log.warning("cannot start %s: %s", cmd[0], e)
                return
            assert self._proc.stdout is not None
            for line in self._proc.stdout:
                ev = self.parse_line(line)
                if ev is not None:
                    try:
                        inject(ev)
                    except Exception:  # noqa: BLE001 — keep the pump alive
                        log.exception("key inject failed")
            if self._stopping.is_set():
                return
            # cec-client exited (TV off, adapter reset): respawn with backoff
            # so the remote doesn't stay dead until the service restarts
            backoff = 1.0 if time.monotonic() - started > 30 else min(backoff * 2, 30.0)
            log.warning("%s exited; restarting in %.0fs", cmd[0], backoff)
            self._stopping.wait(backoff)

    def stop(self) -> None:
        self._stopping.set()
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
# Web remote: /ws-remote (app.py) handles pointer + text itself; named keys
# such as {"type": "key", "key": "up", "pressed": true} are parsed here and go
# to the SAME inject sink as CEC.
# ---------------------------------------------------------------------------
def parse_remote_message(raw: str) -> KeyEvent | None:
    """Parse one web-remote WS message into a KeyEvent (keys only for now)."""
    try:
        msg = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(msg, dict) or msg.get("type") != "key":
        return None  # pointer events are handled by pointer.py
    key = msg.get("key")
    if not key:
        return None
    return KeyEvent(key=key, pressed=bool(msg.get("pressed", True)))
