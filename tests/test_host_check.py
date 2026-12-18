"""The Host check and tools-only serving (2.11, standalone W8; PLAN-shared T7, W3, W4).

On a loopback bind of a tool server the Host header must name this machine, so a page that
rebinds its own name to 127.0.0.1 is refused (WC731) before routing and before the
cross-origin check; and a tool server serves only MCP (and health) over HTTP."""
from __future__ import annotations

import json
import socket

import pytest

from mcp_helpers import serve

TOOLS = '''
from webcortex import ToolServer
app = ToolServer("acme")

@app.tool(read_only=True)
def ping() -> str:
    """Ping."""
    return "pong"
'''

PLAIN = '''
from webcortex import WebCortex
app = WebCortex("web", allowed_hosts=__ALLOWED__)

@app.tool(read_only=True)
def ping() -> str:
    """Ping."""
    return "pong"
'''

CALL = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "ping", "arguments": {}}}).encode()


def raw(port: int, method: str, path: str, headers: list[tuple[str, str]], body: bytes = b"") -> tuple[int, bytes]:
    lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in headers]
    lines += [f"Content-Length: {len(body)}", "Connection: close", "", ""]
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall("\r\n".join(lines).encode() + body)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), rest


JSON = [("Content-Type", "application/json"), ("Accept", "application/json")]


@pytest.fixture(scope="module")
def tool_server(tmp_path_factory):
    directory = tmp_path_factory.mktemp("hostcheck")
    with serve(TOOLS, directory) as base:
        yield int(base.rsplit(":", 1)[1])


@pytest.mark.parametrize("headers, status", [
    ([("Host", "evil.example:PORT")], 403),
    ([("Host", "evil.example:PORT"), ("Origin", "http://evil.example:PORT")], 403),
    ([("Host", "localhost.evil.example:PORT")], 403),
    ([("Host", "127.0.0.1.nip.io:PORT")], 403),
    ([("Host", "localhost:PORT"), ("Host", "evil.example")], 403),
    ([], 403),
    ([("Host", "127.0.0.1:PORT")], 200),
    ([("Host", "localhost:PORT")], 200),
    ([("Host", "LOCALHOST")], 200),
])
def test_the_host_matrix_on_a_loopback_tool_server(tool_server, headers, status):
    port = tool_server
    headers = [(k, v.replace("PORT", str(port))) for k, v in headers]
    got, body = raw(port, "POST", "/_webcortex/mcp", headers + JSON, CALL)
    assert got == status, body
    if status == 403:
        assert json.loads(body)["error"]["code"] == "WC731" and b"pong" not in body
    else:
        assert b"pong" in body


def test_a_rebinding_page_cannot_open_a_websocket_or_preflight_either(tool_server):
    port = tool_server
    evil = [("Host", f"evil.example:{port}"), ("Origin", f"http://evil.example:{port}")]
    assert raw(port, "OPTIONS", "/_webcortex/mcp", evil + [("Access-Control-Request-Method", "POST")])[0] == 403
    upgrade = evil + [("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Version", "13"),
                      ("Sec-WebSocket-Key", "dGhlIHNhbXBsZSBub25jZQ==")]
    assert raw(port, "GET", "/_webcortex/mcp", upgrade)[0] == 403


@pytest.mark.parametrize("method, path", [
    ("POST", "/tools/ping"), ("GET", "/_webcortex/status"), ("GET", "/_webcortex/traces"),
    ("GET", "/_webcortex/audit"), ("GET", "/_webcortex/openapi.json"), ("POST", "/_webcortex/halt"),
    ("GET", "/"), ("GET", "/nope"),
])
def test_a_tool_server_serves_only_mcp(tool_server, method, path):
    port = tool_server
    status, body = raw(port, method, path, [("Host", f"127.0.0.1:{port}")] + JSON, b"{}" if method == "POST" else b"")
    assert status == 404 and json.loads(body)["error"]["code"] == "WC201"


def test_health_and_mcp_list_are_served_without_the_builtins(tool_server):
    port = tool_server
    assert raw(port, "GET", "/_webcortex/health", [("Host", f"localhost:{port}")])[0] == 200
    lst = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    status, body = raw(port, "POST", "/_webcortex/mcp", [("Host", f"localhost:{port}")] + JSON, lst)
    names = [t["name"] for t in json.loads(body)["result"]["tools"]]
    assert status == 200 and names == ["ping"]


def test_a_plain_app_checks_host_only_when_it_lists_allowed_hosts(tmp_path):
    with serve(PLAIN.replace("__ALLOWED__", "None"), tmp_path) as base:
        port = int(base.rsplit(":", 1)[1])
        # A reverse proxy on this machine may pass any Host through: unchanged for an ordinary app.
        assert raw(port, "POST", "/_webcortex/mcp", [("Host", "app.example.com")] + JSON, CALL)[0] == 200
        assert raw(port, "POST", "/tools/ping", [("Host", "app.example.com")] + JSON, b"{}")[0] == 200
    (tmp_path / "b").mkdir()
    with serve(PLAIN.replace("__ALLOWED__", "['app.internal']"), tmp_path / "b") as base:
        port = int(base.rsplit(":", 1)[1])
        assert raw(port, "POST", "/_webcortex/mcp", [("Host", "app.internal:1")] + JSON, CALL)[0] == 200
        assert raw(port, "POST", "/_webcortex/mcp", [("Host", "evil.example")] + JSON, CALL)[0] == 403
        assert raw(port, "POST", "/tools/ping", [("Host", "localhost")] + JSON, b"{}")[0] == 200
