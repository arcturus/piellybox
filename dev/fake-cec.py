#!/usr/bin/env python3
"""fake-cec — emit synthetic cec-client key lines so the CEC pipeline can be
tested on any Linux box (dev VM) without an HDMI-CEC TV.

It prints exactly what `cec-client --log-level=keys` would print, one line per
simulated remote press. Point CECBackend at it:

    # in a shell inside the VM:
    python3 dev/fake-cec.py | cec-client --log-level=keys -p   # not needed; instead:

The real test: run the control app with CEC_CMD overridden to this script, then
drive it from another terminal. Simplest usage:

    ./fake-cec.py up down select        # emit those keys and exit
    ./fake-cec.py --loop 1              # endless: up,down,left,right,select...
"""
from __future__ import annotations

import sys
import time

# normalized name -> CEC code (mirror of input_bridge.CEC_KEY_MAP)
CODE = {
    "up": "46", "down": "47", "right": "48", "left": "49",
    "select": "4B", "enter": "8C", "back": "4A", "home": "4C", "info": "4D",
}

def emit(name: str, pressed: bool = True) -> None:
    code = CODE.get(name, name)
    verb = "pressed" if pressed else "released"
    # match the cec-client line format CECBackend.parse_line() expects
    print(f"[<0.0>] CEC key {verb}: 0x{code}", flush=True)

def main() -> None:
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return
    if args[0] == "--loop":
        seq = ["up", "down", "left", "right", "select"]
        i = 0
        try:
            while True:
                emit(seq[i % len(seq)])
                time.sleep(1.0)
                i += 1
        except KeyboardInterrupt:
            return
    for a in args:
        emit(a)

if __name__ == "__main__":
    main()
