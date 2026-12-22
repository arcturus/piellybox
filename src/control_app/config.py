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
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("PIELLYBOX_CONFIG_DIR", "/etc/piellybox"))
CONFIG_PATH = CONFIG_DIR / "config.yaml"

log = logging.getLogger("piellybox.config")


def yaml_loader():
    """A YAML loader where only true/false are booleans (YAML 1.2 style).

    PyYAML follows YAML 1.1, where yes/no/on/off are booleans too: an unquoted
    `wifi_country: NO` (Norway) would load as False. Nothing in config.yaml is
    a yes/no switch, so read those words as the strings they were written as.
    """
    import re

    import yaml

    class Loader(yaml.SafeLoader):
        pass

    Loader.yaml_implicit_resolvers = {
        first: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    Loader.add_implicit_resolver(
        "tag:yaml.org,2002:bool",
        re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
        list("tTfF"),
    )
    return Loader


def _is_ip(value: str, v4_only: bool = False) -> bool:
    import ipaddress

    try:
        (ipaddress.IPv4Address if v4_only else ipaddress.ip_address)(value)
        return True
    except ValueError:
        return False


def _no_ctrl(value: str) -> bool:
    return not any(ord(c) < 32 or ord(c) == 127 for c in value)


# Field checks: get the value as a string, return the value to use, or None
# when it is not acceptable (the field then keeps its default and the problem
# is reported). The rules match apconf.validate and piellybox-config.
def _url(v: str):
    v = v.strip().rstrip("/")
    ok = v.startswith(("http://", "https://")) and _no_ctrl(v) and " " not in v
    return v if ok else None


def _probe_url(v: str):
    v = v.strip()
    ok = (v.startswith("http://") and len(v) > len("http://")
          and _no_ctrl(v) and " " not in v)
    return v if ok else None


def _ip_or_empty(v: str):
    v = v.strip()
    return v if _is_ip(v) else None


def _nonempty(v: str):
    v = v.strip()
    return v if v and _no_ctrl(v) else None


def _any_str(v: str):
    # strip first: a key written as a YAML block scalar ends with a newline
    v = v.strip()
    return v if _no_ctrl(v) else None


def _country(v: str):
    v = v.strip().upper()
    return v if len(v) == 2 and v.isascii() and v.isalpha() else None


def _ap_ssid(v: str):
    return v if 1 <= len(v.encode()) <= 32 and _no_ctrl(v) else None


def _ap_pass(v: str):
    return v if 8 <= len(v) <= 63 and v.isascii() and _no_ctrl(v) else None


def _ap_ip(v: str):
    v = v.strip()
    return v if _is_ip(v, v4_only=True) else None


def _iface(v: str):
    v = v.strip()
    ok = v and len(v) <= 15 and all(c.isalnum() or c in "-_." for c in v)
    return v if ok else None


def _seconds(v: str):
    try:
        n = int(v.strip())
    except ValueError:
        return None
    return n if 0 <= n <= 86400 else None


def _bool(v):
    # only YAML's true/false (see yaml_loader); anything else is reported
    return v if isinstance(v, bool) else None


# kiosk.return_key values; the same tuple as input_bridge.RETURN_KEYS (a test
# checks they agree; config.py imports nothing from the app)
RETURN_KEYS = ("home", "back_long", "red", "green", "yellow", "blue")


def _return_key(v: str):
    v = v.strip().lower()
    return v if v in RETURN_KEYS else None


def _channel(v: str):
    try:
        n = int(v.strip())
    except ValueError:
        return None
    return n if 1 <= n <= 13 else None


# Every setting: (section or None, yaml key, Config attribute, check)
_FIELDS = (
    (None, "device_name", "device_name", _nonempty),
    (None, "jellyfin_url", "jellyfin_url", _url),
    (None, "jellyfin_address", "jellyfin_address", _ip_or_empty),
    (None, "wifi_country", "wifi_country", _country),
    (None, "portal_probe_url", "portal_probe_url", _probe_url),
    (None, "require_pairing", "require_pairing", _bool),
    ("tailscale", "auth_key", "ts_auth_key", _any_str),
    ("tailscale", "hostname", "ts_hostname", _nonempty),
    ("tailscale", "home_node", "home_node", _nonempty),
    ("setup_ap", "ssid", "setup_ap_ssid", _ap_ssid),
    ("setup_ap", "ip", "setup_ap_ip", _ap_ip),
    ("setup_ap", "passphrase", "setup_ap_passphrase", _ap_pass),
    ("setup_ap", "interface", "setup_ap_interface", _iface),
    ("setup_ap", "channel", "setup_ap_channel", _channel),
    ("setup_ap", "auto_start", "setup_ap_auto_start", _seconds),
    ("setup_ap", "idle_stop", "setup_ap_idle_stop", _seconds),
    ("kiosk", "return_key", "kiosk_return_key", _return_key),
    ("kiosk", "auto_return", "kiosk_auto_return", _seconds),
)
# fields where an explicitly empty value (`key:` or `key: ""`) means something
# (off / none / keep the system's) instead of "use the default"
_EMPTY_MEANS_EMPTY = {"jellyfin_address", "wifi_country", "portal_probe_url",
                      "ts_auth_key", "setup_ap_passphrase"}
# fields whose value (bad or fallback) must never appear in errors or the log:
# errors reach the journal, the TV and /api/state + /api/config (every paired
# phone, and everyone when require_pairing is off)
_SECRET = {"ts_auth_key", "setup_ap_passphrase"}
# true/false settings: checked as YAML booleans, not as text
_BOOLS = {"require_pairing"}


# Per-device hotspot passphrase (#4). Lowercase letters and digits without
# the look-alikes (no 0/o, 1/l/i), in groups of four: easy to read off the TV
# and to type on a phone. 12 random characters from 31 = about 59 bits.
PASSPHRASE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
PASSPHRASE_GROUPS = 3
PASSPHRASE_GROUP_LEN = 4
# Not a default: the passphrase every box shipped with before #4. A config
# that still holds it gets a generated one on the next install.sh run.
OLD_SHARED_PASSPHRASE = "piellyboxsetup"


def generate_passphrase() -> str:
    """A new random hotspot passphrase, e.g. `k7wq-3hzp-c9ma` (14 characters).

    `secrets` is the OS's cryptographic random source. Fits the 8-63 ASCII
    rule of WPA2 (and of apconf.validate / piellybox-config).
    """
    import secrets

    return "-".join(
        "".join(secrets.choice(PASSPHRASE_ALPHABET) for _ in range(PASSPHRASE_GROUP_LEN))
        for _ in range(PASSPHRASE_GROUPS)
    )


def _scalar(v) -> str | None:
    """A YAML scalar as text; None for anything else.

    Numbers are accepted (`channel: 6`, `passphrase: 12345678`); booleans,
    lists and mappings are not.
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return str(v)
    return None


def _path(section: str | None, key: str) -> str:
    return f"{section}.{key}" if section else key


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
    # Empty = open hotspot. There is no shared default: a Config without one
    # in its file gets a fresh random one (see ap_passphrase_source), which
    # the control app saves at start so apconf.py renders the same value.
    setup_ap_passphrase: str = field(default_factory=generate_passphrase)
    setup_ap_interface: str = "wlan0"
    setup_ap_channel: int = 6
    # seconds without any TV-remote / phone input on the picker (or on a WiFi
    # error screen) before the setup hotspot starts by itself; 0 = never
    setup_ap_auto_start: int = 60
    # seconds a setup hotspot with no input and no phone on the pairing page
    # stays up before the box stops it and looks for networks again; 0 = never
    setup_ap_idle_stop: int = 600
    # WiFi regulatory domain (client + hotspot). Empty = keep the system's (e.g.
    # the country chosen in Raspberry Pi Imager); install.sh writes it back here.
    wifi_country: str = ""
    # plain-HTTP URL that answers 204; anything else means a captive portal.
    # Empty = no captive-portal detection.
    portal_probe_url: str = "http://connectivitycheck.gstatic.com/generate_204"
    # phones (anything but the TV's own page) must pair with a code shown on
    # the TV before they can use the control API (epic #1). false = the open
    # behaviour of earlier versions, for a trusted home network.
    require_pairing: bool = True
    # remote key that brings the PiellyBox screens back from Jellyfin (and
    # returns to it from the menu): input_bridge.RETURN_KEYS. "home" = Root Menu.
    kiosk_return_key: str = "home"
    # seconds the box may be out of `ready` while Jellyfin is on screen before
    # the kiosk shows the PiellyBox screen that explains why; 0 = never
    kiosk_auto_return: int = 15
    known_networks: dict[str, KnownNetwork] = field(default_factory=dict)
    # Not settings (excluded from comparisons):
    # problems found while loading, one line each (logged, shown on the TV)
    errors: list[str] = field(default_factory=list, compare=False, repr=False)
    # the mapping as read: save() writes the settings into a copy of it, so keys
    # this version does not know (from a newer or older version) survive
    raw: dict = field(default_factory=dict, compare=False, repr=False)
    # settings whose value in the file was unusable -> the fallback used. save()
    # leaves those as the user wrote them unless the app has changed them.
    bad: dict = field(default_factory=dict, compare=False, repr=False)
    # where setup_ap_passphrase came from: "file" (a usable value in the file,
    # or "" for an open hotspot; also any value given to the constructor), or
    # "generated" by load() (the file had none, an unusable one, or there is
    # no file) — then it exists only in memory until save()
    ap_passphrase_source: str = field(default="file", compare=False, repr=False)
    # load() could not use the file and runs on defaults: "" (it could),
    # "unreadable" (not YAML / not a mapping: moved to config.yaml.corrupt,
    # raw is empty) or "unusable" (read, but building the settings failed: raw
    # is the file as read). Such a Config must never be save()d on its own:
    # it would write every default over the user's settings and drop the
    # known networks. ensure_ap_passphrase only patches the passphrase in.
    load_failed: str = field(default="", compare=False, repr=False)

    @classmethod
    def load(cls) -> "Config":
        import yaml

        if not CONFIG_PATH.exists():
            c = cls()
            c.ap_passphrase_source = "generated"
            return c
        try:
            raw = yaml.load(CONFIG_PATH.read_text(), Loader=yaml_loader()) or {}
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
            c = cls()
            c.ap_passphrase_source = "generated"
            c.load_failed = "unreadable"
            c.errors.append(f"config.yaml could not be read (moved to {bad.name}); "
                            "running on defaults")
            return c
        try:
            return cls._from_raw(raw)
        except Exception as e:  # noqa: BLE001 — a setting must never crash-loop the app
            log.exception("config %s: unexpected problem; using defaults", CONFIG_PATH)
            c = cls(raw=raw)
            c.ap_passphrase_source = "generated"
            c.load_failed = "unusable"
            _salvage_passphrase(c, raw)
            c.errors.append(f"config.yaml could not be used ({e}); running on defaults")
            return c

    @classmethod
    def _from_raw(cls, raw: dict) -> "Config":
        """Build a Config from the file's mapping, one setting at a time.

        A missing setting takes its default silently; one that is present but
        unusable takes its default too and is reported in `errors`.
        """
        c = cls(raw=raw)
        c.ap_passphrase_source = "generated"  # until the file supplies one
        errors: list[str] = []
        sections: dict[str | None, dict] = {None: raw}
        for name in ("tailscale", "setup_ap", "kiosk"):
            sec = raw.get(name)
            if isinstance(sec, dict):
                sections[name] = sec
                continue
            sections[name] = {}
            if sec is not None:
                errors.append(f"{name}: not a section of settings; using defaults")
                for s, key, attr, _ in _FIELDS:
                    if s == name and attr != "setup_ap_passphrase":
                        c.bad[_path(s, key)] = getattr(c, attr)
        for section, key, attr, check in _FIELDS:
            src = sections[section]
            if key not in src:
                continue
            v = src[key]
            if v is None or v == "":
                if attr in _EMPTY_MEANS_EMPTY:
                    setattr(c, attr, "")
                    if attr == "setup_ap_passphrase":
                        c.ap_passphrase_source = "file"  # an open hotspot, on purpose
                continue
            if attr in _BOOLS:
                good = check(v)
            else:
                s = _scalar(v)
                good = check(s) if s is not None else None
            if good is None and attr == "setup_ap_passphrase":
                # no shared fallback to use instead: the generated one replaces
                # it in the file at the next save (not kept in `bad`)
                errors.append(f"{_path(section, key)} is not valid (value hidden); "
                              "a new one was generated")
                continue
            if good is None:
                if attr in _SECRET:
                    errors.append(f"{_path(section, key)} is not valid (value "
                                  "hidden); using the default")
                else:
                    errors.append(f"{_path(section, key)}: {v!r} is not valid; "
                                  f"using {getattr(c, attr)!r}")
                c.bad[_path(section, key)] = getattr(c, attr)
                continue
            setattr(c, attr, good)
            if attr == "setup_ap_passphrase":
                c.ap_passphrase_source = "file"
        c.known_networks = _load_networks(raw.get("known_networks"), errors, c)
        for e in errors:
            log.error("config %s: %s", CONFIG_PATH, e)
        c.errors = errors
        return c

    def save(self) -> None:
        import copy

        payload = copy.deepcopy(self.raw) if isinstance(self.raw, dict) else {}
        for section, key, attr, _ in _FIELDS:
            value = getattr(self, attr)
            path = _path(section, key)
            if path in self.bad and self.bad[path] == value:
                continue  # unusable in the file and not changed here: leave it
            if section is None:
                payload[key] = value
            else:
                if not isinstance(payload.get(section), dict):
                    payload[section] = {}
                payload[section][key] = value
        nets = {
            k: {"password": v.password, "last_used": v.last_used}
            for k, v in self.known_networks.items()
        }
        if not ("known_networks" in self.bad and self.bad["known_networks"] == nets):
            payload["known_networks"] = nets
        _write(payload)
        self.ap_passphrase_source = "file"

    def add_network(self, ssid: str, password: str) -> None:
        import datetime

        self.known_networks[ssid] = KnownNetwork(
            ssid, password, datetime.date.today().isoformat()
        )
        self.save()

    def forget_network(self, ssid: str) -> None:
        self.known_networks.pop(ssid, None)
        self.save()


def _write(payload: dict) -> None:
    """Write config.yaml atomically: a power cut mid-write must never leave a
    truncated config (this box gets unplugged, not shut down)."""
    import yaml

    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Written as root too (install.sh, `sudo piellybox-config` uses the same
    # pattern) in a directory the service user owns: that user may have put a
    # symbolic link anywhere in it. So: a new file under a fresh random name
    # (mkstemp: O_CREAT|O_EXCL, refuses an existing name or link), owner and
    # mode set on the open descriptor, never by name, then renamed over the
    # config. A link at config.yaml itself is replaced, not followed.
    try:
        st = os.lstat(CONFIG_PATH)
    except FileNotFoundError:
        st = os.stat(CONFIG_DIR)
    fd, tmp = tempfile.mkstemp(prefix=CONFIG_PATH.name + ".", suffix=".tmp", dir=CONFIG_DIR)
    try:
        with os.fdopen(fd, "w") as f:  # secrets live on disk: owner-only
            os.fchmod(f.fileno(), 0o600)
            # as root: keep the owner the file (or its directory) has, so the
            # service user can still read it. As that user this is a no-op.
            try:
                os.fchown(f.fileno(), st.st_uid, st.st_gid)
            except OSError:
                pass
            # safe_dump quotes words YAML 1.1 reads as booleans ('NO', 'on'),
            # so other YAML readers (piellybox-config, …) see them as text too
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load_networks(v, errors: list[str], c: Config) -> dict[str, KnownNetwork]:
    """known_networks: SSID -> {password, last_used}. A bare string under a
    name is taken as its password (and reported); anything else unusable is
    skipped and reported."""
    if v is None:
        return {}
    if not isinstance(v, dict):
        errors.append("known_networks: not a list of networks "
                      "(<SSID>: {password: …}); ignored")
        c.bad["known_networks"] = {}
        return {}
    nets: dict[str, KnownNetwork] = {}
    for k, entry in v.items():
        ssid = _scalar(k)
        if not ssid:
            errors.append(f"known_networks: {k!r} is not a network name; ignored")
            continue
        if entry is None:
            nets[ssid] = KnownNetwork(ssid, "")
        elif isinstance(entry, dict):
            pw = _scalar(entry.get("password") or "")
            if pw is None:
                errors.append(f"known_networks.{ssid}.password is not text; ignored")
                pw = ""
            nets[ssid] = KnownNetwork(ssid, pw, _scalar(entry.get("last_used") or "") or "")
        elif _scalar(entry) is not None:
            errors.append(f"known_networks.{ssid}: expected 'password: …' under the "
                          "name; used the value as the password")
            nets[ssid] = KnownNetwork(ssid, _scalar(entry))
        else:
            errors.append(f"known_networks.{ssid}: not usable; ignored")
    return nets


def _salvage_passphrase(c: Config, raw) -> None:
    """After a failed load: still use setup_ap.passphrase from the file when it
    is usable (or "" = open), so the TV and hostapd show the user's own."""
    try:
        sec = raw.get("setup_ap") if isinstance(raw, dict) else None
        if not isinstance(sec, dict) or "passphrase" not in sec:
            return
        v = sec["passphrase"]
        if v is None or v == "":
            good = ""
        else:
            s = _scalar(v)
            good = _ap_pass(s) if s is not None else None
        if good is not None:
            c.setup_ap_passphrase = good
            c.ap_passphrase_source = "file"
    except Exception:  # noqa: BLE001 — only an attempt
        pass


def _save_passphrase_only(c: Config, passphrase: str) -> bool:
    """Write setup_ap.passphrase into the file as read, nothing else.

    For a Config whose load failed (c.load_failed): its other settings are
    defaults, not the user's, so save() must not write them. False when even
    that is not safe: a file that could not be parsed is still in place (it
    could not be moved aside), or setup_ap is not a section.
    """
    import copy

    import yaml

    if c.load_failed == "unreadable":
        if CONFIG_PATH.exists():
            return False          # never overwrite a file we could not read
        payload: dict = {}
    else:
        payload = copy.deepcopy(c.raw) if isinstance(c.raw, dict) else None
        if payload is None:
            return False
    sec = payload.setdefault("setup_ap", {})
    if sec is None:
        sec = payload["setup_ap"] = {}
    if not isinstance(sec, dict):
        return False
    sec["passphrase"] = passphrase
    try:
        _write(payload)  # OSError goes to the caller, as from save()
    except yaml.YAMLError as e:  # a value in the file safe_dump cannot write
        log.error("config %s: could not write the hotspot passphrase (%s)",
                  CONFIG_PATH, type(e).__name__)
        return False
    return True


def ensure_ap_passphrase(c: Config) -> str:
    """Give the box its own hotspot passphrase, saved in config.yaml.

    Returns what happened, for install.sh's log and the app's:
      "kept"              a passphrase set in the file (by the user or earlier)
      "open"              `passphrase: ""`: an open hotspot, on purpose
      "generated"         the file had none (or an unusable one): new one saved
      "replaced_default"  the file still had the old shared passphrase
      "unsaved"           config.yaml could not be used (c.load_failed) and
                          the passphrase could not be patched into it safely:
                          nothing written, the caller logs it
    Never touches a usable value other than the old shared one. When the load
    failed, only setup_ap.passphrase is written into the file as read: never
    the defaults the box is running on (they would replace the user's
    settings and known networks).
    """
    if c.ap_passphrase_source == "file":
        if c.setup_ap_passphrase == "":
            return "open"
        if c.setup_ap_passphrase != OLD_SHARED_PASSPHRASE:
            return "kept"
        new, action = generate_passphrase(), "replaced_default"
    else:
        new, action = c.setup_ap_passphrase, "generated"
    if c.load_failed:
        if not _save_passphrase_only(c, new):
            return "unsaved"
        c.setup_ap_passphrase = new
        c.ap_passphrase_source = "file"
        return action
    c.setup_ap_passphrase = new
    c.save()
    return action
