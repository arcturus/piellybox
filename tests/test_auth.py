"""Authentication for the control API (epic #1).

Run (from the repo root):  python -m pytest tests -q

Every request goes through the whole ASGI app (routing, middleware,
WebSocket handshake) with hand-made scopes: no httpx/TestClient in the dev
venv. Managers are the fakes from test_portal's `A` fixture; nothing shells
out.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "control_app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import auth  # noqa: E402
import state as S  # noqa: E402
from test_portal import A  # noqa: E402,F401 — fixture

KIOSK_IP, PHONE_IP, TAILNET_IP = "127.0.0.1", "192.168.1.57", "100.64.0.3"
BOX = "192.168.1.20:8080"     # the box's LAN address, as a phone types it


# -- ASGI helpers ---------------------------------------------------------------
def asgi_http(app, method, path, host=PHONE_IP, headers=None, body=None, query=""):
    """One HTTP request through the app: (status, headers dict, body bytes)."""
    raw = b"" if body is None else json.dumps(body).encode()
    hdrs = dict(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": path,
             "raw_path": path.encode(), "query_string": query.encode(),
             "root_path": "", "client": (host, 50000), "server": ("0.0.0.0", 8080),
             "headers": [(k.lower().encode(), v.encode()) for k, v in hdrs.items()]}
    out = {"status": None, "headers": [], "body": b""}
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await asyncio.sleep(3600)

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = [(k.decode(), v.decode()) for k, v in msg.get("headers", [])]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    async def run():
        await app(scope, receive, send)
        # let background tasks (e.g. _finish_pairing) be cancelled quietly
    asyncio.run(run())
    return out["status"], out["headers"], out["body"]


def asgi_ws(app, path, host=PHONE_IP, headers=None, texts=(), linger=0.05):
    """Open a WebSocket, send `texts`, then disconnect.

    Returns (events, sent): events are ("accept",) / ("close", code) from the
    server, sent the JSON messages it sent.
    """
    scope = {"type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "scheme": "ws", "path": path, "raw_path": path.encode(),
             "query_string": b"", "root_path": "", "client": (host, 50001),
             "server": ("0.0.0.0", 8080), "subprotocols": [],
             "headers": [(k.lower().encode(), v.encode())
                         for k, v in dict(headers or {}).items()]}
    events, sent = [], []
    inbox = [{"type": "websocket.connect"}] + [
        {"type": "websocket.receive", "text": t} for t in texts]

    async def run():
        closed = asyncio.Event()   # the server closed (or refused) the socket

        async def receive():
            if inbox:
                msg = inbox.pop(0)
                if msg["type"] == "websocket.receive":
                    await asyncio.sleep(linger)
                return msg
            if not closed.is_set():
                try:
                    await asyncio.wait_for(closed.wait(), linger * 4)
                except asyncio.TimeoutError:
                    pass
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(msg):
            if msg["type"] == "websocket.accept":
                events.append(("accept",))
            elif msg["type"] == "websocket.close":
                events.append(("close", msg.get("code", 1000)))
                closed.set()
            elif msg["type"] == "websocket.send":
                sent.append(json.loads(msg["text"]) if msg.get("text") else msg.get("bytes"))
            elif msg["type"] == "websocket.http.response.start":
                events.append(("http", msg["status"]))
                closed.set()
        await asyncio.wait_for(app(scope, receive, send), 5)
    asyncio.run(run())
    return events, sent


def kiosk_get(**extra):
    return {"Host": "127.0.0.1:8080", "Sec-Fetch-Site": "same-origin", **extra}


def kiosk_post(**extra):
    return {"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080",
            "Sec-Fetch-Site": "same-origin", **extra}


def phone(token=None, method="GET", **extra):
    h = {"Host": BOX, "Sec-Fetch-Site": "same-origin"}
    if method != "GET":
        h["Origin"] = "http://" + BOX
    if token:
        h["Cookie"] = f"{auth.COOKIE}={token}"
    h.update(extra)
    return h


# every route in epic #1's table: (method, path, body, query)
ROUTES = [
    ("GET", "/api/state", None, ""),
    ("GET", "/api/config", None, ""),
    ("PUT", "/api/config", {"device_name": "box"}, ""),
    ("POST", "/api/pair", {"ssid": "Home", "password": "pw"}, ""),
    ("POST", "/api/ap", None, "on=false"),
    ("GET", "/api/scan", None, ""),
    ("GET", "/api/qr", None, "text=hello"),
    ("POST", "/api/portal/close", None, ""),
]


def call(A, method, path, body, query, host, headers):
    return asgi_http(A.app, method, path, host=host, headers=headers, body=body,
                     query=query)


# -- unit: the code on the TV -----------------------------------------------------
class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_code_is_six_digits_and_lives_for_its_ttl():
    clk = Clock()
    p = auth.Pairing(clock=clk)
    code, left = p.current()
    assert len(code) == 6 and code.isdigit() and left == auth.CODE_TTL
    clk.t += auth.CODE_TTL - 1
    assert p.current()[0] == code                 # same code until it runs out
    clk.t += 2
    assert p.attempt(code) == "wrong"             # expired
    assert p.current()[1] == auth.CODE_TTL        # a new one is drawn


def test_expired_code_is_replaced_and_the_tv_is_told():
    clk, why = Clock(), []
    p = auth.Pairing(clock=clk, on_change=why.append)
    p.current()
    clk.t += auth.CODE_TTL + 1
    p.current()
    assert why == ["expired"]


def test_code_is_single_use():
    why = []
    p = auth.Pairing(on_change=why.append)
    code, _ = p.current()
    assert p.attempt(code[:3] + " " + code[3:]) == "ok"     # as the TV shows it
    assert p.attempt(code) == "wrong"
    assert why == ["used"]
    assert p.current()[0]                                     # a fresh one for the next phone


def test_wrong_codes_lock_everyone_out_with_a_growing_wait():
    clk, why = Clock(), []
    p = auth.Pairing(clock=clk, on_change=why.append)
    code, _ = p.current()
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(auth.MAX_FAILS):
        assert p.attempt(wrong) == "wrong"
    assert why == ["locked"]
    assert p.retry_after() == auth.LOCK_FIRST + 1
    assert p.attempt(code) == "locked"            # even the right code (now void)
    clk.t += auth.LOCK_FIRST + 1
    assert p.attempt(code) == "wrong"             # the old code was replaced
    code = p.current()[0]
    for _ in range(auth.MAX_FAILS - 1):
        p.attempt(wrong)
    assert p.retry_after() == auth.LOCK_FIRST * 2 + 1   # doubles
    clk.t += auth.LOCK_FIRST * 2 + 1
    code = p.current()[0]
    assert p.attempt(code) == "ok"                # success resets the back-off
    assert p.lockouts == 0 and p.fails == 0


def test_reset_ends_a_lockout_and_issues_a_new_code():
    clk = Clock()
    p = auth.Pairing(clock=clk)
    old = p.current()[0]
    for _ in range(4 * auth.MAX_FAILS):        # four lockouts, an hour-long wait
        for _ in range(auth.MAX_FAILS):
            p.attempt("x")
        clk.t += 1
    assert p.retry_after() > 0 and p.attempt(old) == "locked"
    code, left = p.reset()
    assert p.retry_after() == 0 and left == auth.CODE_TTL
    assert p.lockouts == 0 and p.fails == 0
    assert p.attempt(code) == "ok"


def test_lockout_is_capped():
    clk = Clock()
    p = auth.Pairing(clock=clk)
    for _ in range(12):
        for _ in range(auth.MAX_FAILS):
            p.attempt("x")
        clk.t += p.retry_after()
    for _ in range(auth.MAX_FAILS):
        p.attempt("x")
    assert p.retry_after() <= auth.LOCK_MAX + 1


# -- unit: the token file -----------------------------------------------------------
def test_tokens_survive_a_restart_hashed_and_owner_only(tmp_path):
    f = tmp_path / auth.TOKENS_FILE
    tok = auth.TokenStore(f).issue("Phone")
    assert auth.TokenStore(f).valid(tok)                       # a new process
    assert not auth.TokenStore(f).valid(tok + "x")
    assert not auth.TokenStore(f).valid(None)
    text = f.read_text()
    assert tok not in text and auth.hash_token(tok) in text
    assert (f.stat().st_mode & 0o777) == 0o600


def test_revoke_from_another_process_applies_at_once(tmp_path):
    f = tmp_path / auth.TOKENS_FILE
    store = auth.TokenStore(f)
    tok = store.issue()
    assert store.valid(tok)
    other = auth.TokenStore(f)                    # e.g. piellybox-config
    other.revoke_all()
    os.utime(f, ns=(time.time_ns() + 10**9,) * 2)   # a later mtime, whatever the fs
    assert not store.valid(tok)


def test_unreadable_token_file_pairs_nobody(tmp_path):
    f = tmp_path / auth.TOKENS_FILE
    store = auth.TokenStore(f)
    tok = store.issue()
    f.write_text("{not json")
    assert not auth.TokenStore(f).valid(tok)


def test_token_file_keeps_its_owner(tmp_path, monkeypatch):
    chowns = []
    monkeypatch.setattr(auth.os, "chown", lambda p, u, g: chowns.append((u, g)))
    auth.TokenStore(tmp_path / auth.TOKENS_FILE).issue()
    st = os.stat(tmp_path)
    assert chowns == [(st.st_uid, st.st_gid)]


def test_oldest_tokens_are_dropped_past_the_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "MAX_TOKENS", 3)
    store = auth.TokenStore(tmp_path / auth.TOKENS_FILE)
    toks = [store.issue() for _ in range(4)]
    assert [store.valid(t) for t in toks] == [False, True, True, True]


# -- every endpoint in the epic's table ------------------------------------------
@pytest.mark.parametrize("method, path, body, query", ROUTES)
def test_phone_without_a_token_is_refused(A, method, path, body, query):
    status, _, raw = call(A, method, path, body, query, PHONE_IP, phone(method=method))
    assert status == 401 and json.loads(raw)["pair"] is True
    assert A.wifi.connects == [] and A.wifi.ap is False


@pytest.mark.parametrize("method, path, body, query", ROUTES)
def test_tailnet_gets_no_special_trust(A, method, path, body, query):
    h = phone(method=method, Host="100.64.0.20:8080")
    if "Origin" in h:
        h["Origin"] = "http://100.64.0.20:8080"
    assert call(A, method, path, body, query, TAILNET_IP, h)[0] == 401


@pytest.mark.parametrize("method, path, body, query", ROUTES)
def test_paired_phone_is_let_in(A, method, path, body, query):
    tok = A.auth_store.issue()
    assert call(A, method, path, body, query, PHONE_IP,
                phone(tok, method=method))[0] in (200, 409)   # 409: no portal pending


@pytest.mark.parametrize("method, path, body, query", ROUTES)
def test_bearer_token_works_for_programs(A, method, path, body, query):
    tok = A.auth_store.issue()
    h = {"Host": BOX, "Authorization": "Bearer " + tok}
    assert call(A, method, path, body, query, PHONE_IP, h)[0] in (200, 409)


@pytest.mark.parametrize("method, path, body, query", ROUTES)
def test_kiosk_needs_no_token(A, method, path, body, query):
    h = kiosk_get() if method == "GET" else kiosk_post()
    assert call(A, method, path, body, query, KIOSK_IP, h)[0] in (200, 409)


@pytest.mark.parametrize("method, path, body, query", ROUTES)
@pytest.mark.parametrize("headers", [
    # a sign-in page or Jellyfin in the kiosk: another origin, from loopback
    {"Host": "127.0.0.1:8080", "Origin": "http://hotel-portal.test"},
    {"Host": "127.0.0.1:8080", "Sec-Fetch-Site": "cross-site"},
    # a page anywhere on the LAN
    {"Host": BOX, "Origin": "http://evil.test"},
    {"Host": BOX, "Sec-Fetch-Site": "same-site"},
])
def test_requests_from_another_site_are_refused(A, method, path, body, query, headers):
    for host in (KIOSK_IP, PHONE_IP):
        assert call(A, method, path, body, query, host, headers)[0] == 403
    # also with a token, and with pairing switched off
    tok = A.auth_store.issue()
    assert call(A, method, path, body, query, PHONE_IP,
                dict(headers, Authorization="Bearer " + tok))[0] == 403
    A.cfg.require_pairing = False
    assert call(A, method, path, body, query, PHONE_IP, headers)[0] == 403


@pytest.mark.parametrize("method, path, body, query", ROUTES)
def test_dns_rebinding_page_in_the_kiosk_is_not_the_kiosk(A, method, path, body, query):
    # evil.test now resolves to 127.0.0.1: same-origin with itself, loopback
    h = {"Host": "evil.test:8080", "Sec-Fetch-Site": "same-origin"}
    if method != "GET":
        h["Origin"] = "http://evil.test:8080"
    assert call(A, method, path, body, query, KIOSK_IP, h)[0] == 401


@pytest.mark.parametrize("method, path, body, query", ROUTES)
def test_tunnel_to_another_port_is_not_the_kiosk(A, method, path, body, query):
    h = {"Host": "127.0.0.1:18080", "Sec-Fetch-Site": "same-origin"}
    if method != "GET":
        h["Origin"] = "http://127.0.0.1:18080"
    assert call(A, method, path, body, query, KIOSK_IP, h)[0] == 401


@pytest.mark.parametrize("method, path, body, query", ROUTES)
def test_pairing_off_is_the_open_behaviour(A, method, path, body, query):
    A.cfg.require_pairing = False
    assert call(A, method, path, body, query, PHONE_IP,
                phone(method=method))[0] in (200, 409)


def test_no_token_changes_nothing(A):
    A.cfg.jellyfin_url = "http://jellyfin.home.ts.net:8096"
    call(A, "PUT", "/api/config", {"jellyfin_url": "http://evil.test",
                                   "ts_auth_key": "tskey-x"}, "", PHONE_IP,
         phone(method="PUT"))
    assert A.cfg.jellyfin_url == "http://jellyfin.home.ts.net:8096"
    assert A.ts.up_calls == []
    call(A, "POST", "/api/ap", None, "on=true", PHONE_IP, phone(method="POST"))
    assert A.wifi.ap_starts == 0
    call(A, "POST", "/api/pair", {"ssid": "Evil", "password": "x"}, "", PHONE_IP,
         phone(method="POST"))
    assert "Evil" not in A.cfg.known_networks


def test_config_for_a_paired_phone_has_no_secrets(A):
    A.cfg.setup_ap_passphrase = "k7wq-3hzp-c9ma"
    A.cfg.ts_auth_key = "tskey-secret"
    A.cfg.add_network("Home", "wifi-secret")
    tok = A.auth_store.issue()
    status, _, raw = call(A, "GET", "/api/config", None, "", PHONE_IP, phone(tok))
    assert status == 200
    for secret in (b"k7wq", b"tskey-secret", b"wifi-secret"):
        assert secret not in raw


def test_local_program_reads_the_state_only(A):
    # the watchdog and the kiosk start script: curl from the box itself
    curl = {"Host": "127.0.0.1:8080", "User-Agent": "curl/8"}
    assert call(A, "GET", "/api/state", None, "", KIOSK_IP, curl)[0] == 200
    assert call(A, "GET", "/api/config", None, "", KIOSK_IP, curl)[0] == 401
    assert call(A, "POST", "/api/ap", None, "on=true", KIOSK_IP, curl)[0] == 401
    # not from another Host, not with a browser's headers
    assert call(A, "GET", "/api/state", None, "", KIOSK_IP,
                {"Host": "evil.test:8080"})[0] == 401
    assert call(A, "GET", "/api/state", None, "", KIOSK_IP,
                {"Host": "127.0.0.1:8080", "Sec-Fetch-Site": "none"})[0] == 401
    assert call(A, "GET", "/api/state", None, "", PHONE_IP, {"Host": BOX})[0] == 401


@pytest.mark.parametrize("path", ["/", "/pair", "/remote", "/health"])
def test_pages_and_health_stay_open(A, path):
    assert asgi_http(A.app, "GET", path, host=PHONE_IP, headers={"Host": BOX})[0] == 200


@pytest.mark.parametrize("path, host", [
    ("/", KIOSK_IP), ("/", PHONE_IP), ("/pair", PHONE_IP), ("/remote", TAILNET_IP)])
def test_pages_may_not_be_framed_by_other_sites(A, path, host):
    """Clickjacking: no page may be shown in another site's frame."""
    status, headers, _ = asgi_http(A.app, "GET", path, host=host, headers={"Host": BOX})
    h = {k.lower(): v for k, v in headers}
    assert status == 200 and h["content-type"].startswith("text/html")
    assert h["x-frame-options"] == "DENY"
    assert h["content-security-policy"] == "frame-ancestors 'none'"


