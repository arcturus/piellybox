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
import time
from dataclasses import dataclass

import connectivity as conn


@dataclass
class WifiAp:
    ssid: str
    signal: int  # 0-100
    secured: bool
    frequency: str = ""
    security: str = ""  # as nmcli lists it: "WPA2", "WPA1 WPA2", "WPA3", ""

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
        # what start_ap/stop_ap last did. Only the answer where systemctl is
        # not there (dev box); otherwise is_ap_on() asks systemd.
        self._ap_on = False
        # is_ap_on() cache: (monotonic time, answer) — one systemctl per poll
        self._ap_state: tuple[float, bool] | None = None
        # why the last connect() failed: "" | not_found | wrong_password |
        # failed (see classify_connect_error); read by the pairing retry
        self.last_error = ""
        # last successful scan: a single radio can't scan while it is the AP,
        # so the pairing page is served the list from just before AP mode.
        self.last_scan: list[WifiAp] = []
        # saved_profiles() cache: SSID -> profile names
        self._profiles: dict[str, list[str]] | None = None
        self._profiles_at = 0.0

    # -- plumbing ---------------------------------------------------------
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

    def _run_priv(self, *cmd: str, timeout: int = 30,
                  input: str | None = None) -> subprocess.CompletedProcess:
        """Run a command that changes network state.

        The service user has no login session, so polkit refuses it; sudoers
        (scripts/install.sh) allows exactly these commands. Where there is no
        passwordless sudo rule (a dev box) fall back to a plain call. `input`
        (a secret) goes to the command's standard input, never its argv.
        """
        kw = {"input": input} if input is not None else {}
        if os.geteuid() != 0 and shutil.which("sudo"):
            p = self._run("sudo", "-n", *cmd, timeout=timeout, **kw)
            if not (p.returncode == 1 and "password is required" in p.stderr):
                return p
        return self._run(*cmd, timeout=timeout, **kw)

    def _nm(self, *args: str, timeout: int = 30,
            input: str | None = None) -> subprocess.CompletedProcess:
        """A NetworkManager change through the root-owned wrapper
        (scripts/lib/piellybox-nm.sh): sudoers allows the wrapper, not nmcli."""
        kw = {"input": input} if input is not None else {}
        return self._run_priv(nm_wrapper(), *args, timeout=timeout, **kw)

    def is_available(self) -> bool:
        return shutil.which("nmcli") is not None

    # -- client mode ------------------------------------------------------
    def scan(self) -> list[WifiAp]:
        """Live scan. Returns sorted by signal desc, empty SSIDs dropped."""
        if not self.is_available():
            return []
        if self.is_ap_on():
            return list(self.last_scan)  # radio is busy being the hotspot
        p = self._run(
            "nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY,FREQ", "device", "wifi", "list"
        )
        if p.returncode != 0:
            return list(self.last_scan)
        self.last_scan = parse_nmcli_scan(p.stdout)
        return list(self.last_scan)

    # -- saved NetworkManager profiles ------------------------------------
    PROFILES_TTL = 10.0  # s; the picker and the boot splash ask every few s

    def saved_profiles(self) -> dict[str, list[str]]:
        """SSID -> names of the saved NetworkManager WiFi profiles for it.

        Matched by the profile's SSID, not its name: Raspberry Pi Imager saves
        the network it was given as a profile called "preconfigured", the
        flashable image as "piellybox-preseed", PiellyBox itself after the
        SSID. Read-only nmcli calls (no sudo); cached for PROFILES_TTL.
        """
        if not self.is_available():
            return {}
        now = time.monotonic()
        if self._profiles is not None and now - self._profiles_at < self.PROFILES_TTL:
            return self._profiles
        p = self._run("nmcli", "-t", "-f", "NAME,TYPE", "connection", "show")
        if p.returncode != 0:
            return self._profiles or {}
        out: dict[str, list[str]] = {}
        for name in parse_nmcli_wifi_profiles(p.stdout):
            q = self._run("nmcli", "--escape", "no", "-g", "802-11-wireless.ssid",
                          "connection", "show", "id", name)
            ssid = q.stdout.rstrip("\n") if q.returncode == 0 else ""
            if ssid:
                out.setdefault(ssid, []).append(name)
        self._profiles, self._profiles_at = out, now
        return out

    def has_profile(self, ssid: str) -> bool:
        return ssid in self.saved_profiles()

    def _forget_profiles_cache(self) -> None:
        self._profiles = None

    def connect(self, ssid: str, password: str = "", save: bool = True) -> bool:
        """Connect to an (optionally new) network. Returns success.

        save=False ("remember" off on the pairing page): any new profile is
        kept in NetworkManager's memory only (`connection add save no`), so
        nothing is written to disk and it is gone after a reboot.

        Every change goes through the root-owned `piellybox-nm` wrapper
        (`_nm`); the password reaches it on standard input only.
        """
        self.last_error = ""
        if not self.is_available():
            return False
        self._forget_profiles_cache()
        # A saved profile for this SSID that still works? Bring it up — no
        # profile rewrite (SD-card write) on every boot. Looked up by SSID, so
        # a network set up in Raspberry Pi Imager ("preconfigured") is used.
        names = self.saved_profiles().get(ssid) or []
        self._forget_profiles_cache()
        for name in (names[:1] or [ssid]):
            p = self._nm("up", name, timeout=60)
            if p.returncode == 0:
                return True
        if names and not password and ssid not in self._open_ssids():
            # a profile we can't replace: we have no credentials of our own
            # (never delete a working-elsewhere profile for nothing)
            self.last_error = classify_connect_error(p.stdout + p.stderr)
            return False
        # (re)create our own profile (named after the SSID) so new credentials
        # replace stale ones. Other profiles for this SSID (Imager's
        # "preconfigured", "piellybox-preseed") stay until the new credentials
        # have worked: `connection up` mostly fails on a weak network or a race
        # with NetworkManager's autoconnect, and then the new connect fails
        # too — deleting them first would leave the box with no profile for
        # its home network and the watchdog with nothing to rejoin.
        self._nm("delete", ssid)
        if not save:
            # "remember" off: change nothing on disk, foreign profiles included
            return self._connect_unsaved(ssid, password)
        p = self._nm_connect("save", ssid, password)
        if p.returncode != 0:
            self.last_error = classify_connect_error(p.stdout + p.stderr)
            return False
        self._drop_stale_profiles([n for n in names if n != ssid])
        return True

    def _drop_stale_profiles(self, names: list[str]) -> None:
        """After a successful connect, delete the old profiles for its SSID.

        Never the one that is up (in case NetworkManager reused it), and none
        at all if the active list can't be read.
        """
        if not names:
            return
        p = self._run("nmcli", "-t", "-f", "NAME,TYPE", "connection", "show",
                      "--active")
        if p.returncode != 0:
            return
        active = set(parse_nmcli_wifi_profiles(p.stdout))
        for name in names:
            if name not in active:
                self._nm("delete", name)
        self._forget_profiles_cache()

    def _open_ssids(self) -> set[str]:
        return {a.ssid for a in self.last_scan if not a.secured}

    def _connect_unsaved(self, ssid: str, password: str) -> bool:
        """Join with an in-memory profile named after the SSID (`save no`).

        The wrapper removes the profile again if it does not come up: nothing
        is left behind, not even in memory.
        """
        p = self._nm_connect("nosave", ssid, password)
        if p.returncode != 0:
            self.last_error = classify_connect_error(p.stdout + p.stderr)
            return False
        return True

    def _nm_connect(self, mode: str, ssid: str,
                    password: str) -> subprocess.CompletedProcess:
        """`piellybox-nm connect save|nosave <security> SSID`.

        The wrapper creates a profile named after the SSID and brings it up;
        the password goes on its standard input, and from there to nmcli in a
        root-only file (`connection up … passwd-file`), so it is in no argv,
        sudo log or process list. The key management comes from the last scan
        (WPA3-only networks need SAE); an unknown network gets WPA-PSK.
        """
        if not password:
            return self._nm("connect", mode, "open", ssid, timeout=60)
        ap = next((a for a in self.last_scan if a.ssid == ssid), None)
        sec = key_mgmt_for(ap.security if ap else "")
        return self._nm("connect", mode, sec, ssid, timeout=60,
                        input=password + "\n")

    def active_ssid(self) -> str | None:
        """The network the radio is on, from NetworkManager's cached list.

        `--rescan no`: the default (`auto`) rescans whenever the list is older
        than 30 s, taking the single radio off-channel — every poll during
        playback. The active AP is current without a scan.
        """
        if not self.is_available():
            return None
        p = self._run(
            "nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi", "list",
            "--rescan", "no",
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
        self._set_ap(True)
        return True

    def stop_ap(self) -> bool:
        """Stop the hotspot units, whoever started them.

        Always asks systemd to stop both units (stopping a stopped unit is
        fine), so this also works after a control-app restart left a hotspot
        running that this process never started.
        """
        if not self.is_available():
            return False
        ok = True
        for unit in reversed(self.AP_UNITS):
            ok = self._run_priv("systemctl", "stop", unit).returncode == 0 and ok
        self._run_priv("nmcli", "radio", "wifi", "on")
        self._set_ap(False)
        return ok

    AP_STATE_TTL = 2.0  # s; asked several times per 3 s poll

    def _set_ap(self, on: bool) -> None:
        self._ap_on = on
        self._ap_state = (time.monotonic(), on)

    def is_ap_on(self) -> bool:
        """Is the setup hotspot up? Read from systemd, not remembered.

        `systemctl is-active piellybox-hostapd.service` (no sudo needed):
        "active" or "activating" = up. So a hostapd that exited on its own
        takes the TV off the pairing screen at the next poll, and one left
        running by an earlier control-app process is seen (and can be
        cancelled). Cached for AP_STATE_TTL. Where systemctl cannot answer (a
        dev box) the last start_ap/stop_ap result is used.
        """
        if not self.is_available():
            return self._ap_on
        now = time.monotonic()
        if self._ap_state is not None and now - self._ap_state[0] < self.AP_STATE_TTL:
            return self._ap_state[1]
        p = self._run("systemctl", "is-active", self.AP_UNITS[0], timeout=5)
        state = p.stdout.strip()
        if state in ("active", "activating", "reloading"):
            on = True
        elif state in ("inactive", "failed", "deactivating", "unknown"):
            on = False
        else:
            on = self._ap_on  # systemctl missing or unreadable answer
        self._ap_state = (now, on)
        return on

    # dnsmasq's lease file for the hotspot (apconf.render_dnsmasq writes the
    # path into dnsmasq.conf)
    AP_LEASES = os.path.join(os.environ.get("PIELLYBOX_RUN_DIR", "/run/piellybox"),
                             "dnsmasq.leases")

    def ap_leases(self) -> frozenset[str]:
        """The hotspot's DHCP leases, one line each ("<expiry> <mac> <ip> …").

        A phone that joins the hotspot gets a lease (a new or changed line)
        before it opens any page: the hotspot keeper reads that as someone
        using it. A file read, no shell-out; empty when there is no file or it
        cannot be read (then only requests to the app count as use).
        """
        try:
            with open(self.AP_LEASES, encoding="utf-8", errors="replace") as f:
                return frozenset(ln.strip() for ln in f if ln.strip())
        except OSError:
            return frozenset()

    def qr_payload(self) -> str:
        """URL a phone camera can scan to open the pairing page on the AP.

        Plain http:// URL (not a custom scheme) so any phone camera / QR app
        opens it directly in the browser while on the setup hotspot.
        """
        port = "" if self.port == 80 else f":{self.port}"
        return f"http://{self.ap_ip}{port}/pair"


def wifi_join_payload(ssid: str, passphrase: str) -> str:
    """QR text that lets a phone camera join the hotspot without typing.

    The de-facto format (ZXing, read by the Android and iOS cameras):
    `WIFI:T:WPA;S:<ssid>;P:<passphrase>;;`, or `T:nopass` without a
    passphrase. Backslash, ';', ',', ':' and '"' inside a value are escaped
    with a backslash.
    """
    def esc(v: str) -> str:
        return re.sub(r'([\\;,:"])', r"\\\1", v)

    if not passphrase:
        return f"WIFI:T:nopass;S:{esc(ssid)};;"
    return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(passphrase)};;"


