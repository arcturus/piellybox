#!/usr/bin/env python3
"""fake-cec-live — long-running cec-client stand-in for the dev VM.

Reads one key name per line (up/down/left/right/select/back/home/enter) from a
named FIFO and prints the CEC frames `cec-client -t p -d 8` would log,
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
    "select": "00", "up": "01", "down": "02", "left": "03", "right": "04",
    "home": "09", "back": "0d", "enter": "2b", "info": "35",
    "play": "44", "stop": "45", "pause": "46",
}


def emit(name: str) -> None:
    code = CODE.get(name.strip().lower())
    if not code:
        return
    # what `cec-client -t p -d 8` logs for a TV remote press (TV = 0, us = 4)
    ms = int(time.monotonic() * 1000)
    print(f"TRAFFIC: [{ms:>8}]\t>> 04:44:{code}", flush=True)
    print(f"TRAFFIC: [{ms + 150:>8}]\t>> 04:45", flush=True)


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
