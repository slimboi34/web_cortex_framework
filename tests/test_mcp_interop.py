"""The official Python MCP SDK against WebCortex's MCP server (2.11).

The tests run once per transport the SDK ships (stdio, Streamable HTTP)
and once per protocol era: 2026-07-28 through `ClientSession.discover()`
(or `mcp.Client(mode="auto")`, which must not fall back), and the
`initialize` handshake through `ClientSession.initialize()` (or
`mode="legacy"`; the SDK offers 2025-11-25). The SDK validates every result
against the revision it negotiated, and every structured result against the
tool's `outputSchema`, so a passing test means the SDK accepted what the
server sent.

The app carries an API key, which the SDK's HTTP client sends; a second
fixture serves it with no authentication, where the built-in webcortex_*
tools and resources are listed too. Each test owns its server, a
subprocess with cwd=tmp_path. Timing assertions use grace periods, never
equal deadlines.
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

mcp = pytest.importorskip("mcp")

import anyio
import httpx2
import mcp_types as types
from mcp import ClientSession, MCPError, StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp_helpers import serve
from webcortex.errors import code_for_status

MODERN = "2026-07-28"
HANDSHAKE = "2025-11-25"
KEY = "interop-key-0123456789abcdef"

SOURCE = '''
import time
from pathlib import Path
from typing import TypedDict

from webcortex import HTTPError, WebCortex

app = WebCortex("interop", description="SDK interop test app.")
app.mcp(page_size=2)
# A key, so a legacy notifications/cancelled over HTTP comes from someone:
# the server honours it only from the caller that made the call.
app.api_key("IOP_KEY", id="sdk", scopes=["webcortex:mcp"])


class Note(TypedDict):
    id: int
    title: str


@app.tool(read_only=True)
def numbers() -> list[int]:
    """Some numbers."""
    return [1, 2, 3]


@app.tool(read_only=True)
def get_note(id: int) -> Note:
    """One note, typed."""
    return {"id": id, "title": f"note {id}"}


@app.tool(read_only=True)
def refuse(reason: str = "no") -> dict:
    """Always fails."""
    raise HTTPError(409, f"refused: {reason}")


@app.tool(read_only=True)
def tick(file: str = "ticks.txt") -> dict:
    """Append one tick to a file."""
    with Path(file).open("a") as f:
        f.write("x")
    return {}


@app.behaviour("spin", tools=["tick"])
def spin(ctx, input):
    n = int(input.get("n", 3))
    for i in range(n):
        ctx.call("tick", file="spin.txt")
        ctx.progress(i + 1, n, f"tick {i + 1}")
    return {"ticks": n}


@app.behaviour("crawl", tools=["tick"])
def crawl(ctx, input):
    for _ in range(1500):
        ctx.call("tick", file=input["file"])
        time.sleep(0.02)
    return {"done": True}


app.agent("helper", system="help", tools=["tick"], max_steps=5)


@app.mcp_resource("notes://recent", title="Recent")
def recent() -> list[str]:
    """Recent notes."""
    return ["a", "b"]


@app.mcp_resource("notes://{id}", name="note", mime_type="text/plain")
def note(id: str) -> str:
    """One note."""
    return f"note {id}"


@app.mcp_prompt("summarise", title="Summarise")
def summarise(id: str, style: str = "short") -> str:
    """Ask for a summary."""
    return f"Summarise notes://{id} in a {style} paragraph."
'''

#: The same app with no authentication configured: an open endpoint, where
#: the built-in webcortex_* tools and resources are listed to anyone.
OPEN_SOURCE = SOURCE.replace('app.api_key("IOP_KEY", id="sdk", scopes=["webcortex:mcp"])', "")
assert OPEN_SOURCE != SOURCE

TOOLS = {"numbers", "get_note", "refuse", "tick", "spin", "crawl", "helper"}
BUILTIN_TOOLS = {"webcortex_status", "webcortex_explain", "webcortex_trace"}
ENV = {"WEBCORTEX_LOG": "warn", "WEBCORTEX_FAKE_PROVIDER": "1", "IOP_KEY": KEY}
ERAS = [("stdio", "modern"), ("stdio", "legacy"), ("http", "modern"), ("http", "legacy")]


class Endpoint:
    """One server under test: a transport, an era, the app's directory, and
    the key the HTTP client sends (none to an open server, which refuses an
    unrecognised key rather than reading it as anonymous)."""

    def __init__(self, transport: str, era: str, directory: Path, base: str | None = None,
                 key: str | None = KEY):
        self.transport, self.era, self.dir, self.base, self.key = transport, era, directory, base, key

    @property
    def modern(self) -> bool:
        return self.era == "modern"

    @asynccontextmanager
    async def transport_streams(self):
        """The SDK transport for this endpoint, entered: (read, write)."""
        if self.transport == "stdio":
            # The SDK's stdio client passes only a handful of variables on; the
            # rest of what the child needs is given explicitly.
            env = {k: v for k, v in os.environ.items() if not k.startswith("WEBCORTEX_")}
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "webcortex.cli", "mcp", "serve", "api.py", "--stdio"],
                cwd=str(self.dir), env={**env, **ENV})
            with (self.dir / "stdio.err").open("a") as errlog:
                async with stdio_client(params, errlog=errlog) as streams:
                    yield streams
        else:
            headers = {"x-api-key": self.key} if self.key else None
            async with (
                httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30, read=120)) as http,
                streamable_http_client(self.base + "/_webcortex/mcp", http_client=http) as streams,
            ):
                yield streams

    @asynccontextmanager
    async def connect(self):
        """An entered ClientSession, negotiated in this endpoint's era: (session, result)."""
        async with (
            self.transport_streams() as (read, write),
            ClientSession(read, write, read_timeout_seconds=60) as session,
        ):
            result = await (session.discover() if self.modern else session.initialize())
            yield session, result

    @asynccontextmanager
    async def client(self):
        """The SDK's high-level `mcp.Client`: mode="auto" for the modern era (it
        must not fall back), mode="legacy" for the handshake."""
        async with self.transport_streams() as streams:

            @asynccontextmanager
            async def already_open():
                yield streams

            async with mcp.Client(already_open(), mode="auto" if self.modern else "legacy",
                                  read_timeout_seconds=60) as client:
                yield client

    def ticks(self, name: str) -> int:
        p = self.dir / name
        return len(p.read_text()) if p.exists() else 0

    def run(self, body) -> None:
        """Drive one async test body to completion, bounded."""

        async def bounded():
            with anyio.fail_after(120):
                await body()

        anyio.run(bounded)


