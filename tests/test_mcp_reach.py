"""Who may reach the MCP endpoint (2.11, agent surfaces step 4).

Through 2.10 `/mcp` needed `webcortex:admin` once auth was on, so every key
an MCP client held was a full admin key (SECURITY.md listed it as a known
limit). `webcortex:mcp` now reaches the endpoint and nothing else.
"""

from __future__ import annotations

import pytest

from mcp_helpers import post, rpc_legacy, serve

KEYS = {"reader": "reader-key-0123456789abcdef", "mcp": "mcp-key-0123456789abcdefgh",
        "admin": "admin-key-0123456789abcdefg", "batch": "batch-key-0123456789abcdefg"}

SOURCE = '''
from webcortex import WebCortex

app = WebCortex("reach")
app.api_key("READER_KEY", id="reader", scopes=["notes:read"])
app.api_key("MCP_KEY", id="mcpclient", scopes=["webcortex:mcp", "notes:read"])
app.api_key("ADMIN_KEY", id="admin", scopes=["webcortex:admin", "notes:read", "notes:write"])
app.cors("https://allowed.example")
app.mcp(mount="/mcp")

@app.tool(read_only=True, scopes=["notes:read"])
def read_notes() -> list:
    return ["a"]

@app.tool(destructive=False, scopes=["notes:write"])
def write_note(text: str) -> dict:
    return {"text": text}
'''

LIMITED = '''
from webcortex import WebCortex

app = WebCortex("limited")
app.api_key("BATCH_KEY", id="batch", scopes=["webcortex:mcp"])
app.rate_limit(per_second=0.01, burst=5)

@app.tool(read_only=True)
def hello() -> dict:
    return {"hi": 1}
'''


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    env = {"READER_KEY": KEYS["reader"], "MCP_KEY": KEYS["mcp"], "ADMIN_KEY": KEYS["admin"]}
    with serve(SOURCE, tmp_path_factory.mktemp("reach"), env=env) as url:
        yield url


def _h(who):
    return {"x-api-key": KEYS[who]} if who else {}


@pytest.mark.parametrize("who, status", [(None, 401), ("reader", 403), ("mcp", 200), ("admin", 200)])
def test_reaching_the_endpoint(base, who, status):
    got, _, body = rpc_legacy(base, "tools/list", headers=_h(who))
    assert got == status, body
    if status == 401:
        assert body["error"]["code"] == "WC604"
    if status == 403:
        assert body["error"]["code"] == "WC602" and "webcortex:mcp" in body["error"]["message"]


def test_the_mcp_scope_sees_only_what_its_scopes_allow(base):
    _, _, body = rpc_legacy(base, "tools/list", headers=_h("mcp"))
    names = [t["name"] for t in body["result"]["tools"]]
    assert names == ["read_notes"], "no write tool, and no built-ins (those need admin)"
    _, _, body = rpc_legacy(base, "tools/list", headers=_h("admin"))
    names = [t["name"] for t in body["result"]["tools"]]
    assert "write_note" in names and "webcortex_status" in names
    # Calling past its scopes is refused by the tool's own scope.
    _, _, body = rpc_legacy(base, "tools/call", {"name": "write_note", "arguments": {"text": "x"}}, headers=_h("mcp"))
    assert body["result"]["isError"] and body["result"]["structuredContent"]["error"]["code"] == "WC602"
    _, _, body = rpc_legacy(base, "tools/call", {"name": "webcortex_status"}, headers=_h("mcp"))
    assert body["error"]["code"] == -32602, "a built-in it cannot see is unknown"
    _, _, body = rpc_legacy(base, "resources/read", {"uri": "webcortex://status"}, headers=_h("mcp"))
    assert body["error"]["code"] == -32002
    _, _, body = rpc_legacy(base, "tools/call", {"name": "read_notes"}, headers=_h("mcp"))
    assert body["result"]["structuredContent"] == {"result": ["a"]}


@pytest.mark.parametrize("method, path", [("GET", "/_webcortex/status"), ("POST", "/_webcortex/halt"),
                                          ("GET", "/_webcortex/tools"), ("GET", "/_webcortex/audit"),
                                          ("GET", "/_webcortex/openapi.json"), ("POST", "/_webcortex/release")])
def test_the_mcp_scope_reaches_no_other_control_endpoint(base, method, path):
    status, _, body = post(base, {} if method == "POST" else None, path=path, method=method, headers=_h("mcp"))
    assert status == 403 and body["error"]["code"] == "WC602", (path, body)
    status, _, _ = post(base, {} if method == "POST" else None, path=path, method=method, headers=_h("admin"))
    assert status != 403


def test_the_mount_serves_the_same_endpoint_under_the_same_rule(base):
    status, _, body = rpc_legacy(base, "tools/list", path="/mcp", headers=_h("mcp"))
    assert status == 200 and [t["name"] for t in body["result"]["tools"]] == ["read_notes"]
    status, _, _ = rpc_legacy(base, "tools/list", path="/mcp")
    assert status == 401
    status, _, _ = rpc_legacy(base, "tools/list", path="/mcp", headers=_h("reader"))
    assert status == 403
    status, headers, _ = post(base, None, path="/mcp", method="GET", headers=_h("mcp"))
    assert status == 405


def test_a_cross_origin_browser_post_is_refused(base):
    status, _, body = rpc_legacy(base, "tools/list", headers={**_h("mcp"), "Origin": "https://evil.example"})
    assert status == 403 and body["error"]["code"] == "WC605"
    status, _, _ = rpc_legacy(base, "tools/list", headers={**_h("mcp"), "Origin": "https://allowed.example"})
    assert status == 200


def test_a_legacy_batch_costs_a_token_per_tool_call(tmp_path):
    with serve(LIMITED, tmp_path, env={"BATCH_KEY": KEYS["batch"]}) as url:
        calls = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "hello"}} for i in range(5)]
        # Five tokens: the POST pays for the first call, the other four for themselves.
        status, _, out = post(url, calls, headers=_h("batch"))
        assert status == 200 and all(not r["result"]["isError"] for r in out)
        # The bucket is empty now: the next POST is refused before it is read.
        status, _, out = post(url, calls[:1], headers=_h("batch"))
        assert status == 429


def test_a_batch_past_the_bucket_refuses_the_calls_it_cannot_pay_for(tmp_path):
    with serve(LIMITED, tmp_path, env={"BATCH_KEY": KEYS["batch"]}) as url:
        calls = [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": "hello"}} for i in range(8)]
        status, _, out = post(url, calls, headers=_h("batch"))
        assert status == 200
        codes = [r["result"]["structuredContent"].get("error", {}).get("code") for r in out]
        assert codes[:5] == [None] * 5 and codes[5:] == ["WC401"] * 3, codes
        err = out[5]["result"]["structuredContent"]["error"]
        assert err["retry_after"] >= 1
