#!/usr/bin/env python3
"""Robustly grab one frame from QEMU's built-in VNC (:0) as PPM.

Handles: no-auth (type 0) AND empty-password VNC auth (type 1).
Retries a few times because QEMU's built-in VNC is single-client and a
stale/half-open connection can wedge the next handshake.
Usage: vnc_grab.py out.ppm [host] [port]
"""
import socket, struct, sys, time, hashlib

HOST = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
PORT = int(sys.argv[3]) if len(sys.argv) > 3 else 5900
OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/vnc-raw.ppm"


def rd(s, n):
    b = b""
    while len(b) < n:
        d = s.recv(n - len(b))
        if not d:
            raise EOFError
        b += d
    return b


def attempt():
    s = socket.create_connection((HOST, PORT), timeout=8)
    try:
        ver = rd(s, 12)
        s.sendall(ver)                       # echo full 12-byte version line
        n = rd(s, 1)[0]
        types = list(rd(s, n))
        if 0 in types:
            s.sendall(b"\x00")               # no auth
            fail = rd(s, 4)
        else:
            s.sendall(bytes([types[0]]))      # pick offered type (usually 1)
            if types[0] == 1:                 # VNC auth, empty password
                chal = rd(s, 16)
                s.sendall(hashlib.sha1(chal + b"\x00" * 16).digest())
            fail = rd(s, 4)
        if fail[0] != 0:
            raise RuntimeError(f"auth failed: {fail.hex()}")

        # ServerInit
        w, h = struct.unpack(">HH", rd(s, 4))
        bpp = rd(s, 1)[0]; depth = rd(s, 1)[0]
        rd(s, 2)   # big-end + true-colour flags
        rd(s, 6)   # 3x u16 maxes
        rd(s, 3)   # 3x u8 shifts
        rd(s, 4)   # u32 max palette size
        ln = struct.unpack(">I", rd(s, 4))[0]
        name = rd(s, ln).decode("utf-8", "replace")

        s.sendall(struct.pack(">BxxHHH", 3, 0, 0, w, h))  # FramebufferUpdateRequest
        msg = rd(s, 1)[0]
        nlen = struct.unpack(">H", rd(s, 2))[0]
        if nlen:
            rd(s, nlen)
        x = y = rw = rh = enc = 0
        data = b""
        while True:
            x, y = struct.unpack(">HH", rd(s, 4))
            rw, rh = struct.unpack(">HH", rd(s, 4))
            enc = struct.unpack(">i", rd(s, 4))[0]
            if msg == 0 and enc == 0:
                data = rd(s, rw * rh * 3)
                break
            # skip non-raw rects (rare on stdvga)
            if len(data) > 10_000_000:
                break
        rows = []
        for row in range(rh):
            px = bytearray()
            for i in range(rw):
                o = (row * rw + i) * 3
                b, g, r = data[o], data[o + 1], data[o + 2]
                px += bytes((r, g, b))
            rows.append(bytes(px))
        with open(OUT, "wb") as f:
            f.write(f"P6\n{rw} {rh}\n255\n".encode())
            f.write(b"".join(rows))
        return w, h, name
    finally:
        s.close()


last = None
for i in range(4):
    try:
        w, h, name = attempt()
        print(f"OK desktop={name!r} screen={w}x{h} -> {OUT}", file=sys.stderr)
        sys.exit(0)
    except Exception as e:
        last = e
        time.sleep(1.5)
print(f"FAILED after retries: {last}", file=sys.stderr)
sys.exit(2)
