"""MCP protocol eras over a real socket (2.11, agent surfaces step 3).

The stateless 2026-07-28 form (version in `_meta`, routing headers, cache
hints, `resultType`) and the `initialize` handshake of the four older
revisions, on one endpoint; resources, templates, prompts and pagination.
"""

from __future__ import annotations

import pytest

from mcp_helpers import MODERN, header_value, modern, modern_headers, post, rpc_legacy, rpc_modern, serve

SOURCE = '''
from webcortex import WebCortex, HTTPError

app = WebCortex("proto", description="Protocol test app.")
app.mcp(page_size=200)

for i in range(450):
    app.static("GET", f"/t/{i}", {"i": i}, tool=True, tool_name=f"t{i:03d}", read_only=True)

@app.tool(read_only=True)
def numbers() -> list[int]:
    """Some numbers."""
    return [1, 2, 3]

@app.mcp_resource("notes://recent", title="Recent")
def recent() -> list[str]:
    """Recent notes."""
    return ["a", "b"]

@app.mcp_resource("notes://{id}", name="note", mime_type="text/plain")
def note(id: str) -> str:
    """One note."""
    if id == "missing":
        raise HTTPError(404, "no such note")
    return f"note {id}"

@app.mcp_resource("blobs://logo", name="logo", mime_type="image/png")
def logo() -> bytes:
    return b"\\x89PNG\\r\\n"

@app.mcp_prompt("summarise", title="Summarise")
def summarise(id: str, style: str = "short") -> str:
    """Ask for a summary."""
    return f"Summarise notes://{id} in a {style} paragraph."

@app.mcp_prompt("chat")
def chat(topic: str) -> list:
    return [{"role": "user", "content": f"Tell me about {topic}"},
            {"role": "assistant", "content": "Sure."}]

@app.mcp_prompt("broken")
def broken() -> list:
    return [{"role": "system", "content": "nope"}]
'''


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    with serve(SOURCE, tmp_path_factory.mktemp("proto")) as url:
        yield url


def _ok(status, body):
    assert status == 200, body
    assert "error" not in body, body
    return body["result"]


# ---------------------------------------------------------------- the modern era


def test_discover_names_the_revision_and_carries_the_cache_hints(base):
    result = _ok(*rpc_modern(base, "server/discover")[::2])
    assert result["resultType"] == "complete"
    assert result["supportedVersions"] == [MODERN]
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert result["capabilities"]["resources"] == {"listChanged": False, "subscribe": False}
    assert result["capabilities"]["prompts"] == {"listChanged": False}
    assert result["instructions"] == "Protocol test app."
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "proto"
    assert result["ttlMs"] > 0 and result["cacheScope"] == "public"
    # A probe without the envelope (a stdio client checking the era) is answered too.
    assert _ok(*rpc_legacy(base, "server/discover")[::2])["supportedVersions"] == [MODERN]


def test_modern_lists_are_paged_with_cache_hints(base):
    names, cursor, pages = [], None, 0
    while True:
        params = {"cursor": cursor} if cursor else {}
        result = _ok(*rpc_modern(base, "tools/list", params)[::2])
        pages += 1
        assert result["resultType"] == "complete" and result["cacheScope"] == "public" and result["ttlMs"] > 0
        names += [t["name"] for t in result["tools"]]
        cursor = result.get("nextCursor")
        if not cursor:
            break
    # 451 app tools in manifest order, then the built-ins (no auth: anyone may observe).
    assert pages == 3 and len(names) == len(set(names)) == 454
    assert names[:2] == ["t000", "t001"] and names[450] == "numbers", "manifest order"
    assert names[451:] == ["webcortex_status", "webcortex_explain", "webcortex_trace"]


def test_a_stale_or_forged_cursor_is_refused(base):
    status, _, body = rpc_modern(base, "tools/list", {"cursor": "not-a-cursor"})
    assert status == 400 and body["error"]["code"] == -32602
    status, _, body = rpc_legacy(base, "tools/list", {"cursor": "not-a-cursor"})
    assert status == 200 and body["error"]["code"] == -32602, "the handshake era keeps 200"


