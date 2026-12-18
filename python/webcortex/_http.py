"""Stdlib HTTP for the command line's own requests: never follows a redirect.

The CLI sends credentials (an API key, a bearer token, the operator's admin
key) to the URL it was given, and only there. ``urllib.request.urlopen``
follows a 3xx to any host and copies every header across, so a server, or
anything on the path to it, could send the credential to a third party with a
``Location`` header. Through 2.11.0's development that is what happened to
``--url`` and ``--token-env``. Here a redirect is an error that names the
origin it pointed at; nothing is sent there.

Review round 1 added: proxy environment variables (``HTTP_PROXY``...) are
ignored, so a bearer token never goes to a proxy, even for 127.0.0.1; a
credential is not sent over plain http to another machine without
``--insecure-http``; errors name the URL without its user information or query
(:func:`display`); and a response is read up to :data:`MAX_RESPONSE` bytes.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from typing import Any


#: The most a response to the command line's own requests may hold (64 MiB).
MAX_RESPONSE = 64 * 1024 * 1024


class ResponseTooLarge(Exception):
    """A response over :data:`MAX_RESPONSE`."""


def display(url: str) -> str:
    """``url`` for a message: scheme, host, port and path; never user information
    (a password), a query (``?token=``) or a fragment."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "an unparsable address"
    return origin(url) + (parts.path or "")


def is_loopback_url(url: str) -> bool:
    import ipaddress

    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def plain_http_refusal(url: str, *, credentials: bool, insecure: bool) -> str | None:
    """Why a credential must not go to ``url`` (plain http to another machine), or ``None``."""
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
    except ValueError:
        return None
    if scheme != "http" or not credentials or insecure or is_loopback_url(url):
        return None
    return (f"refusing to send a credential over plain http to {origin(url)}: anyone on the path could read it. "
            "Use https, or pass --insecure-http (WEBCORTEX_INSECURE_HTTP=1) if this network is yours")


def read_capped(res: Any, limit: int | None = None) -> bytes:
    """The body of ``res``, refusing one over ``limit`` bytes (default :data:`MAX_RESPONSE`;
    read at most ``limit + 1``)."""
    limit = MAX_RESPONSE if limit is None else limit
    data = res.read(limit + 1)
    if len(data) > limit:
        raise ResponseTooLarge(f"the response is over {limit // (1024 * 1024)} MiB; not read")
    return data


def origin(url: str) -> str:
    """``scheme://host[:port]`` of ``url``, without user information, path or query."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "an unparsable address"
    return f"{parts.scheme}://{host}{port}" if parts.scheme else "a relative address"


class RedirectRefused(urllib.error.URLError):
    """The server answered with a redirect, which is not followed.

    A subclass of ``URLError``, so callers that report an unreachable URL
    report this too; :attr:`location` is where it pointed."""

    def __init__(self, location: str, status: int) -> None:
        self.location = location
        self.status = status
        super().__init__(f"it answered {status}, a redirect to {origin(location)}, which is not followed "
                         "(credentials go only to the URL given)")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        try:
            fp.close()
        except Exception:  # noqa: BLE001 - closing the redirect body is best effort
            pass
        raise RedirectRefused(newurl, code)


# ProxyHandler({}): HTTP_PROXY / HTTPS_PROXY / ALL_PROXY are not consulted (the
# credential would go to the proxy); the URL given is the only place it goes.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirect)


def urlopen(req: urllib.request.Request | str, *, timeout: float) -> Any:
    """``urllib.request.urlopen`` that raises :class:`RedirectRefused` instead
    of following a redirect."""
    return _OPENER.open(req, timeout=timeout)