def test_json_answers_carry_no_framing_headers(A):
    _, headers, _ = asgi_http(A.app, "GET", "/health", host=PHONE_IP)
    names = {k.lower() for k, _ in headers}
    assert "x-frame-options" not in names and "content-security-policy" not in names


def test_health_says_nothing_else(A):
    _, _, raw = asgi_http(A.app, "GET", "/health", host=PHONE_IP,
                          headers={"Origin": "http://evil.test"})
    assert json.loads(raw) == {"ok": True}


def test_unknown_paths_are_not_open(A):
    assert asgi_http(A.app, "GET", "/openapi.json", headers={"Host": BOX})[0] == 401


# -- WebSockets ------------------------------------------------------------------
WS = ["/ws", "/ws-remote"]


def ws_phone(token=None, origin=None, **extra):
    h = {"Host": BOX, "Origin": origin or "http://" + BOX}
    if token:
        h["Cookie"] = f"{auth.COOKIE}={token}"
    h.update(extra)
    return h


@pytest.mark.parametrize("path", WS)
def test_socket_without_a_token_is_closed_with_4401(A, path):
    events, sent = asgi_ws(A.app, path, texts=['{"type":"click","button":"left"}'],
                           headers=ws_phone())
    assert events == [("accept",), ("close", 4401)] and sent == []