def _endpoint(request, tmp_path, source, key):
    transport, era = request.param
    if transport == "stdio":
        (tmp_path / "api.py").write_text(source, encoding="utf-8")
        yield Endpoint(transport, era, tmp_path, key=key)
    else:
        with serve(source, tmp_path, env=ENV) as base:
            yield Endpoint(transport, era, tmp_path, base, key=key)


@pytest.fixture(params=ERAS, ids=lambda p: f"{p[0]}-{p[1]}")
def endpoint(request, tmp_path):
    """The app with an API key (the SDK's HTTP client sends it)."""
    yield from _endpoint(request, tmp_path, SOURCE, KEY)


@pytest.fixture(params=ERAS, ids=lambda p: f"{p[0]}-{p[1]}")
def open_endpoint(request, tmp_path):
    """The app with no authentication at all."""
    yield from _endpoint(request, tmp_path, OPEN_SOURCE, None)


async def all_pages(list_page) -> tuple[list, list]:
    """Walk a paged list method with the SDK's cursor: (every item, every page)."""
    items, pages, cursor = [], [], None
    while True:
        page = await list_page(params=types.PaginatedRequestParams(cursor=cursor) if cursor else None)
        pages.append(page)
        items += _page_items(page)
        cursor = page.next_cursor
        if not cursor:
            return items, pages


