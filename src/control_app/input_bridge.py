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

# What the box sees from `cec-client -d 8` (log level 8 = TRAFFIC only): raw
# CEC frames, e.g. from a real TV (captured on hardware, see hw/cec.md):
#     TRAFFIC: [   27457]	>> 04:44:01      TV (0) -> us (4): key pressed, Up
#     TRAFFIC: [   27732]	>> 04:45         key released
# ">>" = received; byte 1 = source/destination nibbles; byte 2 = opcode
# (0x44 User Control Pressed, 0x45 User Control Released); byte 3 = the key's
# UI command code (CEC spec table, CEC_UI_COMMANDS below).
_CEC_FRAME_RE = re.compile(
    r">>\s+([0-9a-fA-F]{2}):(44|45)(?::([0-9a-fA-F]{2}))?", re.IGNORECASE)
# The same presses as libcec's own DEBUG lines (log level 16, not what the box
# runs with; still accepted):
#     DEBUG:   [   12345]	key pressed: up (1)
_CEC_NAMED_RE = re.compile(r"key (pressed|released): ([^(]+?) \(([0-9a-fA-F]+)")


@dataclass
class KeyEvent:
    key: str          # normalized name: up/down/left/right/select/back/home/enter...
    pressed: bool = True
    repeat: int = 1


# CEC UI command codes (HDMI-CEC spec, "User Control Pressed" operand) ->
# normalized names. Which of these a TV actually forwards varies by brand;
# the arrow and select frames are captured from a real TV (hw/cec.md).
CEC_UI_COMMANDS: dict[int, str] = {
    0x00: "select",
    0x01: "up",
    0x02: "down",
    0x03: "left",
    0x04: "right",
    0x09: "home",        # Root Menu
    0x0D: "back",        # Exit
    0x2B: "enter",
    0x35: "info",        # Display Information
    0x44: "play",
    0x45: "stop",
    0x46: "pause",
    0x48: "rewind",
    0x49: "fastforward",
    0x4B: "next",        # Forward
    0x4C: "previous",    # Backward
    0x61: "playpause",   # Pause-Play Function
    # colour keys (spec: F1 Blue, F2 Red, F3 Green, F4 Yellow): never typed
    # into the page, only usable as the return-to-PiellyBox key (kiosk.return_key)
    0x71: "blue",
    0x72: "red",
    0x73: "green",
    0x74: "yellow",
    0x91: "back",        # Samsung "Return" (vendor code, libcec: "return (samsung)")
    **{0x20 + d: str(d) for d in range(10)},   # number keys 0-9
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
    "play": "play",
    "pause": "pause",
    "stop": "stop",
    "rewind": "rewind",
    "fast forward": "fastforward",
    "f1 (blue)": "blue",
    "f2 (red)": "red",
    "f3 (green)": "green",
    "f4 (yellow)": "yellow",
}

# Keys the app may use for itself but that have no keystroke in Chromium:
# never handed to xdotool (an unknown keysym would only log an error).
# "back_long" is the long press of Back (LongPress below).
NOT_TYPED = frozenset({"red", "green", "yellow", "blue", "back_long"})

# kiosk.return_key values (config.yaml): which remote key brings the PiellyBox
# screens back from Jellyfin. "home" = Root Menu (0x09); "back_long" = Back
# held for LONG_PRESS_S; the colour keys for TVs that keep both to themselves.
RETURN_KEYS = ("home", "back_long", "red", "green", "yellow", "blue")
# how long Back must be held to count as "back_long"
LONG_PRESS_S = 1.0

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
    # media keys: Chromium hands them to the page / Media Session (Jellyfin)
    "play": "XF86AudioPlay",
    "pause": "XF86AudioPause",
    "playpause": "XF86AudioPlay",
    "stop": "XF86AudioStop",
    "rewind": "XF86AudioRewind",
    "fastforward": "XF86AudioForward",
    "next": "XF86AudioNext",
    "previous": "XF86AudioPrev",
}


class InputBackend(Protocol):
    name: str

    def start(self, inject: Callable[[KeyEvent], None]) -> None: ...
    def stop(self) -> None: ...