def test_structured_content_and_output_schema_follow_the_era(base):
    result = _ok(*rpc_modern(base, "tools/call", {"name": "numbers", "arguments": {}})[::2])
    assert result["structuredContent"] == [1, 2, 3] and result["isError"] is False
    assert result["resultType"] == "complete" and "ttlMs" not in result
    legacy = _ok(*rpc_legacy(base, "tools/call", {"name": "numbers", "arguments": {}})[::2])
    assert legacy["structuredContent"] == {"result": [1, 2, 3]}
    assert "resultType" not in legacy and "_meta" not in legacy

    def schema(rpc):
        cursor = None
        while True:
            result = _ok(*rpc(base, "tools/list", {"cursor": cursor} if cursor else {})[::2])
            for t in result["tools"]:
                if t["name"] == "numbers":
                    return t["outputSchema"]
            cursor = result["nextCursor"]

    assert schema(rpc_modern)["type"] == "array"
    wrapped = schema(rpc_legacy)
    assert wrapped["type"] == "object" and wrapped["properties"]["result"]["type"] == "array"


@pytest.mark.parametrize("change, expect", [
    ({"MCP-Protocol-Version": None}, "MCP-Protocol-Version"),
    ({"MCP-Protocol-Version": "2025-06-18"}, "MCP-Protocol-Version"),
    ({"Mcp-Method": "tools/list"}, "Mcp-Method"),
    ({"Mcp-Method": None}, "Mcp-Method"),
    ({"Mcp-Name": "t001"}, "Mcp-Name"),
    ({"Mcp-Name": None}, "Mcp-Name"),
    ({"Mcp-Name": "=?base64?bm90LWl0?="}, "Mcp-Name"),
])
def test_routing_headers_must_match_the_body(base, change, expect):
    body = modern("tools/call", {"name": "t000", "arguments": {}})
    headers = modern_headers(body)
    for k, v in change.items():
        if v is None:
            headers.pop(k, None)
        else:
            headers[k] = v
    status, _, out = post(base, body, headers=headers)
    assert status == 400, out
    assert out["error"]["code"] == -32020 and out["error"]["data"]["code"] == "WC221"
    assert expect in out["error"]["message"]


def test_a_base64_mcp_name_is_decoded_before_comparing(base):
    status, _, out = rpc_modern(base, "resources/read", {"uri": "notes://café"})
    result = _ok(status, out)
    assert result["contents"][0]["text"] == "note café"
    # The header really was the encoded form.
    assert modern_headers(modern("resources/read", {"uri": "notes://café"}))["Mcp-Name"] == header_value("notes://café")
    assert header_value("notes://café").startswith("=?base64?")


