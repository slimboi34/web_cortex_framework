"""Test an app's MCP surface in-process, with no port.

    from webcortex.testing import MCPTestClient

    def test_search():
        with MCPTestClient(app, scopes=["notes:read"]) as mcp:
            assert "search_notes" in [t["name"] for t in mcp.list_tools()]
            res = mcp.call("search_notes", query="invoice")
            assert not res.is_error and isinstance(res.data, list)
            assert mcp.call("purge_notes", older_than_days=1).error_code == "WC309"
            assert mcp.read("notes://recent").text
            assert mcp.get_prompt("summarise_note", id="3").messages

`MCPTestClient` builds the app once per ``with`` block and sends real JSON-RPC
through the same Rust MCP handler the HTTP endpoint uses, so scopes, approval
gates, output schemas and errors are exactly what a client sees. Actuators are
refused as in any in-process surface unless ``actuators=True``. Agents run
against ``WEBCORTEX_FAKE_PROVIDER=1``, or a cassette with ``mode="replay"``.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any

from .local import HANDSHAKE_VERSIONS, MODERN, LocalApp, envelope

__all__ = ["MCPTestClient", "MCPError", "ToolResult", "ResourceResult", "PromptResult", "FakeUpstream"]


class MCPError(Exception):
    """A JSON-RPC error answer: ``code`` (-32602 …) and ``data`` (with the WC code)."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data or {}

    @property
    def error_code(self) -> str | None:
        return self.data.get("code") if isinstance(self.data, dict) else None


@dataclass
class ToolResult:
    """A `tools/call` outcome. ``data`` is the tool's value (unwrapped from
    ``{"result": ...}`` under a handshake revision); ``error`` is
    ``{code, message, hint, ...}`` when ``is_error``."""

    is_error: bool
    data: Any = None
    error: dict | None = None
    text: str = ""
    content: list = field(default_factory=list)
    raw: dict = field(default_factory=dict)
    progress: list = field(default_factory=list)

    @property
    def error_code(self) -> str | None:
        return (self.error or {}).get("code")


@dataclass
class ResourceResult:
    contents: list

    @property
    def text(self) -> str | None:
        return next((c["text"] for c in self.contents if "text" in c), None)

    @property
    def blob(self) -> bytes | None:
        import base64

        raw = next((c["blob"] for c in self.contents if "blob" in c), None)
        return base64.b64decode(raw) if raw is not None else None

    @property
    def mime_type(self) -> str | None:
        return self.contents[0].get("mimeType") if self.contents else None


@dataclass
class PromptResult:
    messages: list
    description: str | None = None

    @property
    def text(self) -> str:
        return "\n".join(m["content"].get("text", "") for m in self.messages)


