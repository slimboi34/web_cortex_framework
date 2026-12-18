"""Agent surfaces, step 1 (2.11): the declarations and the manifest they make.

`@app.tool`, `@app.mcp_resource`, `@app.mcp_prompt`, `app.mcp(...)` and the
route keywords `title`, `destructive`, `open_world`, `examples`, `resource`.
"""

from __future__ import annotations

import json
from typing import Optional, TypedDict

import pytest

from webcortex import WebCortex


class Note(TypedDict):
    id: int
    title: str


def _app() -> WebCortex:
    app = WebCortex("notes", description="Notes.")

    @app.get("/notes/{id}", tool=True, tool_name="get_note", resource="notes://{id}", title="Get a note")
    def get_note(id: int) -> Note:
        """Return one note."""
        return {"id": id, "title": "t"}

    @app.tool("search_notes", read_only=True, examples=[{"query": "invoice", "limit": 5}])
    def search_notes(query: str, limit: int = 10) -> list[Note]:
        """Search notes."""
        return []

    @app.tool(destructive=False)
    def add_note(title: str) -> Note:
        """Create a note."""
        return {"id": 1, "title": title}

    @app.tool
    def touch(id: int) -> dict:
        """Touch a note."""
        return {}

    @app.mcp_resource("notes://recent", title="Recent notes", scopes=["notes:read"])
    def recent() -> list[Note]:
        """The recent notes."""
        return []

    @app.mcp_prompt("summarise_note", title="Summarise a note")
    def summarise_note(id: str, style: str = "short", tone: Optional[str] = None) -> str:
        """Ask for a summary."""
        return f"Summarise notes://{id} in a {style} paragraph."

    return app


def _route(manifest: dict, tool_name: str) -> dict:
    return next(r for r in manifest["routes"] if r["tool"].get("name") == tool_name)


def test_the_new_route_keywords_land_on_the_tool_entry():
    m = _app().manifest()
    get_note = _route(m, "get_note")
    assert get_note["tool"]["title"] == "Get a note"
    search = _route(m, "search_notes")
    assert search["method"] == "POST" and search["path"] == "/tools/search_notes"
    assert search["tool"]["read_only"] is True
    assert search["tool"]["examples"] == [{"query": "invoice", "limit": 5}]
    add = _route(m, "add_note")
    assert add["tool"]["destructive"] is False and add["path"] == "/tools/add_note"
    touch = _route(m, "touch")
    # Undeclared stays absent, so the core applies the rules.
    assert "destructive" not in touch["tool"] and "title" not in touch["tool"]
    assert touch["description"] == "Touch a note."


def test_resources_prompts_and_settings_are_in_the_manifest():
    app = _app()
    app.mcp(instructions="Search before you add.", page_size=50, mount="/mcp")
    m = app.manifest()
    assert m["mcp"] == {"instructions": "Search before you add.", "page_size": 50, "builtins": True,
                        "output_schemas": True, "mount": "/mcp"}
    by_name = {r["name"]: r for r in m["mcp_resources"]}
    assert by_name["get_note"]["uri"] == "notes://{id}"
    assert by_name["get_note"]["route_id"] == _route(m, "get_note")["id"]
    recent = by_name["recent"]
    route = next(r for r in m["routes"] if r["id"] == recent["route_id"])
    assert (route["method"], route["path"], route["scopes"]) == ("GET", "/resources/recent", ["notes:read"])
    assert route["tool"]["expose"] is False, "a resource is not a tool"
    assert recent["title"] == "Recent notes" and recent["description"] == "The recent notes."
    (prompt,) = m["mcp_prompts"]
    assert prompt["name"] == "summarise_note"
    assert prompt["arguments"] == [{"name": "id", "description": "", "required": True},
                                   {"name": "style", "description": "", "required": False},
                                   {"name": "tone", "description": "", "required": False}]
    route = next(r for r in m["routes"] if r["id"] == prompt["route_id"])
    assert (route["method"], route["path"]) == ("POST", "/prompts/summarise-note")
    # The core accepts it all.
    assert app.check()["name"] == "notes"