@pytest.mark.parametrize("path", WS)
@pytest.mark.parametrize("host, headers", [
    (KIOSK_IP, {"Host": "127.0.0.1:8080", "Origin": "http://hotel-portal.test"}),
    (KIOSK_IP, {"Host": "127.0.0.1:8080", "Origin": "null"}),
    (PHONE_IP, {"Host": BOX, "Origin": "http://evil.test"}),
])
def test_socket_from_another_site_is_refused_before_the_upgrade(A, path, host, headers):
    tok = A.auth_store.issue()
    for h in (headers, dict(headers, Cookie=f"{auth.COOKIE}={tok}")):
        events, sent = asgi_ws(A.app, path, host=host, headers=h)
        assert ("accept",) not in events and sent == []
    A.cfg.require_pairing = False
    events, _ = asgi_ws(A.app, path, host=host, headers=headers)
    assert ("accept",) not in events


@pytest.mark.parametrize("path", WS)
def test_socket_from_a_rebinding_page_needs_a_token(A, path):
    h = {"Host": "evil.test:8080", "Origin": "http://evil.test:8080"}
    events, _ = asgi_ws(A.app, path, host=KIOSK_IP, headers=h)
    assert events == [("accept",), ("close", 4401)]


def test_paired_phone_drives_the_remote(A, monkeypatch):
    got = []

    async def adispatch(action, *a, **k):
        got.append(action)
        return True
    monkeypatch.setattr(A.pointer, "adispatch", adispatch)
    tok = A.auth_store.issue()
    events, sent = asgi_ws(A.app, "/ws-remote", headers=ws_phone(tok), texts=[
        '{"type":"ping"}', '{"type":"click","button":"left"}'])
    assert events[0] == ("accept",) and ("close", 4401) not in events
    assert sent[0] == {"type": "pong"} and sent[1]["ok"] is True and got == ["click"]


