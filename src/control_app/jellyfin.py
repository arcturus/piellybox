"""Reaching Jellyfin, optionally at a pinned address.

`jellyfin_address` (config.yaml) is an optional IP address for the host in
`jellyfin_url`, used instead of a DNS lookup. It is for a name the box cannot
resolve on the road, e.g. a tailnet whose split DNS sends the name to a
LAN-only DNS server. The URL itself is unchanged, so HTTPS still checks the
certificate against the real host name (SNI and Host header included).

Two consumers, one rule:
  reachable()           the control app's /health check
  host_resolver_rule()  Chromium's --host-resolver-rules for the kiosk
                        (`python jellyfin.py chromium-rule`, read by
                        scripts/kiosk-session.sh at start)
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import sys
import urllib.parse
import urllib.request


def valid_address(address: str) -> bool:
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return False
    return True


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._address = address

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        # certificate checked against the URL's host, not the pinned address
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def reachable(url: str, address: str = "", timeout: float = 3.0) -> bool:
    """Does `<url>/health` answer? With `address`, connect there instead of
    resolving the URL's host."""
    health = url.rstrip("/") + "/health"
    try:
        if not address:
            # GET, not HEAD: not every reverse proxy in front of it answers HEAD
            req = urllib.request.Request(health, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return 200 <= r.status < 400
        u = urllib.parse.urlsplit(health)
        https = u.scheme == "https"
        cls = _PinnedHTTPS if https else _PinnedHTTP
        conn = cls(u.hostname or "", u.port or (443 if https else 80), address, timeout)
        try:
            conn.request("GET", u.path or "/health")
            return 200 <= conn.getresponse().status < 400
        finally:
            conn.close()
    except Exception:
        return False


def host_resolver_rule(url: str, address: str) -> str:
    """Chromium --host-resolver-rules value mapping the URL's host to
    `address`, or "" when there is nothing (valid) to pin."""
    host = urllib.parse.urlsplit(url).hostname
    if not (host and address and valid_address(address)):
        return ""
    if ":" in address:  # IPv6 literal
        address = f"[{address}]"
    return f"MAP {host} {address}"


if __name__ == "__main__":
    if sys.argv[1:] != ["chromium-rule"]:
        sys.exit("usage: jellyfin.py chromium-rule")
    from config import Config

    c = Config.load()
    print(host_resolver_rule(c.jellyfin_url, c.jellyfin_address))