def _page_items(page) -> list:
    for field in ("tools", "resources", "resource_templates", "prompts"):
        if hasattr(page, field):
            return getattr(page, field)
    raise AssertionError(f"not a list result: {page!r}")


async def all_tools(session: ClientSession) -> list[types.Tool]:
    """List every page, so the SDK holds each tool's outputSchema and checks
    `call_tool` results against it (it lists only page one on its own)."""
    tools, _ = await all_pages(session.list_tools)
    return tools


# ---------------------------------------------------------------- negotiation


def test_the_sdk_negotiates_the_era_it_asks_for(endpoint):
    async def body():
        async with endpoint.connect() as (session, result):
            assert session.server_info is not None and session.server_info.name == "interop"
            assert session.instructions == "SDK interop test app."
            caps = session.server_capabilities
            assert caps.tools is not None and caps.resources is not None and caps.prompts is not None
            if endpoint.modern:
                assert isinstance(result, types.DiscoverResult)
                assert result.supported_versions == [MODERN]
                assert session.protocol_version == MODERN and session.initialize_result is None
            else:
                assert isinstance(result, types.InitializeResult)
                assert result.protocol_version == HANDSHAKE == session.protocol_version
                assert session.discover_result is None

    endpoint.run(body)


# ---------------------------------------------------------------- tools


def test_tools_are_listed_across_pages(endpoint):
    async def body():
        async with endpoint.connect() as (session, _):
            tools, pages = await all_pages(session.list_tools)
            names = [t.name for t in tools]
            assert sorted(names) == sorted(TOOLS), names
            assert [len(p.tools) for p in pages] == [2, 2, 2, 1], "page_size=2 over seven tools"
            if endpoint.modern:
                # The SDK reads the 2026-07-28 cache hints; a keyed app's lists are private.
                assert all(p.ttl_ms == 300_000 and p.cache_scope == "private" for p in pages)
            schemas = {t.name: t.output_schema for t in tools}
            if endpoint.modern:
                assert schemas["numbers"]["type"] == "array"
            else:
                # Before 2026-07-28 an output schema has an object root.
                assert schemas["numbers"]["type"] == "object"
                assert schemas["numbers"]["properties"]["result"]["type"] == "array"
            assert schemas["get_note"]["type"] == "object"
            assert set(schemas["get_note"]["properties"]) == {"id", "title"}
            # A cursor the server never issued is a protocol error the SDK raises.
            with pytest.raises(MCPError) as e:
                await session.list_tools(params=types.PaginatedRequestParams(cursor="not-a-cursor"))
            assert e.value.code == -32602

    endpoint.run(body)


def test_structured_content_is_read_and_validated_by_the_sdk(endpoint):
    async def body():
        async with endpoint.connect() as (session, _):
            await all_tools(session)
            res = await session.call_tool("numbers", {})
            assert res.is_error is False
            if endpoint.modern:
                assert res.structured_content == [1, 2, 3]
            else:
                assert res.structured_content == {"result": [1, 2, 3]}
            assert res.content and res.content[0].type == "text"

            res = await session.call_tool("get_note", {"id": 7})
            assert res.is_error is False
            assert res.structured_content == {"id": 7, "title": "note 7"}

            # The validation above was live: the SDK holds both schemas and
            # refuses a result that breaks them.
            for name, bad in [("numbers", ["x"] if endpoint.modern else {"result": ["x"]}),
                              ("get_note", {"id": "7", "title": "note 7"})]:
                with pytest.raises(RuntimeError, match="Invalid structured content"):
                    await session.validate_tool_result(
                        name, types.CallToolResult(content=[], structured_content=bad, is_error=False))

    endpoint.run(body)


