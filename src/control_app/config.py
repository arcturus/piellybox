"""PiellyBox control app — platform-agnostic core.

Modules:
  config.py        load/save /etc/piellybox/config.yaml (or dev path)
  wifi.py          WifiManager over nmcli + hostapd AP mode
  tailscale.py     TailscaleManager over the tailscale CLI
  state.py         StateMachine + background poller
  input_bridge.py  InputBackend protocol, CEC mapping, WebRemote stub seam
  app.py           FastAPI: WebSocket status, /pair phone page, kiosk SPA

Run (dev, any Linux box):  uvicorn app:app --host 127.0.0.1 --port 8080
On the Pi it is launched by kiosk-launcher.service into Chromium --kiosk.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("PIELLYBOX_CONFIG_DIR", "/etc/piellybox"))
CONFIG_PATH = CONFIG_DIR / "config.yaml"


@dataclass
class KnownNetwork:
    ssid: str
    password: str
    last_used: str = ""


@dataclass
class Config:
    device_name: str = "piellybox"
    jellyfin_url: str = "http://jellyfin.home.ts.net:8096"
    home_node: str = "jellyfin"  # MagicDNS name of the Jellyfin node in the tailnet
    ts_auth_key: str = ""
    ts_hostname: str = "piellybox"
    setup_ap_ssid: str = "PiellyBox-Setup"
    setup_ap_ip: str = "192.168.4.1"
    setup_ap_passphrase: str = ""  # blank = open hotspot (simplest pairing)
    known_networks: dict[str, KnownNetwork] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Config":
        import yaml

        if not CONFIG_PATH.exists():
            return cls()
        raw = yaml.safe_load(CONFIG_PATH.read_text()) or {}
        nets = {
            k: KnownNetwork(k, v.get("password", ""), v.get("last_used", ""))
            for k, v in (raw.get("known_networks") or {}).items()
        }
        ts = raw.get("tailscale") or {}
        return cls(
            device_name=raw.get("device_name", "piellybox"),
            jellyfin_url=raw.get("jellyfin_url", cls().jellyfin_url),
            home_node=ts.get("home_node", cls().home_node),
            ts_auth_key=ts.get("auth_key", ""),
            ts_hostname=ts.get("hostname", "piellybox"),
            setup_ap_ssid=raw.get("setup_ap", {}).get("ssid", "PiellyBox-Setup"),
            setup_ap_ip=raw.get("setup_ap", {}).get("ip", "192.168.4.1"),
            setup_ap_passphrase=raw.get("setup_ap", {}).get("passphrase", ""),
            known_networks=nets,
        )

    def save(self) -> None:
        import yaml

        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "device_name": self.device_name,
            "jellyfin_url": self.jellyfin_url,
            "tailscale": {
                "auth_key": self.ts_auth_key,
                "hostname": self.ts_hostname,
                "home_node": self.home_node,
            },
            "setup_ap": {
                "ssid": self.setup_ap_ssid,
                "ip": self.setup_ap_ip,
                "passphrase": self.setup_ap_passphrase,
            },
            "known_networks": {
                k: {"password": v.password, "last_used": v.last_used}
                for k, v in self.known_networks.items()
            },
        }
        CONFIG_PATH.write_text(yaml.safe_dump(payload, sort_keys=False))
        try:  # secrets live on disk; keep them root-only
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass

    def add_network(self, ssid: str, password: str) -> None:
        import datetime

        self.known_networks[ssid] = KnownNetwork(
            ssid, password, datetime.date.today().isoformat()
        )
        self.save()

    def forget_network(self, ssid: str) -> None:
        self.known_networks.pop(ssid, None)
        self.save()
