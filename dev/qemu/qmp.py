#!/usr/bin/env python3
"""Minimal QMP client for our dev VM. Subcommands:
   status      -> query-status
   block       -> info block (shows CD-ROM attachment)
   shot OUT.png-> screendump to PNG (definitive ground truth of the screen)
   cmd "..."   -> run an HMP command via human-monitor-command
"""
import os, socket, json, sys

SOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qmp.sock")


class QMP:
    def __init__(self):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.connect(SOCK)
        self.s.settimeout(15)

    def _read(self):
        while True:
            d = self.s.recv(65536).decode("utf-8", "replace")
            for line in d.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                yield obj

    def _gen(self, cmd):
        self.s.sendall((json.dumps(cmd) + "\n").encode())
        for obj in self._read():
            if "return" in obj or "error" in obj:
                return obj

    def connect(self):
        # server sends an initial Greeting event; consume it, then negotiate caps
        for obj in self._read():
            if "QMP" in obj:
                break
        r = self._gen({"execute": "qmp_capabilities"})
        if "error" in r:
            raise RuntimeError(r)

    def q(self, cmd):
        return self._gen(cmd)


if __name__ == "__main__":
    sub = sys.argv[1] if len(sys.argv) > 1 else "status"
    q = QMP(); q.connect()
    if sub == "status":
        print(json.dumps(q.q({"execute": "query-status"})["return"], indent=2))
    elif sub == "block":
        print(q.q({"execute": "human-monitor-command",
                   "arguments": {"command": "info block"}})["return"])
    elif sub == "shot":
        out = sys.argv[2] if len(sys.argv) > 2 else "/tmp/qmp-shot.png"
        r = q.q({"execute": "screendump", "arguments": {"filename": out}})
        print("screendump:", r, "->", out)
    elif sub == "cmd":
        print(q.q({"execute": "human-monitor-command",
                   "arguments": {"command": sys.argv[2]}})["return"])
