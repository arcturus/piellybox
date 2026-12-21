"""PiellyBox control app — platform-agnostic core.

Modules:
  config.py        load/save /etc/piellybox/config.yaml (or dev path)
  wifi.py          WifiManager over nmcli + hostapd AP mode
  apconf.py        renders hostapd/dnsmasq config for the setup hotspot
  tailscale.py     TailscaleManager over the tailscale CLI
  state.py         StateMachine + background poller
  input_bridge.py  InputBackend protocol, CEC mapping, WebRemote stub seam
  app.py           FastAPI: WebSocket status, /pair phone page, kiosk SPA

Run (dev, any Linux box):  python dev/run_dev.py   (fake WiFi/Tailscale, :8080)
On the Pi piellybox-control.service runs it and piellybox-kiosk.service points
Chromium --kiosk at it.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("PIELLYBOX_CONFIG_DIR", "/etc/piellybox"))
CONFIG_PATH = CONFIG_DIR / "config.yaml"

log = logging.getLogger("piellybox.config")


@dataclass
class KnownNetwork:
    ssid: str
    password: str
    last_used: str = ""


@dataclass
class Config:
    device_name: str = "piellybox"
    jellyfin_url: str = "http://jellyfin.home.ts.net:8096"
    # optional IP address for jellyfin_url's host, used instead of DNS (see
    # jellyfin.py). Empty = resolve the name normally.
    jellyfin_address: str = ""
    home_node: str = "jellyfin"  # MagicDNS name of the Jellyfin node in the tailnet
    ts_auth_key: str = ""
    ts_hostname: str = "piellybox"
    setup_ap_ssid: str = "PiellyBox-Setup"
    setup_ap_ip: str = "192.168.4.1"
    # setup_ap.* is the single source of truth for the pairing hotspot: the TV
    # shows these values and apconf.py renders hostapd/dnsmasq from them.
    setup_ap_passphrase: str = "piellyboxsetup"  # empty = open hotspot
    setup_ap_interface: str = "wlan0"
    setup_ap_channel: int = 6
    wifi_country: str = "US"  # regulatory domain (client + hotspot)
    # plain-HTTP URL that answers 204; anything else means a captive portal.
    # Empty = no captive-portal detection.
    portal_probe_url: str = "http://connectivitycheck.gstatic.com/generate_204"
    known_networks: dict[str, KnownNetwork] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Config":
        import yaml

        if not CONFIG_PATH.exists():
            return cls()
        try:
            raw = yaml.safe_load(CONFIG_PATH.read_text()) or {}
            if not isinstance(raw, dict):
                raise ValueError("top level is not a mapping")
        except (yaml.YAMLError, ValueError) as e:
            # e.g. power pulled mid-write on an older build. Don't crash-loop
            # the appliance: keep the bad file for inspection, boot on defaults.
            bad = CONFIG_PATH.with_suffix(".yaml.corrupt")
            log.error("config %s is malformed (%s); moved to %s, using defaults",
                      CONFIG_PATH, e, bad)
            try:
                os.replace(CONFIG_PATH, bad)
            except OSError:
                pass
            return cls()
        nets = {
            str(k): KnownNetwork(
                str(k),
                str((v or {}).get("password") or ""),
                str((v or {}).get("last_used") or ""),
            )
            for k, v in (raw.get("known_networks") or {}).items()
        }
        ts = raw.get("tailscale") or {}
        ap = raw.get("setup_ap") or {}
        return cls(
            device_name=raw.get("device_name", "piellybox"),
            jellyfin_url=raw.get("jellyfin_url", cls().jellyfin_url),
            jellyfin_address=str(raw.get("jellyfin_address") or "").strip(),
            home_node=ts.get("home_node", cls().home_node),
            ts_auth_key=ts.get("auth_key", ""),
            ts_hostname=ts.get("hostname", "piellybox"),
            setup_ap_ssid=ap.get("ssid", "PiellyBox-Setup"),
            setup_ap_ip=ap.get("ip", "192.168.4.1"),
            setup_ap_passphrase=str(ap.get("passphrase", cls().setup_ap_passphrase) or ""),
            setup_ap_interface=str(ap.get("interface") or "wlan0"),
            setup_ap_channel=int(ap.get("channel") or 6),
            # key absent -> default; explicitly empty -> leave the regdomain alone
            wifi_country=str(raw.get("wifi_country", cls().wifi_country) or "").upper(),
            # key absent -> default; explicitly empty -> detection off
            portal_probe_url=str(raw.get("portal_probe_url", cls().portal_probe_url) or ""),
            known_networks=nets,
        )

    def save(self) -> None:
        import yaml

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "device_name": self.device_name,
            "jellyfin_url": self.jellyfin_url,
            "jellyfin_address": self.jellyfin_address,
            "wifi_country": self.wifi_country,
            "portal_probe_url": self.portal_probe_url,
            "tailscale": {
                "auth_key": self.ts_auth_key,
                "hostname": self.ts_hostname,
                "home_node": self.home_node,
            },
            "setup_ap": {
                "ssid": self.setup_ap_ssid,
                "ip": self.setup_ap_ip,
                "passphrase": self.setup_ap_passphrase,
                "interface": self.setup_ap_interface,
                "channel": self.setup_ap_channel,
            },
            "known_networks": {
                k: {"password": v.password, "last_used": v.last_used}
                for k, v in self.known_networks.items()
            },
        }
        # atomic replace: a power cut mid-write must never leave a truncated
        # config (this box gets unplugged, not shut down)
        tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:  # secrets live on disk: owner-only
            f.write(yaml.safe_dump(payload, sort_keys=False))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_PATH)

    def add_network(self, ssid: str, password: str) -> None:
        import datetime

        self.known_networks[ssid] = KnownNetwork(
            ssid, password, datetime.date.today().isoformat()
        )
        self.save()

    def forget_network(self, ssid: str) -> None:
        self.known_networks.pop(ssid, None)
        self.save()
