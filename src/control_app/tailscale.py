"""TailscaleManager — thin wrapper over the tailscale CLI.

First run uses a one-time auth key; state persists in /var/lib/tailscale so
reboots just reconnect. Home is reached by MagicDNS name (jellyfin_url).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess

WRAPPER_DIR = "/usr/local/lib/piellybox"  # install.sh: root-owned wrappers


def ts_wrapper() -> str:
    """Path of the Tailscale wrapper (scripts/lib/piellybox-ts.sh): the
    installed, root-owned copy that sudoers allows; on a dev box without it,
    the one in this source tree."""
    installed = os.path.join(WRAPPER_DIR, "piellybox-ts")
    if os.path.exists(installed):
        return installed
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "..", "..", "scripts", "lib", "piellybox-ts.sh"))


class TailscaleManager:
    def __init__(self, hostname: str = "piellybox"):
        self.hostname = hostname

    def _run(self, *cmd: str, timeout: int = 30,
             input: str | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False,
                input=input,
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

    def login_state(self, data: dict | None = None) -> str:
        """Why this node is not on the tailnet, when it is a login problem.

        "key_expired"    the node key expired (180 days by default): needs a
                         re-login (a new auth key) or key expiry turned off
        "needs_login"    never logged in, or logged out
        "needs_approval" logged in, waiting for an admin to approve the device
        ""               none of these (running, starting, or unknown)

        From `tailscale status --json`: BackendState, Self.Expired /
        Self.KeyExpiry and the Health messages. Pass a status_json() dict to
        avoid a second CLI call.
        """
        if data is None:
            data = self.status_json()
        if not isinstance(data, dict) or not data:
            return ""
        me = data.get("Self") or {}
        if not isinstance(me, dict):
            me = {}
        health = " ".join(str(h) for h in (data.get("Health") or [])).lower()
        expired = (bool(me.get("Expired")) or _in_past(me.get("KeyExpiry"))
                   or ("key" in health and "expired" in health))
        backend = str(data.get("BackendState") or "")
        if expired and not (backend == "Running" and me.get("Online")):
            return "key_expired"
        if backend == "NeedsLogin":
            return "needs_login"
        if backend == "NeedsMachineAuth":
            return "needs_approval"
        return ""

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

    def self_dns_label(self, data: dict | None = None) -> str:
        """The first label of this device's MagicDNS name ("piellybox-1" from
        Self.DNSName "piellybox-1.tailnet-name.ts.net."), lower case, or ""
        when unknown. It can differ from `hostname`: Tailscale de-duplicates
        names, and the admin console can rename a device."""
        if data is None:
            data = self.status_json()
        dns = str((data.get("Self") or {}).get("DNSName") or "").lower().rstrip(".")
        return dns.split(".", 1)[0] if dns else ""

    def up(self, auth_key: str) -> bool:
        """First-run bring-up with a one-time auth key.

        Subsequent calls are no-ops (already up). The key is single-use and
        must be rotated/discarded after success — the caller clears it from
        config on success. `up` needs root: it goes through the root-owned
        wrapper `piellybox-ts` (the only thing sudoers allows), which runs
        `tailscale up --auth-key=file:<f> --hostname=<h> --accept-routes=false`.
        The key is written to the wrapper's standard input, never to an argv,
        so it is in no sudo log or process list. `status` works unprivileged
        via the tailscaled socket.
        """
        if not self.is_available():
            return False
        if self.is_up():
            return True
        p = self._run("sudo", "-n", ts_wrapper(), "up", self.hostname,
                      input=auth_key + "\n")
        return p.returncode == 0

    def down(self) -> bool:
        if not self.is_available():
            return False
        return self._run("sudo", "-n", ts_wrapper(), "down").returncode == 0


def _in_past(stamp) -> bool:
    """An RFC 3339 time from tailscale (e.g. "2025-01-02T03:04:05.123456789Z")
    lies in the past. Unparseable or missing -> False."""
    import datetime
    import re

    if not isinstance(stamp, str) or not stamp:
        return False
    # Go writes up to 9 fractional digits; Python wants at most 6
    s = re.sub(r"(\.\d{6})\d+", r"\1", stamp.strip()).replace("Z", "+00:00")
    try:
        t = datetime.datetime.fromisoformat(s)
    except ValueError:
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=datetime.timezone.utc)
    if t.year <= 1:  # Go's zero time: no expiry
        return False
    return t < datetime.datetime.now(datetime.timezone.utc)