def test_kiosk_socket_needs_no_token_and_gets_the_state(A):
    events, sent = asgi_ws(A.app, "/ws", host=KIOSK_IP, headers={
        "Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"})
    assert events[0] == ("accept",) and "state" in sent[0]


def test_paired_phone_gets_the_state_socket(A):
    tok = A.auth_store.issue()
    events, sent = asgi_ws(A.app, "/ws", headers=ws_phone(tok))
    assert events[0] == ("accept",) and "state" in sent[0]


@pytest.mark.parametrize("path", WS)
def test_socket_with_pairing_off(A, path):
    A.cfg.require_pairing = False
    events, _ = asgi_ws(A.app, path, headers=ws_phone())
    assert events[0] == ("accept",) and ("close", 4401) not in events


def test_revoked_token_closes_an_open_remote_socket(A, monkeypatch):
    async def adispatch(action, *a, **k):
        return True
    monkeypatch.setattr(A.pointer, "adispatch", adispatch)
    tok = A.auth_store.issue()
    texts = ['{"type":"click"}', "REVOKE", '{"type":"click"}']
    real_valid = A.auth_store.valid
    seen = []

    def valid(t):
        # the second message arrives after piellybox-config forget-phones
        seen.append(t)
        return real_valid(t) and len(seen) < 3
    monkeypatch.setattr(A.auth_store, "valid", valid)
    events, sent = asgi_ws(A.app, "/ws-remote", headers=ws_phone(tok), texts=texts)
    assert events == [("accept",), ("close", 4401)]
    assert len(sent) == 1          # only the first click went through


