"""WifiManager — nmcli client mode + hostapd setup-AP mode.

Every shell command goes through _run() so tests can monkeypatch it. On a dev
box without nmcli, is_available() is False and the app runs in "mock" mode
(see shim.py) so the UI stays navigable.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass

import connectivity as conn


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
    def __init__(self, ap_ssid: str = "PiellyBox-Setup", ap_ip: str = "192.168.4.1",
                 port: int = 8080):
        self.ap_ssid = ap_ssid
        self.ap_ip = ap_ip
        self.port = port  # control-app port the phone must hit on the hotspot
        self._ap_on = False  # tracked so observe() can tell the TV to show pairing
        # last successful scan: a single radio can't scan while it is the AP,
        # so the pairing page is served the list from just before AP mode.
        self.last_scan: list[WifiAp] = []

    # -- plumbing ---------------------------------------------------------
    def _run(self, *cmd: str, timeout: int = 30) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, 124, "", "timeout")
        except OSError as e:
            return subprocess.CompletedProcess(cmd, 127, "", str(e))

    def _run_priv(self, *cmd: str, timeout: int = 30) -> subprocess.CompletedProcess:
        """Run a command that changes network state.

        The service user has no login session, so polkit refuses it; sudoers
        (scripts/install.sh) allows exactly these commands. Where there is no
        passwordless sudo rule (a dev box) fall back to a plain call.
        """
        if os.geteuid() != 0 and shutil.which("sudo"):
            p = self._run("sudo", "-n", *cmd, timeout=timeout)
            if not (p.returncode == 1 and "password is required" in p.stderr):
                return p
        return self._run(*cmd, timeout=timeout)

    def is_available(self) -> bool:
        return shutil.which("nmcli") is not None

    # -- client mode ------------------------------------------------------
    def scan(self) -> list[WifiAp]:
        """Live scan. Returns sorted by signal desc, empty SSIDs dropped."""
        if not self.is_available():
            return []
        if self._ap_on:
            return list(self.last_scan)  # radio is busy being the hotspot
        p = self._run(
            "nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY,FREQ", "device", "wifi", "list"
        )
        if p.returncode != 0:
            return list(self.last_scan)
        self.last_scan = parse_nmcli_scan(p.stdout)
        return list(self.last_scan)

    def connect(self, ssid: str, password: str = "") -> bool:
        """Connect to an (optionally new) network. Returns success."""
        if not self.is_available():
            return False
        # saved profile that still works? just bring it up — no profile rewrite
        # (SD-card write) on every boot
        p = self._run_priv("nmcli", "connection", "up", "id", ssid, timeout=60)
        if p.returncode == 0:
            return True
        # (re)create the profile so new credentials replace stale ones
        self._run_priv("nmcli", "connection", "delete", "id", ssid)
        if password:
            p = self._run_priv(
                "nmcli", "device", "wifi", "connect", ssid, "password", password,
                timeout=60,
            )
        else:
            p = self._run_priv("nmcli", "device", "wifi", "connect", ssid, timeout=60)
        return p.returncode == 0

    def active_ssid(self) -> str | None:
        if not self.is_available():
            return None
        p = self._run(
            "nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi"
        )
        return parse_nmcli_active(p.stdout)

    def is_connected(self) -> bool:
        return self.active_ssid() is not None

    # -- captive portals --------------------------------------------------
    def connectivity(self, probe_url: str) -> str:
        """full | portal | limited | none for the network we are on.

        An empty probe_url turns detection off (always "full").
        """
        if not probe_url:
            return conn.FULL
        return conn.probe(probe_url)

    def portal_url(self, probe_url: str) -> str:
        """What the kiosk opens to reach the sign-in page.

        A portal intercepts plain-HTTP requests, so asking for the probe URL
        itself is what lands on the portal's own page.
        """
        return probe_url

    # -- setup AP mode ----------------------------------------------------
    AP_UNITS = ("piellybox-hostapd.service", "piellybox-dnsmasq.service")

    def start_ap(self) -> bool:
        """Flip wlan0 into an access point for phone pairing.

        hostapd + dnsmasq are systemd units (services/); the hostapd unit takes
        wlan0 away from NetworkManager and gives it back when stopped. The
        control app already listens on all interfaces, so the phone reaches
        /pair on ap_ip:port.
        """
        if not self.is_available():
            return False
        self.scan()  # refresh the cached list while the radio can still scan
        self._run_priv("nmcli", "radio", "wifi", "on")
        for unit in self.AP_UNITS:
            p = self._run_priv("systemctl", "start", unit)
            if p.returncode != 0:
                # don't show a QR for a hotspot that isn't there
                self.stop_ap()
                return False
        self._ap_on = True
        return True

    def stop_ap(self) -> bool:
        if not self.is_available():
            return False
        ok = True
        for unit in reversed(self.AP_UNITS):
            ok = self._run_priv("systemctl", "stop", unit).returncode == 0 and ok
        self._run_priv("nmcli", "radio", "wifi", "on")
        self._ap_on = False
        return ok

    def is_ap_on(self) -> bool:
        return self._ap_on

    def qr_payload(self) -> str:
        """URL a phone camera can scan to open the pairing page on the AP.

        Plain http:// URL (not a custom scheme) so any phone camera / QR app
        opens it directly in the browser while on the setup hotspot.
        """
        port = "" if self.port == 80 else f":{self.port}"
        return f"http://{self.ap_ip}{port}/pair"


_UNESCAPED_COLON = re.compile(r"(?<!\\):")


def _split_terse(line: str) -> list[str]:
    """Split one `nmcli -t` line. nmcli escapes ':' and '\\' inside values."""
    return [
        re.sub(r"\\(.)", r"\1", part) for part in _UNESCAPED_COLON.split(line)
    ]


def parse_nmcli_scan(stdout: str) -> list[WifiAp]:
    """Parse `nmcli -t -f SSID,SIGNAL,SECURITY,FREQ device wifi list`.

    SECURITY is e.g. "WPA2", "WPA1 WPA2", "WPA3", and empty (or "--") for an
    open network. Strongest AP wins when an SSID is seen on several BSSIDs.
    """
    best: dict[str, WifiAp] = {}
    for line in stdout.splitlines():
        parts = _split_terse(line)
        if len(parts) < 3 or not parts[0]:
            continue
        try:
            signal = int(parts[1])
        except ValueError:
            continue
        ap = WifiAp(
            ssid=parts[0],
            signal=signal,
            secured=parts[2].strip() not in ("", "--"),
            frequency=parts[3] if len(parts) > 3 else "",
        )
        if ap.ssid not in best or best[ap.ssid].signal < ap.signal:
            best[ap.ssid] = ap
    return sorted(best.values(), key=lambda a: a.signal, reverse=True)


def parse_nmcli_active(stdout: str) -> str | None:
    """Parse `nmcli -t -f ACTIVE,SSID device wifi` -> the connected SSID."""
    for line in stdout.splitlines():
        parts = _split_terse(line)
        if len(parts) == 2 and parts[0] == "yes" and parts[1]:
            return parts[1]
    return None
