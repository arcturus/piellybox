"""WifiManager — nmcli client mode + hostapd setup-AP mode.

Every shell command goes through _run() so tests can monkeypatch it. On a dev
box without nmcli, is_available() is False and the app runs in "mock" mode
(see shim.py) so the UI stays navigable.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass


@dataclass
class WifiAp:
    ssid: str
    signal: int  # 0-100
    secured: bool
    frequency: str = ""

    @property
    def bars(self) -> int:
        if self.signal >= 80:
            return 4
        if self.signal >= 60:
            return 3
        if self.signal >= 40:
            return 2
        return 1 if self.signal > 0 else 0


class WifiManager:
    def __init__(self, ap_ssid: str = "PiellyBox-Setup", ap_ip: str = "192.168.4.1"):
        self.ap_ssid = ap_ssid
        self.ap_ip = ap_ip
        self._ap_on = False  # tracked so observe() can tell the TV to show pairing

    # -- plumbing ---------------------------------------------------------
    def _run(self, *cmd: str, timeout: int = 30) -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )

    def is_available(self) -> bool:
        return shutil.which("nmcli") is not None

    # -- client mode ------------------------------------------------------
    def scan(self) -> list[WifiAp]:
        """Live scan. Returns sorted by signal desc, empty SSIDs dropped."""
        if not self.is_available():
            return []
        p = self._run(
            "nmcli", "-t", "-f", "SSID,SIGNAL,SECURE,FREQ", "device", "wifi", "list"
        )
        aps: list[WifiAp] = []
        for line in p.stdout.splitlines():
            parts = line.split(":")
            if len(parts) < 3 or not parts[0]:
                continue
            try:
                signal = int(parts[1])
            except ValueError:
                continue
            aps.append(
                WifiAp(
                    ssid=parts[0],
                    signal=signal,
                    secured=parts[2] == "yes",
                    frequency=parts[3] if len(parts) > 3 else "",
                )
            )
        return sorted(aps, key=lambda a: a.signal, reverse=True)

    def connect(self, ssid: str, password: str = "") -> bool:
        """Connect to an (optionally new) network. Returns success."""
        if not self.is_available():
            return False
        # remove stale profile so credentials can change
        self._run("nmcli", "-g", "connection.uuid", "connection", "show")
        self._run("nmcli", "connection", "delete", ssid)
        if password:
            p = self._run(
                "nmcli", "device", "wifi", "connect", ssid, "password", password
            )
        else:
            p = self._run("nmcli", "device", "wifi", "connect", ssid)
        return p.returncode == 0

    def active_ssid(self) -> str | None:
        if not self.is_available():
            return None
        p = self._run(
            "nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi"
        )
        for line in p.stdout.splitlines():
            parts = line.split(":")
            if len(parts) == 2 and parts[0] == "yes" and parts[1]:
                return parts[1]
        return None

    def is_connected(self) -> bool:
        return self.active_ssid() is not None

    # -- setup AP mode ----------------------------------------------------
    def start_ap(self) -> bool:
        """Flip wlan0 into an access point for phone pairing.

        Real implementation: stop NetworkManager's claim on wlan0, bring up
        hostapd (see scripts/hostapd/piellybox.conf) + dnsmasq on the ap_ip,
        then bind the control app to 0.0.0.0 so the phone can reach /pair.
        """
        if not self.is_available():
            return False
        self._run("nmcli", "radio", "wifi", "on")
        # hostapd + dnsmasq are managed by systemd units (services/)
        for unit in ("piellybox-hostapd.service", "piellybox-dnsmasq.service"):
            self._run("sudo", "systemctl", "start", unit)
        self._ap_on = True
        return True

    def stop_ap(self) -> bool:
        if not self.is_available():
            return False
        for unit in ("piellybox-hostapd.service", "piellybox-dnsmasq.service"):
            self._run("sudo", "systemctl", "stop", unit)
        self._run("nmcli", "radio", "wifi", "on")
        self._ap_on = False
        return True

    def is_ap_on(self) -> bool:
        return self._ap_on

    def qr_payload(self) -> str:
        """URL a phone camera can scan to open the pairing page on the AP.

        Plain http:// URL (not a custom scheme) so any phone camera / QR app
        opens it directly in the browser while on the setup hotspot.
        """
        return f"http://{self.ap_ip}/pair"


def parse_nmcli_scan(stdout: str) -> list[WifiAp]:
    """Pure parser (unit-tested without nmcli)."""
    aps: list[WifiAp] = []
    for line in stdout.splitlines():
        parts = line.split(":")
        if len(parts) < 3 or not parts[0]:
            continue
        try:
            signal = int(parts[1])
        except ValueError:
            continue
        aps.append(
            WifiAp(
                ssid=parts[0],
                signal=signal,
                secured=parts[2] == "yes",
                frequency=parts[3] if len(parts) > 3 else "",
            )
        )
    return sorted(aps, key=lambda a: a.signal, reverse=True)