def test_forget_from_the_tv_closes_paired_sockets(A):
    tok = A.auth_store.issue()

    class Sock:
        closed = None

        async def close(self, code=1000):
            self.closed = code
    s = Sock()
    A._token_sockets[s] = tok
    status, _, raw = asgi_http(A.app, "POST", "/api/auth/forget", host=KIOSK_IP,
                               headers=kiosk_post())
    assert status == 200 and json.loads(raw)["forgotten"] == 1
    assert s.closed == 4401 and A._token_sockets == {}
    assert not A.auth_store.valid(tok)
    assert call(A, "GET", "/api/state", None, "", PHONE_IP, phone(tok))[0] == 401


def test_strangers_cannot_forget_phones(A):
    tok = A.auth_store.issue()
    for host, h, want in (
            (PHONE_IP, phone(method="POST"), 401),                       # not paired
            (PHONE_IP, phone("bogus", method="POST"), 401),
            (KIOSK_IP, {"Host": "127.0.0.1:8080"}, 401),                 # local program
            (KIOSK_IP, {"Host": "127.0.0.1:8080", "Origin": "http://hotel.test"}, 403),
            (PHONE_IP, phone(tok, method="POST", Origin="http://evil.test"), 403)):
        assert asgi_http(A.app, "POST", "/api/auth/forget", host=host,
                         headers=h)[0] == want
    assert A.auth_store.valid(tok)


