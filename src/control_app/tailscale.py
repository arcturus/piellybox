"""TailscaleManager — thin wrapper over the tailscale CLI.

First run uses a one-time auth key; state persists in /var/lib/tailscale so
reboots just reconnect. Home is reached by MagicDNS name (jellyfin_url).
"""
from __future__ import annotations

import json
import shutil
import subprocess


class TailscaleManager:
    def __init__(self, hostname: str = "piellybox"):
        self.hostname = hostname

    def _run(self, *cmd: str, timeout: int = 30) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd, 124, "", "timeout")
        except OSError as e:
            return subprocess.CompletedProcess(cmd, 127, "", str(e))

    def is_available(self) -> bool:
        return shutil.which("tailscale") is not None

    def is_up(self) -> bool:
        if not self.is_available():
            return False
        p = self._run("tailscale", "status", "--json")
        if p.returncode != 0:
            return False
        try:
            data = json.loads(p.stdout)
        except json.JSONDecodeError:
            return False
        return bool(data.get("Self", {}).get("Online"))

    def status_json(self) -> dict:
        """Full `tailscale status --json` or {} when unavailable/offline."""
        if not self.is_available():
            return {}
        p = self._run("tailscale", "status", "--json")
        if p.returncode != 0:
            return {}
        try:
            return json.loads(p.stdout)
        except json.JSONDecodeError:
            return {}

    def home_online(self, home_node_name: str, data: dict | None = None) -> bool:
        """Is the named home node (e.g. 'jellyfin') currently online? Pass a
        status_json() dict to avoid a second CLI call."""
        if data is None:
            data = self.status_json()
        want = home_node_name.strip().lower().rstrip(".")
        if not want:
            return False
        for peer in (data.get("Peer") or {}).values():
            if not peer.get("Online"):
                continue
            # `tailscale status --json` peers carry HostName ("jellyfin") and
            # DNSName ("jellyfin.tailnet-name.ts.net."), not "Name".
            host = str(peer.get("HostName") or "").lower()
            dns = str(peer.get("DNSName") or "").lower().rstrip(".")
            if want in (host, dns, dns.split(".")[0]):
                return True
        return False

    def self_ip(self, data: dict | None = None) -> str | None:
        """This device's assigned Tailscale IP (e.g. 100.x.y.z), or None when
        not on the tailnet yet. Surfaced in the banner so a user can reach
        Jellyfin by direct URL when the home_node MagicDNS name won't resolve.
        Pass `data` (from status_json()) to avoid a second CLI call."""
        if data is None:
            data = self.status_json()
        ips = data.get("Self", {}).get("TailscaleIPs") or []
        ip = ips[0] if ips else None
        return ip if isinstance(ip, str) and "." in ip else None

    def up(self, auth_key: str) -> bool:
        """First-run bring-up with a one-time auth key.

        Subsequent calls are no-ops (already up). The key is single-use and
        must be rotated/discarded after success — the caller clears it from
        config on success. `up` needs root (sudoers allows it for piellybox);
        `status` works unprivileged via the tailscaled socket.
        """
        if not self.is_available():
            return False
        if self.is_up():
            return True
        p = self._run(
            "sudo",
            "-n",
            "tailscale",
            "up",
            f"--auth-key={auth_key}",
            f"--hostname={self.hostname}",
            "--accept-routes=false",
        )
        return p.returncode == 0

    def down(self) -> bool:
        if not self.is_available():
            return False
        return self._run("sudo", "-n", "tailscale", "down").returncode == 0