# connect() failure reasons, from nmcli's error text
NOT_FOUND = "not_found"
WRONG_PASSWORD = "wrong_password"
FAILED = "failed"


def classify_connect_error(text: str) -> str:
    """Why an nmcli connect failed: not_found | wrong_password | failed.

    nmcli says "No network with SSID '…' found" (or, for `connection up`,
    "The Wi-Fi network could not be found") when the network is not in its
    scan list; "Secrets were required, but not provided" when the network
    turned the password down (WPA handshake failed, no agent to ask again),
    and "802-11-wireless-security.psk: property is invalid" for a password
    that cannot be one (WPA needs 8-63 characters).
    """
    t = text.lower()
    if "secrets were required" in t or ("property is invalid" in t and "psk" in t):
        return WRONG_PASSWORD
    if "no network with ssid" in t or "could not be found" in t:
        return NOT_FOUND
    return FAILED


WRAPPER_DIR = "/usr/local/lib/piellybox"  # install.sh: root-owned wrappers


def nm_wrapper() -> str:
    """Path of the NetworkManager wrapper: the installed, root-owned copy that
    sudoers allows; on a dev box without it, the one in this source tree."""
    return _wrapper("piellybox-nm")


def _wrapper(name: str) -> str:
    installed = os.path.join(WRAPPER_DIR, name)
    if os.path.exists(installed):
        return installed
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.normpath(os.path.join(here, "..", "..", "scripts", "lib", name + ".sh"))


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
            security=parts[2].strip(),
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


def parse_nmcli_wifi_profiles(stdout: str) -> list[str]:
    """Parse `nmcli -t -f NAME,TYPE connection show` -> WiFi profile names."""
    names = []
    for line in stdout.splitlines():
        parts = _split_terse(line)
        if len(parts) == 2 and parts[1] == "802-11-wireless" and parts[0]:
            names.append(parts[0])
    return names


def key_mgmt_for(security: str) -> str:
    """NetworkManager key-mgmt for a WPA network, from nmcli's SECURITY column.

    WPA3-only networks need SAE; anything that also offers WPA1/WPA2 (or is
    unknown) gets WPA-PSK, which is what `device wifi connect` would pick.
    """
    s = security.upper()
    if "WPA3" in s and "WPA2" not in s and "WPA1" not in s:
        return "sae"
    return "wpa-psk"
