#!/usr/bin/env python3
"""Capture VM serial console for N seconds into a log file, then grep key lines."""
import os, socket, time, sys

DUR = int(sys.argv[1]) if len(sys.argv) > 1 else 90
OUT = sys.argv[2] if len(sys.argv) > 2 else "/tmp/serial-capture.log"
SOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "serial.sock")

# wait for the socket to appear (QEMU may still be starting)
s = None
for i in range(60):
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(SOCK)
        break
    except Exception:
        time.sleep(1)
if s is None:
    print("serial.sock never appeared")
    sys.exit(1)

s.settimeout(2.0)
buf = b""
end = time.time() + DUR
while time.time() < end:
    try:
        d = s.recv(65536)
        if not d:
            break
        buf += d
    except socket.timeout:
        pass
s.close()

with open(OUT, "wb") as f:
    f.write(buf)
t = buf.decode("utf-8", "replace")
print(f"captured {len(buf)} bytes -> {OUT}")

# key diagnostic lines
keys = ["cloud-init", "ds-identify", "NoCloud", "nocloud", "CIDATA", "datasource",
        "Reached target", "login:", "apt-get", "Failed", "error"]
seen = set()
for line in t.splitlines():
    for k in keys:
        if k.lower() in line.lower():
            key = (k, line.strip()[:160])
            if key not in seen:
                seen.add(key)
                print(f"[{k}] {line.strip()[:160]}")
            break