class MCPTestClient:
    """An MCP client for tests, backed by the app built in this process.

    Who calls: ``scopes=[...]`` (an explicit grant), ``key=`` / ``token=`` (the
    app's own authenticator), or anonymous. ``protocol`` is ``"2026-07-28"``
    (default, stateless) or a handshake revision (``"2025-06-18"`` …), for
    which ``initialize`` is sent first.
    """

    def __init__(self, app: Any, *, scopes: Any = None, key: str | None = None, token: str | None = None,
                 protocol: str = MODERN, mode: str = "live", cassette: Any = None,
                 actuators: bool = False, workers: int | None = None) -> None:
        if protocol != MODERN and protocol not in HANDSHAKE_VERSIONS:
            raise ValueError(f"protocol must be {MODERN} or one of {', '.join(HANDSHAKE_VERSIONS)}")
        self.app = app
        self.protocol = protocol
        self._opts = dict(mode=mode, cassette=cassette, actuators=actuators, workers=workers)
        self._who = dict(scopes=scopes, key=key, token=token)
        self._ids = itertools.count(1)
        self._local: LocalApp | None = None
        self.principal: dict | None = None
        self.server_info: dict | None = None

    def __enter__(self) -> "MCPTestClient":
        self._local = LocalApp(self.app, **self._opts)
        try:
            # Never from the environment: a test says who calls.
            self.principal = self._local.principal(**self._who, who="test", from_env=False)
            if self.protocol != MODERN:
                self.server_info = self.rpc("initialize", {
                    "protocolVersion": self.protocol, "capabilities": {},
                    "clientInfo": {"name": "webcortex-testing", "version": "1"}})
            else:
                self.server_info = self.rpc("server/discover")
        except BaseException:
            self._local.close()
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._local is not None:
            self._local.close()
            self._local = None

    # -- raw ------------------------------------------------------------

    def send(self, method: str, params: dict | None = None, *, progress: bool = False) -> tuple[dict, list]:
        """One request; returns ``(answer, progress_notifications)``."""
        if self._local is None:
            raise RuntimeError("use MCPTestClient as a context manager: with MCPTestClient(app) as mcp: ...")
        msg = envelope(method, params, next(self._ids), protocol=self.protocol, progress=progress)
        _, answer, notes = self._local.mcp(msg, self.principal)
        return answer, notes

    def rpc(self, method: str, params: dict | None = None) -> dict:
        """The JSON-RPC result of one request; an error answer raises :class:`MCPError`."""
        answer, _ = self.send(method, params)
        if "error" in answer:
            e = answer["error"]
            raise MCPError(e["code"], e["message"], e.get("data"))
        return answer["result"]

    def _all(self, method: str, key: str) -> list:
        items, cursor = [], None
        while True:
            result = self.rpc(method, {"cursor": cursor} if cursor else {})
            items += result[key]
            cursor = result.get("nextCursor")
            if not cursor:
                return items

    # -- tools ----------------------------------------------------------

    def list_tools(self) -> list[dict]:
        return self._all("tools/list", "tools")

    def call(self, name: str, /, **arguments: Any) -> ToolResult:
        """Call a tool. A protocol error (an unknown tool, arguments that are
        not an object) is returned as a ``ToolResult`` with ``is_error`` too."""
        answer, notes = self.send("tools/call", {"name": name, "arguments": arguments}, progress=True)
        if "error" in answer:
            e = answer["error"]
            data = e.get("data") or {}
            return ToolResult(is_error=True, error={"code": data.get("code"), "message": e["message"],
                                                    "hint": data.get("hint"), "rpc_code": e["code"]},
                              text=e["message"], raw=answer, progress=notes)
        result = answer["result"]
        structured = result.get("structuredContent")
        text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        if result.get("isError"):
            error = structured.get("error") if isinstance(structured, dict) else None
            return ToolResult(is_error=True, error=error, text=text, content=result.get("content", []),
                              raw=result, progress=notes)
        data = structured
        if self.protocol != MODERN and isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        return ToolResult(is_error=False, data=data, text=text, content=result.get("content", []),
                          raw=result, progress=notes)

    # -- resources and prompts -------------------------------------------

    def list_resources(self) -> list[dict]:
        return self._all("resources/list", "resources")

    def list_resource_templates(self) -> list[dict]:
        return self._all("resources/templates/list", "resourceTemplates")

    def read(self, uri: str) -> ResourceResult:
        return ResourceResult(self.rpc("resources/read", {"uri": uri})["contents"])

    def list_prompts(self) -> list[dict]:
        return self._all("prompts/list", "prompts")

    def get_prompt(self, name: str, /, **arguments: str) -> PromptResult:
        result = self.rpc("prompts/get", {"name": name, "arguments": arguments})
        return PromptResult(result["messages"], result.get("description"))


class FakeUpstream:
    """A fake HTTP API on 127.0.0.1 for testing a tool server (2.11), with canned answers and a
    request log. Point a declared upstream at it with ``Upstream.replace`` (tests only)::

        with FakeUpstream({"GET /v1/issues/7": {"id": 7}}) as fake:
            monkeypatch.setattr(server, "api", server.api.replace(fake.url + "/v1",
                                                                  allow_private=True, allow_http=True))
            ...
            assert fake.requests[-1]["headers"]["authorization"] == "Bearer test-token-..."

    A route's answer is a JSON value (200), ``(status, value)``, ``(status, value, headers)``
    or a callable taking the request dict and returning one of those. Unknown routes answer
    404. ``requests`` holds ``{method, path, query, headers (lower-case), body}``.
    """

    def __init__(self, routes: dict | None = None) -> None:
        self.routes = dict(routes or {})
        self.requests: list[dict] = []
        self.url = ""
        self._server: Any = None

    def __enter__(self) -> "FakeUpstream":
        import json as _json
        import threading
        import urllib.parse
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                parts = urllib.parse.urlsplit(self.path)
                request = {"method": self.command, "path": parts.path, "query": urllib.parse.parse_qs(parts.query),
                           "headers": {k.lower(): v for k, v in self.headers.items()},
                           "body": body.decode("utf-8", "replace")}
                fake.requests.append(request)
                answer = fake.routes.get(f"{self.command} {parts.path}", (404, {"error": "no such fake route"}))
                if callable(answer):
                    answer = answer(request)
                status, value, headers = 200, answer, {}
                if isinstance(answer, tuple):
                    status, value = answer[0], answer[1]
                    headers = answer[2] if len(answer) > 2 else {}
                raw = value if isinstance(value, bytes) else _json.dumps(value).encode()
                if status in (204, 304) or self.command == "HEAD":
                    raw = b""  # no body on these
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _answer

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
