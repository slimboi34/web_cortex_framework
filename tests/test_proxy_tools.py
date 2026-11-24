"""Proxy tools (2.11, standalone W11; PLAN-shared A11/W5): a zero-code tool over app.proxy takes
its path parameters as arguments, each sent as one encoded segment; a tool server's upstream
that resolves to a private address is refused (WC702) unless it says allow_private; header
secrets reach the upstream and nowhere else."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from webcortex import ToolServer, WebCortex
from webcortex.testing import MCPTestClient

KEY = "sk-proxy-header-0123456789"


@pytest.fixture
def api():
    log: list = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            log.append({"path": self.path, "x-api-key": self.headers.get("x-api-key"),
                        "authorization": self.headers.get("authorization")})
            body = json.dumps({"path": self.path, "title": "issue"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield srv.server_address[1], log
    srv.shutdown()
    srv.server_close()


def gateway(port, *, cls=WebCortex, host="127.0.0.1", allow_private=True):
    app = cls("gw")
    key = app.secret("PROXY_TEST_KEY")
    app.upstream("acme", f"http://{host}:{port}/v1", headers={"x-api-key": key}, allow_http=True,
                 allow_private=allow_private)
    app.proxy("GET", "/issues/{id}", upstream="acme", tool=True, tool_name="get_issue", read_only=True,
              open_world=True)
    app.proxy("GET", "/issues", upstream="acme", tool=True, tool_name="list_issues", read_only=True,
              open_world=True)
    return app


def test_path_parameters_are_required_string_flags(api, capsys, monkeypatch):
    port, log = api
    monkeypatch.setenv("PROXY_TEST_KEY", KEY)
    app = gateway(port)
    with MCPTestClient(app) as mcp:
        tool = next(t for t in mcp.list_tools() if t["name"] == "get_issue")
    assert tool["inputSchema"]["required"] == ["id"] and tool["inputSchema"]["properties"]["id"]["type"] == "string"
    assert app.cli(["get_issue", "--id", "7"], prog="gw") == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["result"]["path"] == "/v1/issues/7" and doc["untrusted"] is True
    assert log[-1]["x-api-key"] == KEY, "the header secret reaches the upstream"
    assert KEY not in json.dumps(doc)


@pytest.mark.parametrize("value, expected", [
    ("@evil.example", "/v1/issues/%40evil.example"),   # encoded as Python's quote(safe=""), the shared path_vars
    ("x?admin=1", "/v1/issues/x%3Fadmin%3D1"),
    ("x#frag", "/v1/issues/x%23frag"),
    ("a b", "/v1/issues/a%20b"),
])
def test_a_path_value_is_one_encoded_segment(api, monkeypatch, value, expected):
    port, log = api
    monkeypatch.setenv("PROXY_TEST_KEY", KEY)
    with MCPTestClient(gateway(port)) as mcp:
        res = mcp.call("get_issue", id=value)
    assert not res.is_error, res.error
    assert log[-1]["path"] == expected, "the request reached this upstream, as one segment, without a query"


@pytest.mark.parametrize("value", ["a/b", "..", "../admin", "..%2Fadmin"])
def test_a_slash_or_traversal_is_refused_or_kept_in_one_segment(api, monkeypatch, value):
    port, log = api
    monkeypatch.setenv("PROXY_TEST_KEY", KEY)
    with MCPTestClient(gateway(port)) as mcp:
        res = mcp.call("get_issue", id=value)
    reached = [e["path"] for e in log]
    assert all(p.startswith("/v1/issues/") and p.count("/") == 3 for p in reached), reached
    assert (res.is_error and res.error["code"] == "WC209") or len(reached) == 1


def test_a_tool_server_upstream_that_resolves_to_loopback_is_refused(api, monkeypatch):
    port, log = api
    monkeypatch.setenv("PROXY_TEST_KEY", KEY)
    app = gateway(port, cls=ToolServer, host="localhost", allow_private=False)
    with MCPTestClient(app) as mcp:
        res = mcp.call("get_issue", id="1")
    assert res.is_error and res.error["code"] == "WC702", res.error
    assert log == [], "nothing was sent"
    app = gateway(port, cls=ToolServer, host="localhost", allow_private=True)
    with MCPTestClient(app) as mcp:
        assert not mcp.call("get_issue", id="1").is_error


def test_a_tool_server_cannot_boot_with_a_private_literal_it_did_not_allow(api):
    port, _ = api
    with pytest.raises(ValueError, match="allow_private"):
        gateway(port, cls=ToolServer, allow_private=False)
