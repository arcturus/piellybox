"""Setup-hotspot configuration, generated from config.yaml.

config.yaml (`setup_ap.*`, `wifi_country`) is the single source of truth for
the pairing hotspot: SSID, passphrase, address, interface, channel. Nothing
else is edited by hand — hostapd.conf and dnsmasq.conf are rendered from it
into /run/piellybox every time the hotspot starts.

Used by piellybox-hostapd.service (as root):
    apconf.py up     render both files, take the interface from NetworkManager,
                     assign the hotspot address
    apconf.py down   release the address, hand the interface back
Other:
    apconf.py print          show what would be rendered
    apconf.py get <field>    print one Config field (used by install.sh)
    apconf.py ensure-passphrase
                             give the box its own hotspot passphrase in
                             config.yaml if it has none, or still has the old
                             shared one (used by install.sh); prints what it
                             did, never the passphrase. If config.yaml could
                             not be used, only the passphrase is written into
                             it, or nothing (exit 1)
"""
from __future__ import annotations

import ipaddress
import os
import subprocess
import sys
from pathlib import Path

from config import Config, ensure_ap_passphrase

RUN_DIR = Path(os.environ.get("PIELLYBOX_RUN_DIR", "/run/piellybox"))


def _clean(name: str, value: str) -> str:
    """Config values land in config files line by line: no control chars."""
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f"{name} contains control characters")
    return value


def validate(cfg: Config) -> None:
    ssid = _clean("setup_ap.ssid", cfg.setup_ap_ssid)
    if not 1 <= len(ssid.encode()) <= 32:
        raise ValueError("setup_ap.ssid must be 1-32 bytes")
    pw = _clean("setup_ap.passphrase", cfg.setup_ap_passphrase)
    if pw and not (8 <= len(pw) <= 63 and pw.isascii()):
        raise ValueError("setup_ap.passphrase must be 8-63 ASCII characters (or empty for an open hotspot)")
    ipaddress.IPv4Address(cfg.setup_ap_ip)
    iface = _clean("setup_ap.interface", cfg.setup_ap_interface)
    if not iface or len(iface) > 15 or not all(c.isalnum() or c in "-_." for c in iface):
        raise ValueError("setup_ap.interface is not a valid interface name")
    if not 1 <= int(cfg.setup_ap_channel) <= 13:
        raise ValueError("setup_ap.channel must be 1-13 (2.4 GHz)")
    cc = cfg.wifi_country
    if cc and not (len(cc) == 2 and cc.isalpha() and cc.isascii()):
        raise ValueError("wifi_country must be a 2-letter country code")


def render_hostapd(cfg: Config) -> str:
    validate(cfg)
    lines = [
        "# GENERATED from /etc/piellybox/config.yaml by apconf.py — do not edit",
        f"interface={cfg.setup_ap_interface}",
        "driver=nl80211",
        f"ssid={cfg.setup_ap_ssid}",
        "hw_mode=g",
        f"channel={int(cfg.setup_ap_channel)}",
        "ieee80211n=1",
        "wmm_enabled=1",
        "macaddr_acl=0",
        "auth_algs=1",
    ]
    if cfg.wifi_country:
        lines.append(f"country_code={cfg.wifi_country.upper()}")
    if cfg.setup_ap_passphrase:
        lines += [
            "wpa=2",
            f"wpa_passphrase={cfg.setup_ap_passphrase}",
            "wpa_key_mgmt=WPA-PSK",
            "rsn_pairwise=CCMP",
        ]
    return "\n".join(lines) + "\n"


def _network(cfg: Config) -> ipaddress.IPv4Network:
    return ipaddress.IPv4Network(f"{cfg.setup_ap_ip}/24", strict=False)