def test_a_paired_phone_can_forget_every_phone_itself_included(A):
    # the TV's button is only on its status screen; in normal use the TV
    # shows Jellyfin, so a lost phone is revoked from another paired phone
    lost, mine = A.auth_store.issue("lost"), A.auth_store.issue("mine")
    status, _, raw = asgi_http(A.app, "POST", "/api/auth/forget",
                               headers=phone(mine, method="POST"))
    assert status == 200 and json.loads(raw) == {"ok": True, "forgotten": 2}
    assert not A.auth_store.valid(lost) and not A.auth_store.valid(mine)
    assert call(A, "GET", "/api/state", None, "", PHONE_IP, phone(mine))[0] == 401


# -- pairing over HTTP --------------------------------------------------------------
def pair(A, code, host=PHONE_IP, headers=None):
    return asgi_http(A.app, "POST", "/api/auth/pair", host=host,
                     headers=headers or phone(method="POST"), body={"code": code})


def cookie_of(headers):
    for k, v in headers:
        if k.lower() == "set-cookie" and v.startswith(auth.COOKIE + "="):
            return v
    return None


def test_tv_code_gives_a_phone_a_token_cookie(A):
    status, _, raw = asgi_http(A.app, "GET", "/api/auth/code", host=KIOSK_IP,
                               headers=kiosk_get())
    code = json.loads(raw)["code"]
    status, headers, raw = pair(A, code)
    assert status == 200 and json.loads(raw) == {"ok": True}
    c = cookie_of(headers)
    assert c and "HttpOnly" in c and "SameSite=strict" in c.replace("Strict", "strict")
    assert "Max-Age=" in c and "Path=/" in c
    tok = c.split(";")[0].split("=", 1)[1]
    assert A.auth_store.valid(tok)
    assert call(A, "GET", "/api/scan", None, "", PHONE_IP, phone(tok))[0] == 200
    # the token survives a restart of the app (same file, new store)
    assert auth.TokenStore(A.auth_store.path).valid(tok)


def test_code_works_once(A):
    code = A.pairing.current()[0]
    assert pair(A, code)[0] == 200
    assert pair(A, code)[0] == 401


def test_expired_code_is_refused(A, monkeypatch):
    code = A.pairing.current()[0]
    A.pairing.expires = A.pairing.clock() - 1
    status, _, raw = pair(A, code)
    assert status == 401 and json.loads(raw)["error"] == "wrong or expired code"


def test_wrong_codes_are_rate_limited(A):
    code = A.pairing.current()[0]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(auth.MAX_FAILS):
        assert pair(A, wrong)[0] == 401
    status, headers, raw = pair(A, code)
    assert status == 429 and int(dict(headers)["retry-after"]) > 0
    assert json.loads(raw)["retry_after"] > 0


def test_tv_clears_a_lockout_with_a_fresh_code(A):
    # wrong codes from the LAN lock pairing; someone at the TV pressing
    # *Pair a phone* (POST /api/auth/code) ends it and the new code works
    code = A.pairing.current()[0]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(3):                         # several lockouts in a row
        A.pairing.locked_until = 0.0           # (the previous one ran out)
        for _ in range(auth.MAX_FAILS):
            pair(A, wrong)
    assert A.pairing.lockouts == 3 and pair(A, code)[0] == 429
    status, _, raw = asgi_http(A.app, "POST", "/api/auth/code", host=KIOSK_IP,
                               headers=kiosk_post())
    j = json.loads(raw)
    assert status == 200 and j["retry_after"] == 0 and j["code"] != code
    assert A.pairing.lockouts == 0 and A.pairing.fails == 0
    assert pair(A, j["code"])[0] == 200


def test_tv_reset_does_not_count_old_fails(A):
    code = A.pairing.current()[0]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(auth.MAX_FAILS - 1):
        pair(A, wrong)
    asgi_http(A.app, "POST", "/api/auth/code", host=KIOSK_IP, headers=kiosk_post())
    pair(A, wrong)                              # one more: no lockout yet
    assert A.pairing.retry_after() == 0 and A.pairing.fails == 1


def test_only_the_tv_can_clear_a_lockout(A):
    code = A.pairing.current()[0]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(auth.MAX_FAILS):
        pair(A, wrong)
    tok = A.auth_store.issue()
    for host, h in ((PHONE_IP, phone(method="POST")),
                    (PHONE_IP, phone(tok, method="POST")),              # even paired
                    (KIOSK_IP, {"Host": "127.0.0.1:8080"}),             # local program
                    (KIOSK_IP, {"Host": "127.0.0.1:8080", "Origin": "http://hotel.test"}),
                    (KIOSK_IP, {"Host": "rebound.test:8080",            # DNS rebinding
                                "Origin": "http://rebound.test:8080"})):
        assert asgi_http(A.app, "POST", "/api/auth/code", host=host,
                         headers=h)[0] == 403
    # nor does a phone's "show the code on the TV" request
    asgi_http(A.app, "POST", "/api/auth/show-code", headers=phone(method="POST"))
    assert A.pairing.retry_after() > 0 and A.pairing.lockouts == 1