class CECBackend:
    """Runs cec-client and maps the key frames it logs to KeyEvents.

    HDMI-CEC must be enabled first (see hw/cec.md). cec-client runs as a
    playback device named "PiellyBox" at log level 8 (TRAFFIC), and
    parse_line() turns the received User Control Pressed/Released frames into
    KeyEvents (CEC_UI_COMMANDS); the sink injects the key via xdotool (X11).
    Tests and dev/fake-cec*.py feed the same frame format through the parser.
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
        """Parse one cec-client line into a KeyEvent, or None.

        A released frame carries no key code: it is returned as key "" with
        pressed=False (the sink ignores releases; a press is a full tap).
        """
        line = line.strip()
        frame = _CEC_FRAME_RE.search(line)
        if frame:
            if frame.group(2) == "45":
                return KeyEvent(key="", pressed=False)
            if frame.group(3) is None:
                return None
            name = CEC_UI_COMMANDS.get(int(frame.group(3), 16))
            return KeyEvent(key=name, pressed=True) if name else None
        named = _CEC_NAMED_RE.search(line)
        if named:
            name = CEC_NAME_MAP.get(named.group(2).strip().lower())
            if not name:
                return None
            return KeyEvent(key=name, pressed=named.group(1) == "pressed")
        return None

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
        # real cec-client: register as a playback device (TVs forward remote
        # keys to those; libcec's default type is "recording device") with a
        # readable name for the TV's device list, and log level 8 = TRAFFIC,
        # where the key frames are (the "key pressed: …" text is DEBUG = 16).
        # fake-cec takes no args.
        real = self.cec_cmd[0] == "cec-client"
        if real:
            cmd += ["-t", "p", "-o", "PiellyBox", "-d", "8"]
        backoff = 1.0
        while not self._stopping.is_set():
            started = time.monotonic()
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    # a pipe we keep open: cec-client takes commands on stdin
                    stdin=subprocess.PIPE if real else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
            except OSError as e:
                log.warning("cannot start %s: %s", cmd[0], e)
                return
            if real:
                # Announce ourselves as the active source. TVs only forward
                # remote keys to the active source, and registering (at boot,
                # or after cec-client restarts) does not make us one — on a
                # real TV the keys stopped after a reboot until the input was
                # switched away and back. Side effect: the TV switches to the
                # box's input when it starts. cec-client reads this once it is
                # connected ("waiting for input").
                self.send("as")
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

    def send(self, command: str) -> bool:
        """Send one cec-client console command (e.g. "as"). False when
        cec-client is not running or not ours to talk to."""
        proc = self._proc
        if proc is None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(command + "\n")
            proc.stdin.flush()
            return True
        except (OSError, ValueError):   # exited / pipe closed
            return False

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


# xdotool injection (X11 only).
def inject_xdotool(ev: KeyEvent) -> None:
    key = XDO_KEY_MAP.get(ev.key, ev.key)
    if not ev.pressed or not ev.key or ev.key in NOT_TYPED:
        return
    try:
        subprocess.run(
            ["xdotool", "key", "--clearmodifiers", key],
            check=False,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class LongPress:
    """Tells a short press of one key from a long one, from CEC frames.

    Only used when kiosk.return_key is "back_long". A CEC press of `key`
    (User Control Pressed, 0x44) is held back until its release (0x45, which
    carries no key code, or libcec's named "key released: <key>" line):
    released within `hold` seconds it goes on as the
    plain key, held longer it goes on as `<key>_long`. TVs that repeat the
    pressed frame while the key is down end it early: a repeat past `hold`
    fires the long press at once and the release is swallowed. Any other key
    pressed meanwhile first sends the held key as a short press (a release
    went missing). Every other key passes straight through.

    Pure apart from `clock` (injectable for tests); not thread-safe, but the
    CEC pump is a single thread.
    """

    def __init__(self, key: str, out: Callable[[KeyEvent], None],
                 hold: float = LONG_PRESS_S,
                 clock: Callable[[], float] = time.monotonic):
        self.key = key
        self.out = out
        self.hold = hold
        self.clock = clock
        self._down: float | None = None   # when the held key went down
        self._fired = False               # long press already sent

    def __call__(self, ev: KeyEvent) -> None:
        now = self.clock()
        if ev.key == self.key and ev.pressed:
            if self._down is None:
                self._down, self._fired = now, False
            elif not self._fired and now - self._down >= self.hold:
                self._fired = True        # repeated frame past the threshold
                self.out(KeyEvent(self.key + "_long"))
            return
        if not ev.pressed and ev.key in ("", self.key):
            # a release: the raw frame (0x45) carries no key code, libcec's
            # named log line ("key released: back") does; ends the held key
            if self._down is None:
                self.out(ev)
                return
            held, fired = now - self._down, self._fired
            self._down, self._fired = None, False
            if not fired:
                self.out(KeyEvent(self.key + "_long" if held >= self.hold else self.key))
            return
        if self._down is not None and ev.pressed:
            # another key while ours is "down": its release never came
            if not self._fired:
                self.out(KeyEvent(self.key))
            self._down, self._fired = None, False
        self.out(ev)


class InputBridge:
    """Holds the active backend and the inject sink.

    long_key: tell short and long presses of this key apart (LongPress) before
    the sink sees them; None = every key goes to the sink as it arrives.
    """

    def __init__(self, sink: Callable[[KeyEvent], None] = inject_xdotool,
                 long_key: str | None = None):
        self.sink = sink
        self.long_key = long_key
        self.backend: InputBackend | None = None

    def set_backend(self, backend: InputBackend) -> None:
        if self.backend:
            self.backend.stop()
        self.backend = backend
        # the sink is looked up per key, so tests can swap bridge.sink later
        feed: Callable[[KeyEvent], None] = lambda ev: self.sink(ev)
        if self.long_key:
            feed = LongPress(self.long_key, feed)
        backend.start(feed)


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
