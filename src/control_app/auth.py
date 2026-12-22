"""Pairing and device tokens for the control API (epic #1).

Two pieces, both small and free of FastAPI so they can be unit-tested alone:

- `Pairing`: the short-lived, single-use secret the TV shows (a 6-digit code,
  also carried in the QR codes the TV shows). A phone that presents it gets a
  device token. Failed attempts are rate limited for everyone (not per
  address: a stranger can use many), with a lockout that doubles each time.
  Someone at the TV clears a lockout (`reset`): pressing *Pair a phone* with
  the TV remote, or the hotspot / sign-in screen coming up, so a stranger
  who keeps sending wrong codes cannot keep pairing shut for good.
- `TokenStore`: the long-lived device tokens, kept as SHA-256 hashes in a JSON
  file next to config.yaml (mode 600, owned like the config directory), so
  they survive reboots and a copy of the file does not give working tokens.
  The file is re-read when it changes on disk, so `piellybox-config
  forget-phones` takes effect on the next request even before the app
  restarts.

app.py decides who needs a token; this module only answers "is this the code
on the TV?" and "is this a token we issued?".
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Callable

log = logging.getLogger("piellybox.auth")

CODE_DIGITS = 6
# how long a code shown on the TV stays usable (seconds)
CODE_TTL = 300
# wrong codes in a row before a lockout; the code on the TV is replaced too
MAX_FAILS = 5
# first lockout (seconds); doubles with every further lockout, up to LOCK_MAX,
# until a phone pairs successfully
LOCK_FIRST = 60
LOCK_MAX = 3600
# paired devices kept at most (the oldest is dropped first)
MAX_TOKENS = 50
TOKENS_FILE = "paired-phones.json"
COOKIE = "piellybox_token"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()


def normalize_code(code: str) -> str:
    """What the user typed, without spaces or dashes (the TV shows `123 456`)."""
    return "".join(c for c in str(code) if not c.isspace() and c != "-")


class Pairing:
    """The secret on the TV, and the failed-attempt limiter."""

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 on_change: Callable[[str], None] | None = None):
        self.clock = clock
        # called with the reason ("used", "expired", "locked", "new") whenever
        # the code on the TV must be redrawn
        self.on_change = on_change
        self.code: str | None = None
        self.expires = 0.0
        self.fails = 0          # wrong codes since the last lockout / success
        self.lockouts = 0       # lockouts since the last success
        self.locked_until = 0.0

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
        forget the wrong-code counts and show a new code. Only the TV's own
        page may ask for this (app.py), never a phone: a phone could
        otherwise undo the limiter it is meant to be held by."""
        if self.retry_after() or self.lockouts or self.fails:
            log.info("pairing: lockout cleared from the TV")
        self.fails = self.lockouts = 0
        self.locked_until = 0.0
        self.code = None
        return self.current()

    def retry_after(self) -> int:
        """Seconds until codes are accepted again (0 = now)."""
        left = self.locked_until - self.clock()
        return int(left) + 1 if left > 0 else 0

    def attempt(self, code: str) -> str:
        """Check a code a phone sent: "ok", "wrong" or "locked".

        A right code is used up at once (single use). MAX_FAILS wrong codes in
        a row lock everyone out for a while and replace the code on the TV.
        """
        if self.retry_after():
            return "locked"
        now = self.clock()
        live = self.code is not None and now < self.expires
        given = normalize_code(code)
        if live and len(given) == CODE_DIGITS and hmac.compare_digest(
                given.encode(), self.code.encode()):
            self.code = None
            self.fails = self.lockouts = 0
            self._changed("used")
            return "ok"
        self.fails += 1
        if self.fails >= MAX_FAILS:
            self.fails = 0
            self.lockouts += 1
            self.locked_until = now + min(LOCK_FIRST * 2 ** (self.lockouts - 1), LOCK_MAX)
            self.code = None     # whoever was guessing it starts over
            log.warning("pairing: %d wrong codes in a row; codes refused for %d s",
                        MAX_FAILS, self.retry_after())
            self._changed("locked")
        return "wrong"


class TokenStore:
    """Device tokens, hashed, in <config dir>/paired-phones.json."""

    def __init__(self, path: Callable[[], Path] | Path):
        self._path = path if callable(path) else (lambda: path)
        self._hashes: dict[str, dict] = {}
        self._stamp: tuple | None = None   # (path, mtime_ns, size) last read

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
            self._hashes = {h: v if isinstance(v, dict) else {}
                            for h, v in devices.items() if isinstance(h, str)}
        except (OSError, ValueError) as e:
            # an unreadable file pairs nobody (fail closed); pairing again
            # rewrites it
            log.error("%s is unreadable (%s): no phone is paired", p, e)
            self._hashes = {}

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        self._reload()
        return hash_token(token) in self._hashes

    def count(self) -> int:
        self._reload()
        return len(self._hashes)

    def issue(self, label: str = "") -> str:
        """A new device token (returned once; only its hash is stored)."""
        import datetime

        self._reload()
        token = secrets.token_urlsafe(32)
        self._hashes[hash_token(token)] = {
            "paired": datetime.datetime.now().isoformat(timespec="seconds"),
            "label": label[:80],
        }
        while len(self._hashes) > MAX_TOKENS:
            self._hashes.pop(next(iter(self._hashes)))
        self._write()
        return token

    def revoke_all(self) -> int:
        self._reload()
        n = len(self._hashes)
        self._hashes = {}
        self._write()
        return n

    def _write(self) -> None:
        p = self.path
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"devices": self._hashes}, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        # keep the owner the file (or its directory) has: written as root by
        # piellybox-config, the service user must still read it
        try:
            st = os.stat(p if p.exists() else p.parent)
            os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp, p)
        try:
            st = p.stat()
            self._stamp = (p, st.st_mtime_ns, st.st_size)
        except OSError:
            self._stamp = None
