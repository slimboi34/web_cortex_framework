"""An app built in this process for an in-process agent surface.

`LocalApp` holds one `_core.LocalApp` (the real Rust MCP handler, the real
Python bridge, no port) for the test client, the agent CLI and the stdio MCP
server. It is built once and kept until `close()`.

In-process surfaces cannot run actuators (the emergency stop that governs them
is in the served app) and cannot grant approvals (there is no control plane);
rate limits and sessions last as long as this process. See SECURITY.md:
whoever can run this process already holds the app's secrets, so scopes here
are guard rails, not a boundary.
"""

from __future__ import annotations

import getpass
import json
import os
from typing import Any

MODERN = "2026-07-28"
HANDSHAKE_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


class IdentityError(Exception):
    """A credential the app's authenticator refused (WC603)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = "WC603"
        self.message = message


class LocalApp:
    """``app`` built in this process. Use as a context manager, or call
    :meth:`close`."""

    def __init__(self, app: Any, *, workers: int | None = None, mode: str = "live",
                 cassette: Any = None, actuators: bool = False) -> None:
        from . import _core
        from ._bridge import Dispatcher, default_worker_count

        self.app = app
        count = workers or getattr(app, "workers", None) or min(default_worker_count(), 4)
        self._dispatcher = Dispatcher(app._handlers, count)
        cassette_json = cassette if cassette is None or isinstance(cassette, str) else json.dumps(cassette)
        try:
            self._core = _core.LocalApp(app.manifest_json(), self._dispatcher, count, mode=mode,
                                        cassette_json=cassette_json, actuators=actuators)
        except BaseException:
            self._dispatcher.shutdown()
            raise
        self._closed = False

    # -- identity ------------------------------------------------------

    def principal(self, *, key: str | None = None, token: str | None = None,
                  scopes: Any = None, who: str = "cli", from_env: bool = True) -> dict:
        """The principal a call runs as.

        A key or token (given, or else ``WEBCORTEX_API_KEY`` /
        ``WEBCORTEX_TOKEN`` when ``from_env``) goes through the app's own
        authenticator and the principal has exactly its scopes; one it refuses
        raises :class:`IdentityError`, never an anonymous fallback. Otherwise
        ``scopes`` is an explicit grant by the person running this process
        (``<who>:<os user>``). Otherwise anonymous, with the app's anonymous
        scopes.
        """
        if key is None and token is None and from_env:
            key = os.environ.get("WEBCORTEX_API_KEY") or None
            token = None if key else (os.environ.get("WEBCORTEX_TOKEN") or None)
        if key is not None or token is not None:
            header = self.app._auth.get("api_key_header") or "x-api-key"
            headers = {header: key} if key is not None else {"authorization": f"Bearer {token}"}
            try:
                return json.loads(self._core.authenticate(json.dumps(headers)))
            except ValueError as e:
                message = str(e).removeprefix("WC603: ")
                raise IdentityError(f"the credential was refused: {message}") from None
        if scopes is not None:
            if isinstance(scopes, str):
                scopes = [s.strip() for s in scopes.split(",") if s.strip()]
            try:
                user = getpass.getuser()
            except Exception:  # noqa: BLE001 - no user name is not a reason to fail
                user = "local"
            return {"id": f"{who}:{user}", "kind": "api_key", "scopes": list(scopes), "claims": {}}
        return json.loads(self._core.authenticate("{}"))

    # -- protocol ------------------------------------------------------

    def mcp(self, message: Any, principal: dict | None = None) -> tuple[int, Any, list]:
        """Send one JSON-RPC message (or a raw body) and return
        ``(status, answer, progress_notifications)``."""
        body = message if isinstance(message, (bytes, bytearray)) else json.dumps(message).encode()
        out = json.loads(self._core.mcp(bytes(body), json.dumps(principal) if principal else None))
        return out["status"], out["body"], out["notifications"]

    def preflight(self, name: str, arguments: dict, principal: dict | None = None) -> dict:
        return json.loads(self._core.preflight(name, json.dumps(arguments),
                                               json.dumps(principal) if principal else None))

    @property
    def in_process(self) -> bool:
        return self._core.in_process

    # -- lifetime ------------------------------------------------------

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._core.close()
        finally:
            self._dispatcher.shutdown()

    def __enter__(self) -> "LocalApp":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def envelope(method: str, params: dict | None = None, rid: Any = 1, *, protocol: str = MODERN,
             progress: bool = False) -> dict:
    """A JSON-RPC request; for 2026-07-28 the version and capabilities travel
    in ``_meta``. ``progress=True`` asks for progress with the request id as
    the token (as the official SDK does)."""
    p = dict(params or {})
    meta = dict(p.get("_meta") or {})
    if protocol == MODERN:
        meta.setdefault("io.modelcontextprotocol/protocolVersion", MODERN)
        meta.setdefault("io.modelcontextprotocol/clientCapabilities", {})
        meta.setdefault("io.modelcontextprotocol/clientInfo", {"name": "webcortex", "version": _version()})
    if progress:
        meta["progressToken"] = rid
    if meta:
        p["_meta"] = meta
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": p}


def _version() -> str:
    from . import __version__

    return __version__
