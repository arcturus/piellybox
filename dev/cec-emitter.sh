#!/bin/sh
# cec-emitter.sh — executable stand-in for `cec-client`.
# Point PIELLYBOX_CEC_CMD at this; it tails a FIFO of key names and prints
# cec-client-format lines, so CECBackend's real parser/pump runs unchanged.
exec python3 "$(dirname "$0")/fake-cec-live.py" "${PIELLYBOX_CEC_FIFO:-/tmp/jb-cec-in}"
