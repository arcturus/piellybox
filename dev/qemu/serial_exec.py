#!/usr/bin/env python3
"""Run a command on the guest's muxed serial console and print its output.

The dev VM boots with `-serial unix:serial.sock,...,mux=on`, so this script is
the reliable text channel into the guest (VNC/vision are flaky). It connects to
the socket, wakes the login/prompt, sends one command, and reads until the shell
prompt returns (or timeout).

Usage:
  python3 serial_exec.py "uptime"                 # run as whoever is logged in
  python3 serial_exec.py "id ubuntu" --login root --password 'secret'
                                                  # log in first (root) then run

The password is passed on the command line only for this local dev VM; it is never
printed. For a fresh boot that dropped into the Debian first-boot wizard, drive the
wizard manually (timezone -> root password -> reboot) before using this helper.
"""
import argparse, socket, sys, time

PROMPT = "root@piellybox-dev"  # shell prompt marker we wait for after a command


def connect():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(__file__.rsplit("/", 1)[0] + "/serial.sock")
    s.settimeout(3)
    return s


def read(s, secs):
    buf = b""
    end = time.time() + secs
    while time.time() < end:
        try:
            d = s.recv(65536)
            if not d:
                break
            buf += d
        except socket.timeout:
            pass
    return buf.decode("utf-8", "replace")


def wait_prompt(s, timeout=10):
    """Drain until the shell prompt appears (or timeout)."""
    end = time.time() + timeout
    seen = ""
    while time.time() < end:
        chunk = read(s, 2)
        seen += chunk
        if PROMPT in seen:
            return seen
    return seen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", help="shell command to run in the guest")
    ap.add_argument("--login", default=None, help="username to log in as first")
    ap.add_argument("--password", default="", help="password for --login (not printed)")
    ap.add_argument("--timeout", type=float, default=20.0, help="secs to wait for prompt")
    a = ap.parse_args()

    s = connect()
    # drop any stale replayed buffer
    read(s, 1.0)

    if a.login:
        # wake the login prompt
        s.sendall(b"\r"); time.sleep(0.5); read(s, 1.0)
        s.sendall(a.login.encode() + b"\r"); time.sleep(0.8); read(s, 1.0)
        if a.password:
            s.sendall(a.password.encode() + b"\r"); time.sleep(1.2)
        wait_prompt(s, timeout=8)

    # clean prompt before the real command
    s.sendall(b"\r"); time.sleep(0.4); read(s, 0.6)
    out = ""
    s.sendall(a.command.encode() + b"\r")
    end = time.time() + a.timeout
    while time.time() < end:
        chunk = read(s, 2)
        if not chunk:
            continue
        out += chunk
        # command done when the prompt reappears AFTER we've seen some output
        if PROMPT in out and len(out) > len(PROMPT) + 5:
            # one more short read to let trailing bytes settle
            tail = read(s, 1.0)
            out += tail
            break
    s.close()
    sys.stdout.write(out)


if __name__ == "__main__":
    main()
