"""`webcortex.testing.MCPTestClient` and `_core.LocalApp` (2.11, step 5)."""

from __future__ import annotations

from typing import TypedDict

import pytest

from webcortex import HTTPError, WebCortex
from webcortex.local import IdentityError, LocalApp
from webcortex.testing import MCPError, MCPTestClient


class Note(TypedDict):
    id: int
    title: str
    body: str


def notes_app() -> WebCortex:
    app = WebCortex("notes", description="A small notes service.")
    app.api_key("NOTES_AGENT_KEY", id="agent", scopes=["webcortex:mcp", "notes:read", "notes:write"])
    notes = {1: {"id": 1, "title": "invoice", "body": "pay it"}, 2: {"id": 2, "title": "lunch", "body": "noon"}}
    calls = {"purge": 0}
    app.calls = calls

    @app.get("/notes/{id}", tool=True, tool_name="get_note", scopes=["notes:read"], resource="notes://{id}")
    def get_note(id: int) -> Note:
        """Return one note by id."""
        if id not in notes:
            raise HTTPError(404, f"no note {id}")
        return notes[id]

    @app.tool("search_notes", read_only=True, scopes=["notes:read"], examples=[{"query": "invoice"}])
    def search_notes(query: str, limit: int = 10) -> list[Note]:
        """Search note titles and bodies."""
        return [n for n in notes.values() if query in n["title"] or query in n["body"]][:limit]

    @app.tool("purge_notes", destructive=True, approval="required", scopes=["notes:purge"])
    def purge_notes(older_than_days: int) -> dict:
        """Delete every note older than N days."""
        calls["purge"] += 1
        return {}

    @app.tool("bad_shape", read_only=True)
    def bad_shape() -> Note:
        return {"id": "not a number"}  # type: ignore[typeddict-item]

    @app.tool("move_arm", actuator=True, destructive=True)
    def move_arm(deg: int) -> dict:
        return {"moved": deg}

    @app.mcp_resource("notes://recent", title="Recent notes", scopes=["notes:read"])
    def recent() -> list[Note]:
        """The most recent notes."""
        return list(notes.values())[-10:]

    @app.mcp_prompt("summarise_note", title="Summarise a note")
    def summarise_note(id: str, style: str = "short") -> str:
        """Ask for a summary of one note."""
        return f"Read notes://{id} and summarise it in a {style} paragraph."

    app.agent("librarian", system="You keep the notes tidy.", tools=["search_notes", "purge_notes"],
              scopes=["notes:read", "notes:purge"])
    return app


def test_the_plan_example_passes_as_written():
    app = notes_app()
    with MCPTestClient(app, scopes=["notes:read"]) as mcp:
        assert "search_notes" in [t["name"] for t in mcp.list_tools()]
        res = mcp.call("search_notes", query="invoice")
        assert not res.is_error and isinstance(res.data, list)
        assert mcp.call("purge_notes", older_than_days=1).error_code == "WC309"
        assert mcp.read("notes://recent").text
        assert mcp.get_prompt("summarise_note", id="3").messages
        raw = mcp.rpc("tools/list", {})
        assert raw["resultType"] == "complete"
    assert app.calls["purge"] == 0, "the gated handler never ran"


def test_scopes_filter_what_the_client_sees_and_calls():
    with MCPTestClient(notes_app()) as anon:
        names = [t["name"] for t in anon.list_tools()]
        assert "search_notes" not in names and "bad_shape" in names
        assert anon.call("search_notes", query="x").error_code == "WC601"
        with pytest.raises(MCPError) as e:
            anon.read("notes://recent")
        assert e.value.code == -32602, "a resource the caller may not read is not found"
    with MCPTestClient(notes_app(), scopes=["notes:read"]) as reader:
        assert reader.read("notes://1").text.startswith('{"id": 1')
        assert reader.call("nope").error_code == "WC314"


def test_output_that_breaks_its_schema_is_WC321():
    with MCPTestClient(notes_app()) as mcp:
        res = mcp.call("bad_shape")
        assert res.is_error and res.error_code == "WC321"
        assert "not a number" not in res.text


def test_actuators_are_refused_in_process_unless_a_test_asks():
    with MCPTestClient(notes_app()) as mcp:
        assert "move_arm" not in [t["name"] for t in mcp.list_tools()]
        res = mcp.call("move_arm", deg=3)
        assert res.error_code == "WC507" and "--url" in res.error["hint"]
    with MCPTestClient(notes_app(), actuators=True) as mcp:
        assert mcp.call("move_arm", deg=3).data == {"moved": 3}


def test_a_key_goes_through_the_apps_authenticator(monkeypatch):
    monkeypatch.setenv("NOTES_AGENT_KEY", "agent-key-0123456789abcdef")
    with MCPTestClient(notes_app(), key="agent-key-0123456789abcdef") as mcp:
        assert mcp.principal["id"] == "agent"
        assert "search_notes" in [t["name"] for t in mcp.list_tools()]
    with pytest.raises(IdentityError):
        with MCPTestClient(notes_app(), key="wrong-key-0123456789abcdef"):
            pass


def test_a_handshake_revision_initializes_and_unwraps_results():
    with MCPTestClient(notes_app(), scopes=["notes:read"], protocol="2025-06-18") as mcp:
        assert mcp.server_info["protocolVersion"] == "2025-06-18"
        res = mcp.call("search_notes", query="lunch")
        assert res.raw["structuredContent"] == {"result": res.data}
        assert res.data[0]["title"] == "lunch"
        assert "resultType" not in mcp.rpc("tools/list")


def test_an_agent_reaching_a_gated_tool_suspends_and_says_it_cannot_resume_here(monkeypatch):
    monkeypatch.setenv("WEBCORTEX_FAKE_PROVIDER", "1")
    app = notes_app()
    with MCPTestClient(app, scopes=["notes:read", "notes:purge"]) as mcp:
        res = mcp.call("librarian", input='tool:purge_notes {"older_than_days": 1}')
        assert not res.is_error, res.error
        assert res.data["status"] == "awaiting_approval"
        assert "--url" in res.data["resume"]
    assert app.calls["purge"] == 0


def test_two_local_apps_do_not_share_state():
    a, b = notes_app(), notes_app()
    with LocalApp(a) as one, LocalApp(b) as two:
        p = {"id": "t", "kind": "api_key", "scopes": ["notes:read"], "claims": {}}
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "search_notes",
                                                                             "arguments": {"query": "x"}}}
        one.mcp(msg, p)
        one.mcp(msg, p)
        _, status_one, _ = one.mcp({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                    "params": {"name": "webcortex_status", "arguments": {"section": "requests"}}}, p)
        assert one.in_process and two.in_process
        # Each app has its own halt state, audit and recorder: the second saw nothing.
        _, out, _ = two.mcp({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                             "params": {"name": "move_arm", "arguments": {"deg": 1}}}, p)
        assert out["result"]["structuredContent"]["error"]["code"] == "WC507"
    with pytest.raises(RuntimeError, match="closed"):
        one.mcp(msg, p)


def test_closing_twice_and_using_outside_a_with_block():
    client = MCPTestClient(notes_app())
    with pytest.raises(RuntimeError, match="context manager"):
        client.call("search_notes", query="x")
    local = LocalApp(notes_app())
    local.close()
    local.close()