def render_dnsmasq(cfg: Config) -> str:
    validate(cfg)
    hosts = list(_network(cfg).hosts())  # .1 … .254
    return "\n".join([
        "# GENERATED from /etc/piellybox/config.yaml by apconf.py — do not edit",
        f"interface={cfg.setup_ap_interface}",
        "bind-interfaces",
        "except-interface=lo",
        "port=0",  # DHCP only: the hotspot has no upstream to resolve against
        f"dhcp-range={hosts[49]},{hosts[149]},255.255.255.0,12h",
        f"dhcp-option=3,{cfg.setup_ap_ip}",
        "dhcp-leasefile=/run/piellybox/dnsmasq.leases",
    ]) + "\n"


def _sh(*cmd: str) -> int:
    try:
        return subprocess.run(cmd, check=False, timeout=20).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


# install.sh log lines for ensure_ap_passphrase's answers (no passphrase in
# them: the first-boot output ends up in the journal)
ENSURE_MESSAGES = {
    "kept": "setup hotspot passphrase: kept the one in config.yaml",
    "open": 'setup hotspot passphrase: none (passphrase: "" = open hotspot), left as it is',
    "generated": "setup hotspot passphrase: generated a new one for this box "
                 "(shown on the TV, and by: sudo piellybox-config show)",
    "replaced_default": "setup hotspot passphrase: config.yaml still had the old shared "
                        "default; replaced it with a new one for this box (shown on the "
                        "TV, and by: sudo piellybox-config show)",
    "unsaved": "setup hotspot passphrase: config.yaml could not be used (see the "
               "errors above) and the passphrase could not be added to it safely; "
               "left the file as it is. Fix config.yaml, then try again",
}


def up(cfg: Config) -> int:
    if cfg.ap_passphrase_source != "file":
        # normally the control app saved one when it started; if it could not,
        # save this one now, so the TV (after a restart) and hostapd agree
        # (only the passphrase is written when config.yaml could not be used)
        try:
            done = ensure_ap_passphrase(cfg)
        except OSError as e:
            print(f"piellybox apconf: could not save the hotspot passphrase: {e}",
                  file=sys.stderr)
            return 1
        if done == "unsaved":
            # a passphrase only this process knows: no phone could join
            print("piellybox apconf: " + ENSURE_MESSAGES["unsaved"], file=sys.stderr)
            return 1
    hostapd, dnsmasq = render_hostapd(cfg), render_dnsmasq(cfg)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    for name, text in (("hostapd.conf", hostapd), ("dnsmasq.conf", dnsmasq)):
        path = RUN_DIR / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:  # hostapd.conf holds the passphrase
            f.write(text)
    iface = cfg.setup_ap_interface
    # take the interface away from NetworkManager (do NOT turn the radio off)
    _sh("nmcli", "device", "set", iface, "managed", "no")
    _sh("rfkill", "unblock", "wifi")
    return _sh("ip", "addr", "replace", f"{cfg.setup_ap_ip}/24", "dev", iface)


def down(cfg: Config) -> int:
    iface = cfg.setup_ap_interface
    _sh("ip", "addr", "del", f"{cfg.setup_ap_ip}/24", "dev", iface)
    _sh("nmcli", "device", "set", iface, "managed", "yes")
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "print"
    cfg = Config.load()
    try:
        if cmd == "up":
            return up(cfg)
        if cmd == "down":
            return down(cfg)
        if cmd == "ensure-passphrase":
            done = ensure_ap_passphrase(cfg)
            if done == "unsaved":   # install.sh stops here with this message
                print("piellybox apconf: " + ENSURE_MESSAGES[done], file=sys.stderr)
                return 1
            print(ENSURE_MESSAGES[done])
            return 0
        if cmd == "get" and len(argv) > 2:
            print(getattr(cfg, argv[2]))
            return 0
        if cmd == "print":
            print(render_hostapd(cfg))
            print(render_dnsmasq(cfg))
            return 0
    except (ValueError, AttributeError, OSError) as e:
        print(f"piellybox apconf: {e}", file=sys.stderr)
        return 2
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
