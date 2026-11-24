"""Stdlib HTTP for the command line's own requests: never follows a redirect.

The CLI sends credentials (an API key, a bearer token, the operator's admin
key) to the URL it was given, and only there. ``urllib.request.urlopen``
follows a 3xx to any host and copies every header across, so a server, or
anything on the path to it, could send the credential to a third party with a
``Location`` header. Through 2.11.0's development that is what happened to
``--url`` and ``--token-env``. Here a redirect is an error that names the
origin it pointed at; nothing is sent there.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from typing import Any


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


_OPENER = urllib.request.build_opener(_RefuseRedirect)


def urlopen(req: urllib.request.Request | str, *, timeout: float) -> Any:
    """``urllib.request.urlopen`` that raises :class:`RedirectRefused` instead
    of following a redirect."""
    return _OPENER.open(req, timeout=timeout)
