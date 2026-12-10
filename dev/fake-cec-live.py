#!/usr/bin/env python3
"""fake-cec-live — long-running cec-client stand-in for the dev VM.

Reads one key name per line (up/down/left/right/select/back/home/enter) from a
named FIFO and prints exactly what `cec-client --log-level=keys` would print,
so CECBackend's real parser + pump handle it end-to-end:

    mkfifo /tmp/jb-cec-in
    # press a button (from any shell):
    echo down > /tmp/jb-cec-in

Point the app at it via dev/cec-emitter.sh (PIELLYBOX_CEC_CMD).
"""
from __future__ import annotations

import sys
import time

CODE = {
    "up": "46", "down": "47", "right": "48", "left": "49",
    "select": "4B", "enter": "8C", "back": "4A", "home": "4C", "info": "4D",
}


def emit(name: str) -> None:
    code = CODE.get(name.strip().lower())
    if not code:
        return
    print(f"[<{time.time():.1f}] CEC key pressed: 0x{code}", flush=True)


def main() -> None:
    src = sys.argv[1] if len(sys.argv) > 1 else None
    if not src:
        for line in sys.stdin:
            emit(line)
        return
    # O_RDWR on a FIFO: opens without blocking and never sees EOF, because we
    # hold the write end ourselves — each `echo key > fifo` is just one message.
    import os
    while True:
        try:
            fd = os.open(src, os.O_RDWR)
            break
        except FileNotFoundError:
            time.sleep(1)
    with os.fdopen(fd) as f:
        while True:
            line = f.readline()
            if not line:
                time.sleep(0.2)
                continue
            emit(line)


if __name__ == "__main__":
    main()
