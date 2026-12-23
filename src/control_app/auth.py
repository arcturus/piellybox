"""Pairing and device tokens for the control API (epic #1).

Two pieces, both small and free of FastAPI so they can be unit-tested alone:

- `Pairing`: the short-lived, single-use secret the TV shows (a 6-digit code,
  also carried in the QR codes the TV shows). A phone that presents it gets a
  device token. Wrong codes are limited twice over. Per client address: a few
  are free, then each one makes that address wait twice as long as the last,
  so one guesser on the LAN is slowed down without holding anyone else up.
  For everyone together (a stranger can use many addresses): enough wrong
  codes in a row lock pairing for all, with a lockout that doubles each time.
  Someone at the TV clears both (`reset`): pressing *Pair a phone* with the
  TV remote, or the hotspot / sign-in screen coming up, so a stranger who
  keeps sending wrong codes cannot keep pairing shut for good.
- `TokenStore`: the long-lived device tokens, kept as SHA-256 hashes in a JSON
  file next to config.yaml (mode 600, owned like the config directory), so
  they survive reboots and a copy of the file does not give working tokens.
  Each one has a device record (a name, when it paired, when it was last
  seen), so one phone can be listed and revoked on its own. The file is
  re-read when it changes on disk, so `piellybox-config forget-phones` /
  `forget-phone` take effect on the next request even before the app
  restarts.

app.py decides who needs a token; this module only answers "is this the code
on the TV?" and "is this a token we issued?".
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from collections import OrderedDict
from functools import wraps
from pathlib import Path
from typing import Callable

log = logging.getLogger("piellybox.auth")

CODE_DIGITS = 6
# how long a code shown on the TV stays usable (seconds)
CODE_TTL = 300
# wrong codes in a row, from all addresses together, before a lockout for
# everyone; the code on the TV is replaced too
MAX_FAILS = 10
# first lockout (seconds); doubles with every further lockout, up to LOCK_MAX,
# until a phone pairs successfully
LOCK_FIRST = 60
LOCK_MAX = 3600
# per client address: wrong codes without a wait; after that each wrong code
# makes the address wait ADDR_WAIT_FIRST seconds, doubling, up to
# ADDR_WAIT_MAX. One address reaches MAX_FAILS only after about 20 minutes.
ADDR_FREE = 3
ADDR_WAIT_FIRST = 10
ADDR_WAIT_MAX = 3600
# addresses remembered at most (the one with the oldest wrong code goes
# first), and for how long after their last wrong code
MAX_ADDRS = 256
ADDR_FORGET = 86400
# paired devices kept at most (the oldest is dropped first)
MAX_TOKENS = 50
TOKENS_FILE = "paired-phones.json"
COOKIE = "piellybox_token"
# a device's last-seen time is written to the file at most this often
SEEN_WRITE_EVERY = 3600
NAME_MAX = 40
ID_LEN = 12


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def device_id(token_hash: str) -> str:
    """Short id of a device for lists and revocation: the start of its token's
    hash (never the token, and not enough of the hash to stand in for it)."""
    return token_hash[:ID_LEN]


def normalize_code(code: str) -> str:
    """What the user typed, without spaces or dashes (the TV shows `123 456`)."""
    return "".join(c for c in str(code) if not c.isspace() and c != "-")


def client_key(host: str | None) -> str:
    """The key wrong codes are counted under for a client address.

    IPv4 as it is (an IPv4-mapped IPv6 address too), IPv6 as the whole
    address. Not by /64: a guest network or the tailnet puts every client in
    one /64, so one guesser would hold up every other phone. A client that
    rotates addresses still meets the global MAX_FAILS lockout. (The app
    listens on IPv4 only today: uvicorn --host 0.0.0.0.)"""
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return str(host or "")
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
    return str(ip)


def clean_name(name: str) -> str:
    """A device name as typed by a person: printable, one line, short."""
    s = "".join(c if c.isprintable() else " " for c in str(name or ""))
    return " ".join(s.split())[:NAME_MAX]


def name_from_user_agent(ua: str) -> str:
    """A readable device name from a User-Agent ("Chrome on Pixel 8")."""
    ua = str(ua or "")
    dev = ""
    if "iPhone" in ua:
        dev = "iPhone"
    elif "iPad" in ua:
        dev = "iPad"
    elif "Android" in ua:
        m = re.search(r"Android[^;)]*;\s*([^;)]+)", ua)
        model = m.group(1).split(" Build/")[0].strip() if m else ""
        # reduced User-Agents say "K" instead of the model
        dev = (model if len(model) > 1 and model not in ("wv", "Mobile", "Tablet")
               and not model.startswith("rv:") else "Android")
    elif "CrOS" in ua:
        dev = "Chromebook"
    elif "Macintosh" in ua:
        dev = "Mac"
    elif "Windows" in ua:
        dev = "Windows"
    elif "Linux" in ua:
        dev = "Linux"
    browser = ""
    for pat, nm in ((r"EdgA?/|EdgiOS/", "Edge"), (r"SamsungBrowser/", "Samsung Internet"),
                    (r"Firefox/|FxiOS/", "Firefox"), (r"Chrome/|CriOS/", "Chrome"),
                    (r"Safari/", "Safari")):
        if re.search(pat, ua):
            browser = nm
            break
    if browser and dev:
        return clean_name(f"{browser} on {dev}")
    if browser or dev:
        return browser or dev
    return clean_name(ua.split(" ")[0]) or "Unknown device"


class Pairing:
    """The secret on the TV, and the wrong-code limiters."""

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 on_change: Callable[[str], None] | None = None):
        self.clock = clock
        # called with the reason ("used", "expired", "locked", "new") whenever
        # the code on the TV must be redrawn
        self.on_change = on_change
        self.code: str | None = None
        self.expires = 0.0
        self.fails = 0          # wrong codes (all addresses) since the last lockout / success
        self.lockouts = 0       # lockouts since the last success
        self.locked_until = 0.0
        # client_key -> [wrong codes, must wait until, last wrong code at];
        # oldest wrong code first, at most MAX_ADDRS entries
        self.addrs: OrderedDict[str, list] = OrderedDict()

    def _changed(self, why: str) -> None:
        if self.on_change is not None:
            try:
                self.on_change(why)
            except Exception:  # noqa: BLE001 — a notifier must not break pairing
                log.exception("pairing change notifier failed")

    def current(self) -> tuple[str, float]:
        """(code, seconds left). A new code when there is none or it expired."""
        now = self.clock()
        if self.code is None or now >= self.expires:
            renewed = self.code is not None
            self.code = "".join(secrets.choice("0123456789") for _ in range(CODE_DIGITS))
            self.expires = now + CODE_TTL
            if renewed:
                self._changed("expired")
        return self.code, self.expires - now

    def reset(self) -> tuple[str, float]:
        """Someone at the TV wants to pair a phone now: end any lockout,
        forget the wrong-code counts (every address's too) and show a new
        code. Only the TV's own page may ask for this (app.py), never a
        phone: a phone could otherwise undo the limiter it is meant to be
        held by."""
        if self.retry_after() or self.lockouts or self.fails or self.addrs:
            log.info("pairing: wrong-code limits cleared from the TV")
        self.fails = self.lockouts = 0
        self.locked_until = 0.0
        self.addrs.clear()
        self.code = None
        return self.current()

    def _addr_entry(self, key: str, now: float) -> list | None:
        e = self.addrs.get(key)
        if e is not None and now - e[2] > ADDR_FORGET and now >= e[1]:
            del self.addrs[key]
            return None
        return e

    def retry_after(self, addr: str | None = None) -> int:
        """Seconds until codes are accepted again (0 = now): from everyone,
        or, given a client address, from that address."""
        now = self.clock()
        left = self.locked_until - now
        if addr is not None:
            e = self._addr_entry(client_key(addr), now)
            if e is not None:
                left = max(left, e[1] - now)
        return int(left) + 1 if left > 0 else 0

    def attempt(self, code: str, addr: str | None = None) -> str:
        """Check a code a phone sent: "ok", "wrong" or "locked".

        A right code is used up at once (single use). A refused attempt
        ("locked": everyone's lockout, or this address must still wait) is
        not checked and not counted. Wrong codes make the address wait (after
        ADDR_FREE of them); MAX_FAILS wrong codes in a row from anyone lock
        everyone out for a while and replace the code on the TV.
        """
        if self.retry_after(addr):
            return "locked"
        now = self.clock()
        key = client_key(addr)
        live = self.code is not None and now < self.expires
        given = normalize_code(code)
        if live and len(given) == CODE_DIGITS and hmac.compare_digest(
                given.encode(), self.code.encode()):
            self.code = None
            self.fails = self.lockouts = 0
            self.addrs.pop(key, None)
            self._changed("used")
            return "ok"
        e = self._addr_entry(key, now) or [0, 0.0, now]
        e[0] += 1
        e[2] = now
        if e[0] >= ADDR_FREE:
            e[1] = now + min(ADDR_WAIT_FIRST * 2 ** (e[0] - ADDR_FREE), ADDR_WAIT_MAX)
        self.addrs[key] = e
        self.addrs.move_to_end(key)
        while len(self.addrs) > MAX_ADDRS:
            self.addrs.popitem(last=False)
        self.fails += 1
        if self.fails >= MAX_FAILS:
            self.fails = 0
            self.lockouts += 1
            self.locked_until = now + min(LOCK_FIRST * 2 ** (self.lockouts - 1), LOCK_MAX)
            self.code = None     # whoever was guessing it starts over
            log.warning("pairing: %d wrong codes in a row; codes refused for %d s",
                        MAX_FAILS, self.retry_after())
            self._changed("locked")
        elif e[0] >= ADDR_FREE:
            log.info("pairing: wrong code from %s; it must wait %d s", key,
                     int(e[1] - now))
        return "wrong"


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _parse_iso(s) -> float:
    try:
        return datetime.datetime.fromisoformat(str(s)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _locked(fn):
    """Run a TokenStore method under the store's lock: valid() runs on the
    event loop, issue() / revoke() / revoke_all() in worker threads."""
    @wraps(fn)
    def inner(self, *a, **kw):
        with self._lock:
            return fn(self, *a, **kw)
    return inner


class TokenStore:
    """Device tokens, hashed, in <config dir>/paired-phones.json.

    File format: {"version": 2, "devices": {<sha256 of token>: {"name",
    "paired", "last_seen", "label"}}}. "label" is the User-Agent seen at
    pairing. Version 1 files (no "version", records with only "paired" and
    "label") are read as they are: every phone in them stays paired, its
    name is made from the label, and the next write adds the new fields.
    """

    def __init__(self, path: Callable[[], Path] | Path,
                 wall: Callable[[], float] = time.time):
        self._path = path if callable(path) else (lambda: path)
        self.wall = wall
        self._hashes: dict[str, dict] = {}
        self._stamp: tuple | None = None   # (path, mtime_ns, size) last read
        # last-seen times not written to the file yet (hash -> epoch seconds)
        self._seen: dict[str, float] = {}
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return Path(self._path())

    def _reload(self) -> None:
        p = self.path
        try:
            st = p.stat()
            stamp = (p, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            stamp = (p, None, None)
        except OSError as e:
            log.error("cannot read %s: %s", p, e)
            stamp = (p, "error", None)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        if stamp[1] in (None, "error"):
            self._hashes = {}
            return
        try:
            data = json.loads(p.read_text())
            devices = data.get("devices", {}) if isinstance(data, dict) else {}
            if not isinstance(devices, dict):
                raise ValueError("devices is not a mapping")
            self._hashes = {h: dict(v) if isinstance(v, dict) else {}
                            for h, v in devices.items() if isinstance(h, str)}
        except (OSError, ValueError) as e:
            # an unreadable file pairs nobody (fail closed); pairing again
            # rewrites it
            log.error("%s is unreadable (%s): no phone is paired", p, e)
            self._hashes = {}

    @_locked
    def valid(self, token: str | None) -> bool:
        """Is this a token we issued (and not revoked)? Notes it as seen."""
        if not token:
            return False
        self._reload()
        h = hash_token(token)
        rec = self._hashes.get(h)
        if rec is None:
            return False
        now = self.wall()
        self._seen[h] = now
        if now - _parse_iso(rec.get("last_seen")) >= SEEN_WRITE_EVERY:
            # at most once an hour per phone: the SD card is not written on
            # every request
            try:
                self._write()
            except OSError as e:
                log.warning("cannot note when a phone was last seen: %s", e)
        return True

    @_locked
    def count(self) -> int:
        self._reload()
        return len(self._hashes)

    @_locked
    def issue(self, user_agent: str = "", name: str = "") -> str:
        """A new device token (returned once; only its hash is stored).

        `name` is what the person called the phone, if anything; otherwise
        one is made from the User-Agent."""
        self._reload()
        token = secrets.token_urlsafe(32)
        h = hash_token(token)
        now = _now_iso()
        self._hashes[h] = {
            "name": clean_name(name) or name_from_user_agent(user_agent),
            "paired": now,
            "last_seen": now,
            "label": str(user_agent or "")[:80],
        }
        self._seen[h] = self.wall()
        while len(self._hashes) > MAX_TOKENS:
            self._hashes.pop(next(iter(self._hashes)))
        self._write()
        return token

    @_locked
    def devices(self) -> list[dict]:
        """Every paired device, oldest pairing first: id, name, paired,
        last_seen (ISO times, local; last_seen may be empty for a phone
        paired before records had it and not seen since)."""
        self._reload()
        out = []
        for h, rec in self._hashes.items():
            seen = rec.get("last_seen") or ""
            mem = self._seen.get(h)
            if mem is not None and mem > _parse_iso(seen):
                seen = datetime.datetime.fromtimestamp(mem).isoformat(timespec="seconds")
            out.append({"id": device_id(h),
                        "name": clean_name(rec.get("name", ""))
                        or name_from_user_agent(rec.get("label", "")),
                        "paired": str(rec.get("paired") or ""),
                        "last_seen": seen})
        return sorted(out, key=lambda d: d["paired"])

    @_locked
    def revoke(self, dev_id: str) -> bool:
        """Forget one device by its id; False when there is no such device."""
        self._reload()
        dev_id = str(dev_id or "")
        if len(dev_id) != ID_LEN:
            return False
        gone = [h for h in self._hashes if device_id(h) == dev_id]
        if not gone:
            return False
        # written first: when the write fails the phone stays paired in
        # memory too, as it still is on disk
        keep = {h: rec for h, rec in self._hashes.items() if h not in gone}
        self._write(keep)
        self._hashes = keep
        for h in gone:
            self._seen.pop(h, None)
        return True

    @_locked
    def revoke_all(self) -> int:
        self._reload()
        n = len(self._hashes)
        self._write({})
        self._hashes = {}
        self._seen = {}
        return n

    def _write(self, hashes: dict[str, dict] | None = None) -> None:
        """Write the file atomically, as config._write does: a new file under a
        fresh random name in the same directory (mkstemp: O_CREAT|O_EXCL, so
        never an existing name or a symbolic link someone put there), mode
        600 and owner set on the open descriptor, then renamed over the file.
        Writes `hashes` (default: the records in memory). Called with the
        lock held."""
        hashes = self._hashes if hashes is None else hashes
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        for h, t in list(self._seen.items()):
            if h in hashes and t > _parse_iso(hashes[h].get("last_seen")):
                hashes[h]["last_seen"] = (
                    datetime.datetime.fromtimestamp(t).isoformat(timespec="seconds"))
        # keep the owner the file (or its directory) has: written as root by
        # piellybox-config, the service user must still read it
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            st = os.stat(p.parent)
        fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=p.parent)
        try:
            with os.fdopen(fd, "w") as f:
                os.fchmod(f.fileno(), 0o600)
                try:
                    os.fchown(f.fileno(), st.st_uid, st.st_gid)
                except OSError:
                    pass
                json.dump({"version": 2, "devices": hashes}, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:
            st = p.stat()
            self._stamp = (p, st.st_mtime_ns, st.st_size)
        except OSError:
            self._stamp = None