def test_pairing_from_another_site_is_refused(A):
    code = A.pairing.current()[0]
    assert pair(A, code, headers={"Host": BOX, "Origin": "http://evil.test"})[0] == 403
    assert A.pairing.fails == 0           # not even counted as an attempt


def test_code_and_pair_qr_only_for_the_tv(A):
    for path, q in (("/api/auth/code", ""), ("/api/qr/pair", "for=setup")):
        assert asgi_http(A.app, "GET", path, query=q, headers=phone(
            A.auth_store.issue()))[0] == 403
        assert asgi_http(A.app, "GET", path, query=q, host=KIOSK_IP,
                         headers={"Host": "127.0.0.1:8080",
                                  "Origin": "http://hotel.test"})[0] == 403
        assert asgi_http(A.app, "GET", path, query=q, host=KIOSK_IP,
                         headers=kiosk_get())[0] == 200


def test_pair_qr_carries_the_code_in_the_fragment(A, monkeypatch):
    made = []
    real = A.qrcode.make
    monkeypatch.setattr(A.qrcode, "make", lambda text: made.append(text) or real(text))
    monkeypatch.setattr(A, "_lan_ip", lambda: "10.0.0.7")
    code = A.pairing.current()[0]
    asgi_http(A.app, "GET", "/api/qr/pair", query="for=setup", host=KIOSK_IP,
              headers=kiosk_get())
    asgi_http(A.app, "GET", "/api/qr/pair", query="for=remote", host=KIOSK_IP,
              headers=kiosk_get())
    assert made == [f"http://192.168.4.1:8080/pair#code={code}",
                    f"http://10.0.0.7:8080/remote#code={code}"]


def test_status_for_phone_kiosk_and_pairing_off(A):
    def status(host, h):
        return json.loads(asgi_http(A.app, "GET", "/api/auth/status", host=host,
                                    headers=h)[2])
    assert status(PHONE_IP, phone()) == {"required": True, "paired": False, "retry_after": 0}
    assert status(KIOSK_IP, kiosk_get())["paired"] is True
    assert status(PHONE_IP, phone(A.auth_store.issue()))["paired"] is True
    A.cfg.require_pairing = False
    assert status(PHONE_IP, phone()) == {"required": False, "paired": True, "retry_after": 0}


def test_tv_is_told_when_the_code_is_used(A):
    q = asyncio.Queue()
    A.pair_subs.add(q)
    pair(A, A.pairing.current()[0])
    assert q.get_nowait() == {"changed": "used"}


# -- "show the code on the TV" -------------------------------------------------------
class OverlayCdp:
    def __init__(self, url):
        self.url, self.exprs, self._ws = url, [], object()

    def current_url(self):
        return self.url

    async def connect(self):
        return True

    async def _rpc(self, method, params=None):
        self.exprs.append(params["expression"])
        return {}


def show(A):
    return asgi_http(A.app, "POST", "/api/auth/show-code", headers=phone(method="POST"))


def test_phone_asks_and_the_tv_page_shows_the_code(A):
    q = asyncio.Queue()
    A.pair_subs.add(q)
    status, _, raw = show(A)
    assert status == 200 and json.loads(raw)["ok"] is True
    assert q.get_nowait() == {"show": A.SHOW_CODE_FOR}
    assert show(A)[0] == 429                  # not again straight away


def test_code_is_drawn_over_jellyfin_and_removed_once_used(A, monkeypatch):
    cdp = OverlayCdp("http://jellyfin.home.ts.net:8096/web/#/home")
    monkeypatch.setattr(A.pointer, "cdp", cdp)
    code = A.pairing.current()[0]
    assert show(A)[0] == 200
    assert json.dumps(code) in cdp.exprs[0] and A._pair_overlay_on

    async def use():
        A.pairing.attempt(code)
        await asyncio.sleep(0.01)
    asyncio.run(use())
    assert "null" in cdp.exprs[-1] and not A._pair_overlay_on


def test_code_is_never_drawn_over_another_sites_page(A, monkeypatch):
    cdp = OverlayCdp("http://hotel-portal.test/login")
    monkeypatch.setattr(A.pointer, "cdp", cdp)
    status, _, raw = show(A)
    assert status == 409 and "Home" in json.loads(raw)["error"] and cdp.exprs == []


def test_show_code_without_a_tv_page_says_so(A):
    status, _, raw = show(A)
    assert status == 409 and json.loads(raw)["ok"] is False


# -- config + CLI --------------------------------------------------------------------
@pytest.fixture
def C(tmp_path, monkeypatch):
    import config
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.yaml")
    return config