def test_a_manifest_without_agent_surfaces_has_the_defaults():
    m = WebCortex("bare").manifest()
    assert m["mcp"]["page_size"] == 200 and m["mcp"]["output_schemas"] is True
    assert m["mcp_resources"] == [] and m["mcp_prompts"] == []


def test_crud_tools_declare_destructive():
    app = WebCortex("crud", database="sqlite://:memory:")
    app.resource("items", fields={"id": int, "name": str}, tools=True)
    m = app.manifest()
    assert _route(m, "create_items")["tool"]["destructive"] is False
    assert _route(m, "update_items")["tool"]["destructive"] is True
    assert "destructive" not in _route(m, "delete_items")["tool"], "DELETE is destructive by rule"
    assert _route(m, "list_items")["tool"]["read_only"] is True


def test_agents_behaviours_and_flows_take_the_keywords():
    app = WebCortex("a")

    @app.tool(read_only=True)
    def look() -> dict:
        return {}

    app.agent("helper", tools=["look"], title="Helper", examples=[{"input": "hi"}])

    @app.behaviour("sweep", tools=["look"], title="Sweep", destructive=False)
    def sweep(ctx, input):
        return {}

    app.flow("chain", pipeline=["look"], title="Chain", open_world=True)
    m = app.manifest()
    assert _route(m, "helper")["tool"]["title"] == "Helper"
    assert _route(m, "helper")["tool"]["examples"] == [{"input": "hi"}]
    assert _route(m, "sweep")["tool"]["destructive"] is False
    assert _route(m, "chain")["tool"]["open_world"] is True
    app.check()


@pytest.mark.parametrize("declare, needle", [
    (lambda app: app.get("/x", resource="webcortex://mine")(lambda: {}), "reserved"),
    (lambda app: app.get("/x", resource="no scheme")(lambda: {}), "not a resource URI"),
    (lambda app: app.post("/x", resource="n://x")(lambda: {}), "needs a GET route"),
    (lambda app: app.mcp_resource("n://{+id}")(lambda id: {}), "level-1"),
    (lambda app: app.mcp_resource("n://{id}", name="n")(lambda other: {}), "must be exactly"),
    (lambda app: app.mcp_resource("n://x", name="bad name")(lambda: {}), "may contain only"),
    (lambda app: app.get("/x", tool=True, examples=[[1]])(lambda: {}), "examples[0]"),
    (lambda app: app.get("/x", tool=True, examples="query")(lambda: {}), "list of argument dicts"),
    (lambda app: app.get("/x", tool=True, destructive="yes")(lambda: {}), "True, False or None"),
    (lambda app: app.mcp(page_size=0), "page_size"),
])
def test_bad_declarations_are_refused_where_they_are_made(declare, needle):
    with pytest.raises(ValueError) as e:
        declare(WebCortex("bad"))
    assert needle in str(e.value)


def test_prompt_arguments_must_be_strings():
    app = WebCortex("p")
    with pytest.raises(ValueError, match="must be annotated str"):
        @app.mcp_prompt()
        def count(n: int) -> str:
            return ""
    with pytest.raises(ValueError, match="must be annotated str"):
        @app.mcp_prompt()
        def untyped(n) -> str:
            return ""


def test_boot_refusals_from_the_core():
    # A resource over a gated route, and two resources at one URI.
    app = WebCortex("g")

    @app.get("/r", tool=True, approval="required", resource="n://r")
    def r() -> dict:
        return {}

    with pytest.raises(ValueError, match="requires approval"):
        app.check()

    app = WebCortex("o")
    app.mcp_resource("n://same", name="a")(lambda: {})
    app.mcp_resource("n://same", name="b")(lambda: {})
    with pytest.raises(ValueError, match="overlap"):
        app.check()

    app = WebCortex("m")

    @app.get("/mcp")
    def taken() -> dict:
        return {}

    app.mcp(mount="/mcp")
    with pytest.raises(ValueError, match="collides"):
        app.check()


def test_the_manifest_is_still_json():
    assert json.loads(_app().manifest_json())["mcp_prompts"][0]["name"] == "summarise_note"
