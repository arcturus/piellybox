#!/usr/bin/env python3
"""Image-build helpers (no third-party modules: runs on the build box).

  preseed.py config <example.yaml> <out.yaml>   example + env overrides
  preseed.py wifi   <out.nmconnection>          NetworkManager keyfile

Environment: JELLYFIN_URL JELLYFIN_ADDRESS HOME_NODE TS_AUTHKEY WIFI_COUNTRY WIFI_SSID WIFI_PASSWORD
"""
import json
import os
import re
import sys

q = json.dumps  # a JSON string is a valid YAML double-quoted scalar


def _oneline(name: str) -> str:
    v = os.environ.get(name, "")
    if "\n" in v or "\r" in v:
        sys.exit(f"{name} must not contain newlines")
    return v


def render_config(example: str) -> str:
    s = example

    def setkey(pattern: str, value: str) -> None:
        nonlocal s
        s, n = re.subn(pattern, lambda m: m.group(1) + q(value), s, count=1, flags=re.M)
        if n != 1:
            sys.exit(f"config.example.yaml changed shape: no match for {pattern}")

    if _oneline("JELLYFIN_URL"):
        setkey(r"^(jellyfin_url: ).*$", _oneline("JELLYFIN_URL").rstrip("/"))
    if _oneline("JELLYFIN_ADDRESS"):
        import ipaddress
        addr = _oneline("JELLYFIN_ADDRESS").strip()
        try:
            ipaddress.ip_address(addr)
        except ValueError:
            sys.exit(f"JELLYFIN_ADDRESS must be an IP address, got {addr!r}")
        setkey(r"^(jellyfin_address: ).*$", addr)
    if _oneline("HOME_NODE"):
        setkey(r"^(  home_node: ).*$", _oneline("HOME_NODE"))
    if _oneline("TS_AUTHKEY"):
        setkey(r"^(  auth_key: ).*$", _oneline("TS_AUTHKEY"))
    if _oneline("WIFI_COUNTRY"):
        setkey(r"^(wifi_country: ).*$", _oneline("WIFI_COUNTRY").upper())
    if _oneline("WIFI_SSID"):
        net = 'known_networks:\n  %s:\n    password: %s\n    last_used: ""\n' % (
            q(_oneline("WIFI_SSID")), q(_oneline("WIFI_PASSWORD")))
        s, n = re.subn(r"^known_networks: \{\}\n", lambda m: net, s, count=1, flags=re.M)
        if n != 1:
            sys.exit("config.example.yaml changed shape: no empty known_networks")
    return s


def render_nm_keyfile() -> str:
    ssid, pw = _oneline("WIFI_SSID"), _oneline("WIFI_PASSWORD")
    if not ssid:
        sys.exit("WIFI_SSID is empty")
    lines = ["[connection]", f"id={ssid}", "type=wifi", "",
             "[wifi]", "mode=infrastructure", f"ssid={ssid}"]
    if pw:
        lines += ["", "[wifi-security]", "key-mgmt=wpa-psk", f"psk={pw}"]
    lines += ["", "[ipv4]", "method=auto", "", "[ipv6]", "method=auto", ""]
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "config":
        out = render_config(open(sys.argv[2]).read())
        open(sys.argv[3], "w").write(out)
    elif len(sys.argv) == 3 and sys.argv[1] == "wifi":
        open(sys.argv[2], "w").write(render_nm_keyfile())
    else:
        sys.exit(__doc__)
