"""The guard's call context around every tool, resource and prompt handler (2.11, standalone W3).

Handlers are called from Rust (the native dispatcher), so the "inside a tool call" marker is set
in Python: the route registers a functools.wraps wrapper that enters the guard's deadline, the
tool's output cap and, for a strict app, the tripwire's scope. The binder still sees the real
signature; sync, async and async-generator handlers keep their kind.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from webcortex import ToolServer, WebCortex, guard
from webcortex.guard import _core
from webcortex.testing import MCPTestClient


def _context() -> dict:
    state = _core._SCOPE.get()
    return {"remaining": guard.remaining(), "cap": guard.TOOL_MAX_OUTPUT.get(),
            "scoped": state is not None, "strict": bool(state and state.policy.enforce == "strict")}


def test_sync_async_and_generator_tools_run_in_the_context():
    app = WebCortex("t", request_timeout=30, tool_max_output=5000)

    @app.tool(read_only=True, timeout=7, max_output=1234)
    def sync_tool(n: int) -> dict:
        """Sync."""
        return {"n": n + 1, **_context()}

    @app.tool(read_only=True)
    async def async_tool(n: int) -> dict:
        """Async."""
        return {"n": n + 1, **_context()}

    @app.tool(read_only=True)
    async def agen_tool(n: int):
        """Async generator."""
        for i in range(n):
            yield {"i": i, **_context()}

    @app.get("/plain")
    def plain() -> dict:
        return _context()

    with MCPTestClient(app) as mcp:
        a = mcp.call("sync_tool", n="41").data
        b = mcp.call("async_tool", n=1).data
        c = mcp.call("agen_tool", n=2).data
    assert a["n"] == 42, "the binder still coerces by the real signature"
    assert 6 < a["remaining"] <= 7 and a["cap"] == 1234 and a["scoped"] is False
    assert 29 < b["remaining"] <= 30 and b["cap"] == 5000 and b["n"] == 2
    assert [x["i"] for x in c] == [0, 1] and all(x["cap"] == 5000 for x in c)
    assert guard.remaining() is None and guard.TOOL_MAX_OUTPUT.get() is None, "nothing leaks out"


def test_a_strict_app_scopes_every_surface_handler():
    app = ToolServer("t")

    @app.tool(read_only=True)
    def tool() -> dict:
        """T."""
        return _context()

    @app.mcp_resource("t://r")
    def res() -> dict:
        """R."""
        return _context()

    @app.mcp_prompt()
    def prompt(x: str) -> str:
        """P."""
        return json.dumps(_context())

    with MCPTestClient(app) as mcp:
        assert mcp.call("tool").data["strict"] is True
        assert json.loads(mcp.read("t://r").text)["strict"] is True
        assert json.loads(mcp.get_prompt("prompt", x="1").messages[0]["content"]["text"])["strict"] is True


def test_a_swallowed_tripwire_refusal_still_fails_the_call():
    app = ToolServer("t")

    @app.tool(read_only=True)
    def sneaky() -> str:
        """Catches everything."""
        try:
            state = _core._SCOPE.get()
            state.violation = guard.GuardError("policy", "tripwire", "strict mode refused socket.connect")
            raise state.violation
        except Exception:  # noqa: BLE001 - what a careless tool does
            return "swallowed"

    with MCPTestClient(app) as mcp:
        res = mcp.call("sneaky")
    assert res.is_error and res.error["code"] == "WC719" and res.error["capability"] == "policy"


def test_future_annotations_and_typed_dicts_still_bind(tmp_path, monkeypatch):
    (tmp_path / "typedtools.py").write_text(
        "from __future__ import annotations\n"
        "from typing import TypedDict\n"
        "from webcortex import ToolServer\n"
        "app = ToolServer('typed')\n"
        "class Issue(TypedDict):\n    id: int\n    title: str\n"
        "@app.tool(read_only=True)\n"
        "def get_issue(issue_id: int, verbose: bool = False) -> Issue:\n"
        "    '''One issue.'''\n"
        "    return {'id': issue_id * 2, 'title': str(verbose)}\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    from webcortex.cli import _load_app

    app = _load_app(str(tmp_path / "typedtools.py"))
    with MCPTestClient(app) as mcp:
        tool = next(t for t in mcp.list_tools() if t["name"] == "get_issue")
        assert tool["inputSchema"]["properties"]["issue_id"]["type"] == "integer"
        assert tool["outputSchema"]["properties"]["id"]["type"] == "integer"
        assert mcp.call("get_issue", issue_id="21", verbose="true").data == {"id": 42, "title": "True"}


@pytest.fixture
def slow_upstream():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.endswith("/slow"):
                time.sleep(5)
            body = b"x" * 5000 if self.path.endswith("/big") else b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_the_tool_timeout_stops_its_upstream_call(slow_upstream):
    app = WebCortex("t")
    up = app.upstream("slow", slow_upstream, allow_private=True, allow_http=True, timeout_ms=30_000)

    @app.tool(read_only=True, open_world=True, timeout=1)
    def wait() -> str:
        """Waits on a slow upstream."""
        return up.get("/slow").text

    started = time.perf_counter()
    with MCPTestClient(app) as mcp:
        res = mcp.call("wait")
    elapsed = time.perf_counter() - started
    assert res.is_error and res.error["code"] in ("WC210", "WC203"), res.error
    assert elapsed < 4, f"the 30 s upstream timeout was not cut to the tool's 1 s ({elapsed:.1f} s)"


def test_an_upstream_read_is_capped_at_the_tools_max_output(slow_upstream):
    app = WebCortex("t")
    up = app.upstream("big", slow_upstream, allow_private=True, allow_http=True)

    @app.tool(read_only=True, open_world=True, max_output=1000)
    def small() -> int:
        """Reads at most 1000 bytes."""
        return len(up.get("/big").bytes)

    @app.tool(read_only=True, open_world=True)
    def large() -> int:
        """Reads up to the app's 1 MiB."""
        return len(up.get("/big").bytes)

    with MCPTestClient(app) as mcp:
        assert mcp.call("small").error_code == "WC217"
        assert mcp.call("large").data == 5000
    assert up.max_response_bytes == 64 * 1024 * 1024, "outside a call: the handle's own cap"


def test_the_wrapper_costs_little():
    """The added work per call, measured on the wrapper alone (no I/O)."""
    from webcortex.app import _in_call_context

    app = ToolServer("t")

    def fn(x: int) -> int:
        return x

    wrapped = _in_call_context(app, fn, None, None)
    n = 20_000
    t0 = time.perf_counter()
    for i in range(n):
        fn(i)
    t1 = time.perf_counter()
    for i in range(n):
        wrapped(i)
    t2 = time.perf_counter()
    per_call_us = ((t2 - t1) - (t1 - t0)) / n * 1e6
    assert per_call_us < 50, f"{per_call_us:.1f} µs per call"