def test_an_unknown_revision_gets_the_supported_list(base):
    body = modern("tools/list")
    body["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] = "2099-01-01"
    status, _, out = post(base, body, headers={"MCP-Protocol-Version": "2099-01-01", "Mcp-Method": "tools/list"})
    assert status == 400
    assert out["error"]["code"] == -32022 and out["error"]["data"]["requested"] == "2099-01-01"
    assert out["error"]["data"]["supported"] == [MODERN, "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
    assert out["error"]["data"]["code"] == "WC220"


def test_a_modern_request_must_carry_client_capabilities(base):
    body = modern("tools/list")
    del body["params"]["_meta"]["io.modelcontextprotocol/clientCapabilities"]
    status, _, out = post(base, body, headers=modern_headers(body))
    assert status == 400 and out["error"]["code"] == -32602


def test_unknown_methods_are_404_in_the_modern_era_and_200_before(base):
    status, _, out = rpc_modern(base, "logging/setLevel", {"level": "info"})
    assert status == 404 and out["error"]["code"] == -32601
    assert "tools/list" in out["error"]["data"]["hint"]
    status, _, out = rpc_legacy(base, "logging/setLevel", {"level": "info"})
    assert status == 200 and out["error"]["code"] == -32601


def test_a_modern_batch_is_refused_and_a_legacy_one_answered(base):
    status, _, out = post(base, [modern("tools/list", rid=1), modern("tools/list", rid=2)],
                          headers={"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"})
    assert status == 400 and out["error"]["code"] == -32600
    status, _, out = post(base, [{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                 {"jsonrpc": "2.0", "id": 2, "method": "ping"}])
    assert status == 200 and [r["id"] for r in out] == [1, 2]


def test_ping_is_answered_in_both_eras(base):
    assert _ok(*rpc_modern(base, "ping")[::2])["resultType"] == "complete"
    assert _ok(*rpc_legacy(base, "ping")[::2]) == {}


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_get_and_delete_on_the_endpoint_are_405(base, method):
    status, headers, out = post(base, None, method=method)
    assert status == 405
    assert {k.lower(): v for k, v in headers.items()}["allow"] == "POST"
    assert out["error"]["code"] == "WC202"


# ---------------------------------------------------------------- the handshake era


@pytest.mark.parametrize("asked, answered", [
    ("2025-11-25", "2025-11-25"), ("2025-06-18", "2025-06-18"), ("2025-03-26", "2025-03-26"),
    ("2024-11-05", "2024-11-05"), ("2099-01-01", "2025-11-25"), (MODERN, "2025-11-25"),
])
def test_initialize_negotiates_a_handshake_revision(base, asked, answered):
    result = _ok(*rpc_legacy(base, "initialize", {"protocolVersion": asked, "capabilities": {},
                                                    "clientInfo": {"name": "t", "version": "1"}})[::2])
    assert result["protocolVersion"] == answered
    assert result["serverInfo"] == {"name": "proto", "version": "0.1.0"}
    assert "resultType" not in result


# ---------------------------------------------------------------- resources and prompts


def test_resources_and_templates_are_listed_and_read(base):
    for rpc in (rpc_modern, rpc_legacy):
        listed = _ok(*rpc(base, "resources/list")[::2])["resources"]
        assert [r["uri"] for r in listed] == ["notes://recent", "blobs://logo", "webcortex://status", "webcortex://errors"]
        assert listed[0]["title"] == "Recent" and listed[0]["description"] == "Recent notes."
        templates = _ok(*rpc(base, "resources/templates/list")[::2])["resourceTemplates"]
        assert templates == [{"uriTemplate": "notes://{id}", "name": "note", "mimeType": "text/plain",
                              "description": "One note."}]
    result = _ok(*rpc_modern(base, "resources/read", {"uri": "notes://recent"})[::2])
    assert result["contents"] == [{"uri": "notes://recent", "mimeType": "application/json", "text": '["a", "b"]'}]
    assert result["ttlMs"] == 0, "resource contents are live data"
    blob = _ok(*rpc_modern(base, "resources/read", {"uri": "blobs://logo"})[::2])["contents"][0]
    assert blob["mimeType"] == "image/png" and blob["blob"] == "iVBORw0K"


def test_a_template_variable_is_percent_decoded_exactly_once(base):
    out = _ok(*rpc_modern(base, "resources/read", {"uri": "notes://a%2520b"})[::2])
    assert out["contents"][0]["text"] == "note a%20b"
    out = _ok(*rpc_modern(base, "resources/read", {"uri": "notes://a%20b"})[::2])
    assert out["contents"][0]["text"] == "note a b"


def test_resource_not_found_differs_by_era(base):
    status, _, out = rpc_modern(base, "resources/read", {"uri": "nothing://here"})
    assert status == 400 and out["error"]["code"] == -32602 and out["error"]["data"]["uri"] == "nothing://here"
    status, _, out = rpc_legacy(base, "resources/read", {"uri": "nothing://here"})
    assert status == 200 and out["error"]["code"] == -32002
    # A handler's own 404 is "not found" too.
    status, _, out = rpc_legacy(base, "resources/read", {"uri": "notes://missing"})
    assert out["error"]["code"] == -32002


def test_prompts_are_listed_and_rendered(base):
    prompts = _ok(*rpc_modern(base, "prompts/list")[::2])["prompts"]
    by_name = {p["name"]: p for p in prompts}
    assert by_name["summarise"]["arguments"] == [{"name": "id", "required": True},
                                                 {"name": "style", "required": False}]
    assert by_name["summarise"]["title"] == "Summarise"
    got = _ok(*rpc_modern(base, "prompts/get", {"name": "summarise", "arguments": {"id": "3"}})[::2])
    assert got["messages"] == [{"role": "user", "content": {"type": "text",
                                                            "text": "Summarise notes://3 in a short paragraph."}}]
    assert got["description"] == "Ask for a summary." and got["resultType"] == "complete"
    got = _ok(*rpc_legacy(base, "prompts/get", {"name": "chat", "arguments": {"topic": "bees"}})[::2])
    assert [m["role"] for m in got["messages"]] == ["user", "assistant"]
    status, _, out = rpc_legacy(base, "prompts/get", {"name": "broken"})
    assert out["error"]["data"]["code"] == "WC308"
    status, _, out = rpc_modern(base, "prompts/get", {"name": "nope"})
    assert status == 400 and out["error"]["code"] == -32602
    status, _, out = rpc_legacy(base, "prompts/get", {"name": "summarise", "arguments": {}})
    assert out["error"]["code"] == -32602 and out["error"]["data"]["code"] == "WC206"
    status, _, out = rpc_legacy(base, "prompts/get", {"name": "summarise", "arguments": {"id": 3}})
    assert out["error"]["data"]["code"] == "WC206", "prompt arguments are strings"
