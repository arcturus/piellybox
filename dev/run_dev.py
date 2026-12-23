#!/usr/bin/env python3
"""Dev runner — boots the control app with hardware shims + fake-CEC pipeline,
so the ENTIRE UI flow (splash -> picker -> connecting -> status -> ready) is
drivable on a box without WiFi/Tailscale/CEC.

    PIELLYBOX_CONFIG_DIR=... python3 dev/run_dev.py   # uvicorn on :8080

Env knobs:
  PIELLYBOX_FAKE_WIFI=1 / PIELLYBOX_FAKE_TAILSCALE=1   (on by default here)
  FAKE_WIFI_CONNECT_S, FAKE_TS_UP_S, FAKE_HOME_ONLINE_S  (timings)
  PIELLYBOX_FAKE_PORTAL  SSIDs behind a simulated captive portal (default
                         "Hotel_Guest"; "" = none). Sign-in page: /dev/portal
  PIELLYBOX_CEC_CMD      -> path to the fake cec-client (see dev/cec-emitter.sh)
  PIELLYBOX_FAKE_LAN_IP  address the app reports as its own (phone-remote
                         URL on the TV); unset = the real one
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src" / "control_app"))

# writable config dir for the dev box (never touch /etc/piellybox)
os.environ.setdefault("PIELLYBOX_CONFIG_DIR", str(Path.home() / ".piellybox-dev"))
os.environ.setdefault("PIELLYBOX_FAKE_WIFI", "1")
os.environ.setdefault("PIELLYBOX_FAKE_TAILSCALE", "1")
os.environ.setdefault("PIELLYBOX_FAKE_PORTAL", "Hotel_Guest")

# unique CEC FIFO per instance — stale emitters from earlier runs would share
# a fixed path and the kernel distributes FIFO writes among open readers, so
# keypresses could be swallowed by dead instances. The live path is published
# for drivers (dev/cec-emitter.sh reads PIELLYBOX_CEC_FIFO).
import tempfile
_fifo = os.path.join(tempfile.gettempdir(), f"jb-cec-in-{os.getpid()}")
try:
    os.mkfifo(_fifo)
except FileExistsError:
    pass
os.environ.setdefault("PIELLYBOX_CEC_FIFO", _fifo)
Path("/tmp/jb-cec-fifo-path").write_text(_fifo + "\n")

import shim  # noqa: E402

shim.install()

import app as app_module  # noqa: E402  (must come AFTER shim.install())
from app import app  # noqa: E402

shim.install_app(app_module)

sys.path.insert(0, str(ROOT / "dev"))
import fake_portal  # noqa: E402

fake_portal.mount(app)


if __name__ == "__main__":
    import uvicorn

    # proxy_headers=False, as in piellybox-control.service
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PIELLYBOX_PORT", "8080")),
                proxy_headers=False)