def test_the_high_level_client_negotiates_and_calls(endpoint):
    async def body():
        async with endpoint.client() as client:
            # mode="auto" probes server/discover and falls back to initialize on
            # anything it cannot use: landing on 2026-07-28 means it used it.
            assert client.protocol_version == (MODERN if endpoint.modern else HANDSHAKE)
            assert client.server_info is not None and client.server_info.name == "interop"
            page = await client.list_tools()
            assert len(page.tools) == 2 and page.next_cursor
            res = await client.call_tool("get_note", {"id": 5})
            assert res.is_error is False and res.structured_content == {"id": 5, "title": "note 5"}
            got = await client.read_resource("notes://9")
            assert got.contents[0].text == "note 9"

    endpoint.run(body)


def test_a_failing_tool_is_a_result_with_is_error(endpoint):
    async def body():
        async with endpoint.connect() as (session, _):
            await all_tools(session)
            res = await session.call_tool("refuse", {"reason": "because"})
            assert res.is_error is True
            assert res.structured_content["error"]["code"] == code_for_status(409)
            assert "refused: because" in res.structured_content["error"]["message"]
            assert "refused: because" in res.content[0].text
            # An unknown tool is a protocol error, not a result.
            with pytest.raises(MCPError) as e:
                await session.call_tool("no_such_tool", {})
            assert e.value.code == -32602

    endpoint.run(body)


# ---------------------------------------------------------------- resources and prompts


def test_resources_and_templates_are_listed_and_read(endpoint):
    async def body():
        async with endpoint.connect() as (session, _):
            listed = (await session.list_resources()).resources
            assert [str(r.uri) for r in listed] == ["notes://recent"]
            assert listed[0].title == "Recent" and listed[0].description == "Recent notes."
            templates = (await session.list_resource_templates()).resource_templates
            assert [(t.uri_template, t.name, t.mime_type) for t in templates] == [
                ("notes://{id}", "note", "text/plain")]

            got = await session.read_resource("notes://recent")
            [item] = got.contents
            assert str(item.uri) == "notes://recent" and item.mime_type == "application/json"
            assert item.text == '["a", "b"]'
            got = await session.read_resource("notes://42")
            [item] = got.contents
            assert item.text == "note 42" and item.mime_type == "text/plain"

            with pytest.raises(MCPError) as e:
                await session.read_resource("nothing://here")
            assert e.value.code == (-32602 if endpoint.modern else -32002)

    endpoint.run(body)


def test_a_prompt_is_listed_and_rendered(endpoint):
    async def body():
        async with endpoint.connect() as (session, _):
            [prompt] = (await session.list_prompts()).prompts
            assert prompt.name == "summarise" and prompt.title == "Summarise"
            assert [(a.name, a.required) for a in prompt.arguments] == [("id", True), ("style", False)]
            got = await session.get_prompt("summarise", {"id": "3", "style": "long"})
            assert got.description == "Ask for a summary."
            [message] = got.messages
            assert message.role == "user"
            assert message.content.type == "text"
            assert message.content.text == "Summarise notes://3 in a long paragraph."

    endpoint.run(body)


# ---------------------------------------------------------------- progress


async def _collect_progress(session: ClientSession, tool: str, arguments: dict, minimum: int):
    events: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        events.append((progress, total, message))

    res = await session.call_tool(tool, arguments, progress_callback=on_progress)
    # The SDK runs each callback as its own task: give the last ones a moment.
    with anyio.move_on_after(5):
        while len(events) < minimum:
            await anyio.sleep(0.02)
    return res, events


def test_progress_from_a_behaviour_reaches_the_callback(endpoint):
    async def body():
        async with endpoint.connect() as (session, _):
            await all_tools(session)
            res, events = await _collect_progress(session, "spin", {"n": 3}, 3)
            assert res.is_error is False
            assert res.structured_content == {"ticks": 3}, "an object result is the same in both eras"
            assert sorted(events) == [(1.0, 3.0, "tick 1"), (2.0, 3.0, "tick 2"), (3.0, 3.0, "tick 3")]

    endpoint.run(body)