def test_pairing_is_on_by_default_and_for_old_configs(C):
    assert C.Config().require_pairing is True
    C.CONFIG_PATH.write_text("device_name: box\n")        # an upgraded box
    assert C.Config.load().require_pairing is True


@pytest.mark.parametrize("text, want, error", [
    ("require_pairing: false\n", False, False),
    ("require_pairing: true\n", True, False),
    ("require_pairing: no\n", True, True),        # only true/false
    ("require_pairing: 0\n", True, True),
])
def test_require_pairing_key(C, text, want, error):
    C.CONFIG_PATH.write_text(text)
    c = C.Config.load()
    assert c.require_pairing is want and bool(c.errors) is error


def test_require_pairing_round_trips(C):
    c = C.Config()
    c.require_pairing = False
    c.save()
    assert C.Config.load().require_pairing is False


def test_example_config_has_the_key():
    import yaml
    raw = yaml.safe_load((ROOT / "config/config.example.yaml").read_text())
    assert raw["require_pairing"] is True


def _pbconfig(tmp_path, *args):
    """Run scripts/piellybox-config against a tmp config dir; systemctl and
    python come from stubs / the test's interpreter."""
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    log = tmp_path / "systemctl.log"
    (bin_ / "systemctl").write_text(
        f"#!/bin/sh\necho \"$@\" >> {log}\n"
        "case \"$1\" in list-unit-files) echo piellybox-control.service;; "
        "is-active) exit 0;; esac\n")
    (bin_ / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for f in bin_.iterdir():
        f.chmod(0o755)
    cfg = tmp_path / "etc"
    cfg.mkdir(exist_ok=True)
    env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}",
               PIELLYBOX_CONFIG_DIR=str(cfg), HOME=str(tmp_path))
    p = subprocess.run(["bash", str(ROOT / "scripts/piellybox-config"), *args],
                       env=env, capture_output=True, text=True)
    return p, cfg, log


def test_cli_forget_phones(tmp_path):
    cfg = tmp_path / "etc"
    cfg.mkdir()
    store = auth.TokenStore(cfg / auth.TOKENS_FILE)
    tok = store.issue()
    p, _, log = _pbconfig(tmp_path, "forget-phones")
    assert p.returncode == 0, p.stderr
    assert "1" in p.stdout
    assert not auth.TokenStore(cfg / auth.TOKENS_FILE).valid(tok)
    assert ((cfg / auth.TOKENS_FILE).stat().st_mode & 0o777) == 0o600
    # the app restarts: sockets opened with the old tokens are gone too
    assert "restart piellybox-control.service" in log.read_text()


def test_cli_forget_phones_without_a_file(tmp_path):
    p, cfg, _ = _pbconfig(tmp_path, "forget-phones")
    assert p.returncode == 0, p.stderr
    assert json.loads((cfg / auth.TOKENS_FILE).read_text()) == {"devices": {}}


def test_cli_pairing_on_off(tmp_path):
    import yaml
    p, cfg, log = _pbconfig(tmp_path, "pairing")
    assert p.returncode == 0 and "on" in p.stdout
    p, cfg, log = _pbconfig(tmp_path, "pairing", "off")
    assert p.returncode == 0, p.stderr
    assert yaml.safe_load((cfg / "config.yaml").read_text())["require_pairing"] is False
    assert "restart piellybox-control.service" in log.read_text()
    p, _, _ = _pbconfig(tmp_path, "pairing")
    assert "off" in p.stdout
    p, _, _ = _pbconfig(tmp_path, "pairing", "on")
    assert yaml.safe_load((cfg / "config.yaml").read_text())["require_pairing"] is True
    p, _, _ = _pbconfig(tmp_path, "pairing", "maybe")
    assert p.returncode != 0


def test_cli_pairing_off_is_read_by_the_app(tmp_path, monkeypatch):
    import config
    p, cfg, _ = _pbconfig(tmp_path, "pairing", "off")
    monkeypatch.setattr(config, "CONFIG_DIR", cfg)
    monkeypatch.setattr(config, "CONFIG_PATH", cfg / "config.yaml")
    assert config.Config.load().require_pairing is False


# -- lifespan (#18) -----------------------------------------------------------------
def test_app_uses_a_lifespan_handler_not_on_event():
    src = (ROOT / "src/control_app/app.py").read_text()
    assert "on_event" not in src and "lifespan=_lifespan" in src


def test_lifespan_starts_and_stops_the_poller(A, monkeypatch):
    calls = []

    async def start():
        calls.append("start")

    async def stop():
        calls.append("stop")
    monkeypatch.setattr(A, "_start", start)
    monkeypatch.setattr(A, "_stop", stop)

    async def run():
        async with A._lifespan(A.app):
            assert calls == ["start"]
    asyncio.run(run())
    assert calls == ["start", "stop"]
