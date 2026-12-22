#!/usr/bin/env python3
"""fake-cec — emit synthetic cec-client key lines so the CEC pipeline can be
tested on any Linux box (dev VM) without an HDMI-CEC TV.

It prints the CEC frames `cec-client -t p -d 8` logs for a TV remote press
(pressed + released), so the real parser handles them. Run the control app
with PIELLYBOX_CEC_CMD pointing at it (or at dev/cec-emitter.sh for a
long-running stand-in fed from a FIFO). Simplest usage:

    ./fake-cec.py up down select        # emit those keys and exit
    ./fake-cec.py --loop 1              # endless: up,down,left,right,select...
"""
from __future__ import annotations

import sys
import time

# normalized name -> CEC UI command code (mirror of input_bridge.CEC_UI_COMMANDS)
CODE = {
    "select": "00", "up": "01", "down": "02", "left": "03", "right": "04",
    "home": "09", "back": "0d", "enter": "2b", "info": "35",
    "play": "44", "stop": "45", "pause": "46",
}

def emit(name: str, pressed: bool = True) -> None:
    code = CODE.get(name, name)
    # what `cec-client -t p -d 8` logs for a TV remote press (TV = 0, us = 4):
    # User Control Pressed (0x44) + key code, then User Control Released (0x45)
    if pressed:
        print(f"TRAFFIC: [       0]\t>> 04:44:{code}", flush=True)
    print("TRAFFIC: [       0]\t>> 04:45", flush=True)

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
