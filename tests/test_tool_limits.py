"""Per-tool limits on the agent surfaces (2.11, standalone W7): the output cap (WC716, or cut
with on_overflow="truncate"), the tool timeout, and the concurrency cap (WC717)."""
from __future__ import annotations

import json
import os
import resource
import subprocess
import sys
import threading
import time

import pytest

from webcortex import ToolServer, WebCortex
from webcortex.testing import MCPTestClient
from mcp_helpers import rpc_legacy, serve

HUGE = '''
from webcortex import ToolServer
app = ToolServer("acme")

@app.tool(read_only=True)
def huge(mb: int = 50) -> str:
    """A very large string."""
    return "x" * (mb * 1024 * 1024)

@app.tool(read_only=True)
def ping() -> str:
    """Ping."""
    return "pong"

if __name__ == "__main__":
    app.main()
'''


@pytest.mark.skipif(os.name == "nt", reason="ru_maxrss of a child")
def test_a_50_mb_result_is_wc716_and_the_server_keeps_answering(tmp_path):
    (tmp_path / "huge.py").write_text(HUGE, encoding="utf-8")
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
             "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "huge", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ping", "arguments": {}}}]
    before = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    r = subprocess.run([sys.executable, "huge.py", "mcp", "serve", "--stdio"], cwd=tmp_path, capture_output=True,
                       input="".join(json.dumps(m) + "\n" for m in msgs), text=True, timeout=120)
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss  # the server's, not this process's
    lines = r.stdout.splitlines()
    answers = {a.get("id"): a for a in map(json.loads, lines)}
    err = answers[2]["result"]["structuredContent"]["error"]
    assert answers[2]["result"]["isError"] and err["code"] == "WC716" and "1048576" in err["message"]
    assert max(map(len, lines)) < 10_000, "nothing near the 50 MB value reached the protocol stream"
    assert answers[3]["result"]["isError"] is False, "the next call is answered"
    peak_mb = (peak if sys.platform == "darwin" else peak * 1024) / 2**20
    if peak > before:  # this child set the high-water mark: hold it to a bound
        assert peak_mb < 600, f"server peak RSS {peak_mb:.0f} MB"


def test_truncate_cuts_strings_and_lists_and_marks_them(capsys):
    app = WebCortex("t")

    @app.tool(read_only=True, max_output=1000, on_overflow="truncate")
    def text() -> str:
        """Long text."""
        return "é" * 1000

    @app.tool(read_only=True, max_output=1000, on_overflow="truncate")
    def rows() -> list[int]:
        """Many rows."""
        return list(range(1000))

    @app.tool(read_only=True, max_output=1000, on_overflow="truncate")
    def obj() -> dict:
        """An object cannot be cut."""
        return {"k": "v" * 1000}

    with MCPTestClient(app) as mcp:
        t = mcp.call("text")
        r = mcp.call("rows")
        o = mcp.call("obj")
    # The cap holds for what is sent (review round 2, J3): the whole result, text and structured copy.
    assert t.raw["_meta"]["webcortex/truncated"] is True and len(json.dumps(t.raw, ensure_ascii=False).encode()) <= 1000
    assert set(t.data) == {"é"}
    assert r.raw["_meta"]["webcortex/truncated"] is True and r.data == list(range(len(r.data))) and len(r.data) > 10
    assert o.error_code == "WC716"
    assert app.cli(["text"], prog="t") == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["truncated"] is True
    assert app.cli(["obj"], prog="t") == 1


def test_a_tool_timeout_answers_wc203_at_its_own_limit():
    app = WebCortex("t", request_timeout=30)

    @app.tool(read_only=True, timeout=0.5)
    def slow() -> str:
        """Sleeps."""
        time.sleep(3)
        return "late"

    started = time.perf_counter()
    with MCPTestClient(app) as mcp:
        res = mcp.call("slow")
    assert res.error_code == "WC203" and time.perf_counter() - started < 2.5


CONCURRENT = '''
import time
from webcortex import ToolServer
app = ToolServer("acme", tool_max_concurrent=2)

@app.tool(read_only=True)
def wait(seconds: float = 1.5) -> str:
    """Waits."""
    time.sleep(seconds)
    return "done"
'''


def test_the_third_concurrent_call_is_wc717_retryable(tmp_path):
    with serve(CONCURRENT, tmp_path, ready_path="/_webcortex/health") as base:
        results: list = []

        def one():
            status, _, body = rpc_legacy(base, "tools/call", {"name": "wait", "arguments": {}}, timeout=30)
            results.append(body["result"])

        threads = [threading.Thread(target=one) for _ in range(3)]
        for t in threads:
            t.start()
            time.sleep(0.15)
        for t in threads:
            t.join(30)
        refused = [r for r in results if r.get("isError")]
        assert len(refused) == 1, results
        err = refused[0]["structuredContent"]["error"]
        assert err["code"] == "WC717" and err["retryable"] is True and err["retry_after"] == 1
        # Once the others finish, calls run again.
        status, _, body = rpc_legacy(base, "tools/call", {"name": "wait", "arguments": {"seconds": 0}})
        assert body["result"]["isError"] is False


def test_the_cap_follows_the_app_default_and_the_tool_override():
    app = ToolServer("t", tool_max_output=100)

    @app.tool(read_only=True)
    def default() -> str:
        """Default cap."""
        return "x" * 500

    @app.tool(read_only=True, max_output=1000)
    def bigger() -> str:
        """Own cap (the result is sent twice, as text and structured: 300 fits 1000)."""
        return "x" * 300

    with MCPTestClient(app) as mcp:
        assert mcp.call("default").error_code == "WC716"
        assert mcp.call("bigger").data == "x" * 300
