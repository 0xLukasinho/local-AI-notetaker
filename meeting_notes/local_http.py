"""Who may talk to the extension's localhost listeners.

Browsers send an `Origin` header on every cross-site POST, including the
`text/plain` kind that skips the CORS preflight. Without this check any web
page open in Chrome could post fake Meet presence (which starts a recording)
or fake speaker names to 127.0.0.1. Only the Meet page (the content script's
fallback fetch) and Chrome extensions (the service worker) are accepted.
Requests with no Origin come from local programs, not web pages.
"""

MEET_ORIGIN = "https://meet.google.com"


def origin_allowed(headers):
    origin = (headers.get("Origin") or "").strip()
    if not origin:
        return True
    if origin == MEET_ORIGIN:
        return True
    return origin.startswith("chrome-extension://")


def host_allowed(headers):
    """Loopback Host only, so a rebinding DNS name cannot reach us."""
    host = (headers.get("Host") or "").split(":")[0].lower()
    return host in ("127.0.0.1", "localhost", "")