def test_progress_from_an_agent_reaches_the_callback(endpoint):
    async def body():
        async with endpoint.connect() as (session, _):
            await all_tools(session)
            res, events = await _collect_progress(session, "helper", {"input": "tool:tick {}"}, 1)
            assert res.is_error is False, res.content
            assert events, "no progress reached the SDK"
            values = [e[0] for e in events]
            assert sorted(values) == sorted(set(values)), "progress values are distinct"
            assert all(e[2] and e[2].startswith("step") for e in events), events
            assert endpoint.ticks("ticks.txt") >= 1, "the fake model called the tool"

    endpoint.run(body)


# ---------------------------------------------------------------- cancellation


def test_cancelling_a_call_stops_the_behaviour(endpoint):
    """stdio: the SDK writes notifications/cancelled. HTTP at 2026-07-28: it
    closes the request's stream. HTTP before: it POSTs notifications/cancelled,
    which the server honours from the caller that made the call (the key)."""
    _cancel_and_check(endpoint)


def test_closing_the_stream_cancels_an_anonymous_call(tmp_path):
    """On an open server the 2026-07-28 HTTP cancellation (closing the stream)
    stops the run too. A legacy notifications/cancelled from an anonymous
    caller is ignored by design: ids collide across anonymous clients."""
    with serve(OPEN_SOURCE, tmp_path, env=ENV) as base:
        _cancel_and_check(Endpoint("http", "modern", tmp_path, base, key=None))


def _cancel_and_check(endpoint: Endpoint) -> None:
    name = f"crawl-{endpoint.transport}-{endpoint.era}.txt"

    async def body():
        async with endpoint.connect() as (session, _):
            outcome = {}

            async def call():
                outcome["result"] = await session.call_tool("crawl", {"file": name})

            with anyio.CancelScope() as scope:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(call)
                    with anyio.fail_after(30):
                        while endpoint.ticks(name) < 3:
                            assert "result" not in outcome, f"the call ended on its own: {outcome['result']}"
                            await anyio.sleep(0.05)
                    scope.cancel()  # abandon the call: the SDK sends its cancellation
            assert "result" not in outcome
            # Grace for the cancellation to land, then the loop must be still.
            await anyio.sleep(1.0)
            stopped = endpoint.ticks(name)
            await anyio.sleep(1.5)
            # A tick already under way may land; the loop itself has stopped.
            assert endpoint.ticks(name) - stopped <= 1, "the behaviour kept running after the cancel"
            assert stopped < 300
            # The connection is still good after a cancellation.
            res = await session.call_tool("numbers", {})
            assert res.is_error is False

    endpoint.run(body)


# ---------------------------------------------------------------- an open server and its built-ins


def test_an_open_server_offers_its_builtins_to_the_sdk(open_endpoint):
    """With no authentication anyone may observe: the hand-written built-in
    tools and resources are listed, and must parse in the SDK like the rest."""
    endpoint = open_endpoint

    async def body():
        async with endpoint.connect() as (session, _):
            tools, pages = await all_pages(session.list_tools)
            assert {t.name for t in tools} == TOOLS | BUILTIN_TOOLS
            assert [len(p.tools) for p in pages] == [2, 2, 2, 2, 2]
            if endpoint.modern:
                assert all(p.cache_scope == "public" for p in pages)

            code = code_for_status(409)
            res = await session.call_tool("webcortex_explain", {"code": code.lower()})
            assert res.is_error is False and res.structured_content["code"] == code
            res = await session.call_tool("webcortex_status", {"section": "nope"})
            assert res.is_error is True and res.structured_content["error"]["code"] == "WC206"

            resources, pages = await all_pages(session.list_resources)
            assert [str(r.uri) for r in resources] == ["notes://recent", "webcortex://status", "webcortex://errors"]
            assert [len(p.resources) for p in pages] == [2, 1], "resources are paged too"
            [item] = (await session.read_resource("webcortex://errors")).contents
            assert item.mime_type == "application/json"
            assert any(e["code"] == code for e in json.loads(item.text)["errors"])

    endpoint.run(body)
