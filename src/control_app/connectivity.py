"""Internet connectivity probe — tells a captive portal from "no internet".

Hotel/café WiFi lets a device join, then answers every plain-HTTP request with
its own sign-in page until someone clicks through. The probe asks a well-known
URL that must answer `204 No Content` and classifies what comes back:

  full     the expected empty answer — the network is open
  portal   a redirect, a page with content, or 511: something is intercepting
  limited  an HTTP error from the far end (network up, probe target unhappy)
  none     no answer at all (no route, DNS failure, timeout)

The probe is made by the control app itself, so it needs no NetworkManager
connectivity configuration and behaves the same on every base OS.
"""
from __future__ import annotations

import urllib.error
import urllib.request

FULL, PORTAL, LIMITED, NONE = "full", "portal", "limited", "none"

DEFAULT_PROBE_URL = "http://connectivitycheck.gstatic.com/generate_204"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - urllib hook
        return None  # surface the 3xx as an HTTPError instead of following it


def classify(status: int, body: bytes = b"") -> str:
    """Map one probe answer to a connectivity level."""
    if status == 204:
        return FULL
    if status == 200:
        # some probe targets answer 200 with an empty body; a portal answers
        # 200 with its own page
        return FULL if not body.strip() else PORTAL
    if 300 <= status < 400 or status == 511:
        return PORTAL
    return LIMITED


def probe(url: str = DEFAULT_PROBE_URL, timeout: float = 3.0) -> str:
    """Probe `url` once. Never raises."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        # inside the try: a mistyped URL in config.yaml must not kill the poller
        req = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
        with opener.open(req, timeout=timeout) as r:
            return classify(r.status, r.read(512))
    except urllib.error.HTTPError as e:
        return classify(e.code)
    except Exception:  # noqa: BLE001 - URLError, timeout, reset, bad URL...
        return NONE
