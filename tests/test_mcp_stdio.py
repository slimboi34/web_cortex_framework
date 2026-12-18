"""MCP over stdio (2.11, agent surfaces step 6): `webcortex mcp serve --stdio`.

Each test runs the server as a subprocess with cwd=tmp_path and speaks
JSON-RPC to it line by line, as Claude Desktop, Claude Code or Codex would.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

MODERN = "2026-07-28"
META = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}

SOURCE = '''
import time
from pathlib import Path
from webcortex import WebCortex

print("printed at import, which must not reach the protocol")
app = WebCortex("stdio-app", description="stdio test")
app.api_key("APP_KEY", id="agent", scopes=["notes:read"])
TICKS = Path("ticks.txt")

@app.tool(read_only=True, scopes=["notes:read"])
def chatty(n: int = 1) -> dict:
    """Prints while it works."""
    print("hello from a handler\\nwith a second line")
    import sys
    sys.stdout.write("raw write\\n")
    import os
    os.write(1, b"straight to fd 1\\n")
    return {"n": n}

@app.tool(read_only=True)
def slow(seconds: float) -> dict:
    time.sleep(seconds)
    return {"slept": seconds}

@app.tool(read_only=True)
def tick() -> dict:
    with TICKS.open("a") as f:
        f.write("x")
    return {}

@app.tool(read_only=True)
def public() -> dict:
    return {"ok": True}

@app.behaviour("spin", tools=["tick"])
def spin(ctx, input):
    for _ in range(2000):
        ctx.call("tick")
        time.sleep(0.02)
    return {"done": True}
'''


class Stdio:
    def __init__(self, directory: Path, *args: str, env: dict | None = None):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "webcortex.cli", "mcp", "serve", "api.py", "--stdio", *args],
            cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**{k: v for k, v in os.environ.items() if not k.startswith("WEBCORTEX_")},
                 "WEBCORTEX_LOG": "warn", **(env or {})})
        self.raw: list[bytes] = []
        self.lines: queue.Queue = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stdout:
            self.raw.append(line)
            self.lines.put(json.loads(line))  # every line must be JSON
        self.lines.put(None)

    def send(self, msg, *, end: bytes = b"\n"):
        data = msg if isinstance(msg, bytes) else json.dumps(msg).encode()
        self.proc.stdin.write(data + end)
        self.proc.stdin.flush()

    def request(self, rid, method, params=None, *, modern=True):
        p = dict(params or {})
        if modern:
            p["_meta"] = {**META, **p.get("_meta", {})}
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": p})

    def get(self, timeout=30.0):
        msg = self.lines.get(timeout=timeout)
        assert msg is not None, f"the server closed its output; stderr: {self.stderr()}"
        return msg

    def close(self, timeout=30.0) -> int:
        self.proc.stdin.close()
        code = self.proc.wait(timeout=timeout)
        self.reader.join(timeout=5)
        return code

    def stderr(self) -> str:
        try:
            return self.proc.stderr.read().decode(errors="replace") if self.proc.poll() is not None else ""
        except Exception:  # noqa: BLE001
            return ""

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()


@pytest.fixture
def app_dir(tmp_path):
    (tmp_path / "api.py").write_text(SOURCE, encoding="utf-8")
    return tmp_path


@pytest.fixture
def server(app_dir):
    s = Stdio(app_dir, "--scopes", "notes:read")
    yield s
    s.kill()


def test_prints_from_handlers_never_reach_the_stream(server):
    server.request(1, "tools/call", {"name": "chatty", "arguments": {"n": 2}})
    out = server.get()
    assert out["id"] == 1 and out["result"]["structuredContent"] == {"n": 2}
    assert server.close() == 0
    err = server.proc.stderr.read().decode()
    assert "printed at import" in err and "hello from a handler" in err and "straight to fd 1" in err
    assert "serving stdio-app over stdio" in err and "stdio:" in err
    for line in server.raw:
        assert json.loads(line)["jsonrpc"] == "2.0"


def test_concurrent_requests_are_answered_by_id(server):
    server.request(1, "tools/call", {"name": "slow", "arguments": {"seconds": 1.5}})
    server.request(2, "tools/call", {"name": "slow", "arguments": {"seconds": 0.1}})
    server.request(3, "ping")
    got = [server.get()["id"] for _ in range(3)]
    assert sorted(got) == [1, 2, 3]
    assert got[-1] == 1, "the slow call did not hold up the others"


def test_cancelling_stops_a_slow_behaviour_and_nothing_is_answered(server, app_dir):
    server.request(7, "tools/call", {"name": "spin", "arguments": {}})
    ticks = app_dir / "ticks.txt"
    deadline = time.time() + 20
    while time.time() < deadline and (not ticks.exists() or len(ticks.read_text()) < 3):
        time.sleep(0.05)
    assert ticks.exists(), "the behaviour never started"
    server.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7, "reason": "test"}})
    time.sleep(1.0)
    after_cancel = len(ticks.read_text())
    time.sleep(1.5)
    # A tick already under way may land; the loop itself has stopped.
    assert len(ticks.read_text()) - after_cancel <= 1
    server.request(8, "ping")
    out = server.get()
    assert out["id"] == 8, f"no answer may follow for the cancelled request: {out}"
    assert server.close() == 0
    assert all(json.loads(line).get("id") != 7 for line in server.raw)


def test_eof_ends_the_server_cleanly(server):
    started = time.time()
    assert server.close(timeout=30) == 0
    assert time.time() - started < 15


def test_windows_newlines_are_read_and_only_newlines_written(server):
    server.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode(), end=b"\r\n")
    server.send(b"")  # a blank line is ignored
    assert server.get()["id"] == 1
    assert server.close() == 0
    assert all(line.endswith(b"\n") and not line.endswith(b"\r\n") for line in server.raw)


def test_garbage_and_oversized_lines_are_answered_and_skipped(server):
    server.send(b"not json")
    assert server.get()["error"]["code"] == -32700
    server.send(b'{"x": "' + b"a" * (32 * 1024 * 1024 + 16) + b'"}')
    err = server.get(timeout=60)
    assert err["error"]["code"] == -32700 and err["error"]["data"]["code"] == "WC204"
    server.request(2, "ping")
    assert server.get()["id"] == 2


def test_scopes_decide_what_is_listed(app_dir):
    s = Stdio(app_dir)
    try:
        s.request(1, "tools/list")
        names = [t["name"] for t in s.get()["result"]["tools"]]
        assert "public" in names and "chatty" not in names
        assert "webcortex_status" not in names, "admin is never implied"
        s.close()
        assert "every scoped tool is hidden" in s.proc.stderr.read().decode()
    finally:
        s.kill()
    s = Stdio(app_dir, "--scopes", "notes:read")
    try:
        s.request(1, "tools/list")
        assert "chatty" in [t["name"] for t in s.get()["result"]["tools"]]
    finally:
        s.kill()


def test_a_key_from_the_environment_is_the_identity(app_dir):
    s = Stdio(app_dir, env={"APP_KEY": "app-key-0123456789abcdef", "WEBCORTEX_API_KEY": "app-key-0123456789abcdef"})
    try:
        s.request(1, "tools/call", {"name": "chatty"})
        assert s.get()["result"]["isError"] is False
        s.close()
        err = s.proc.stderr.read().decode()
        assert "as agent with scopes [notes:read]" in err
        assert "app-key-0123456789abcdef" not in err, "the credential is never printed"
    finally:
        s.kill()


def test_a_wrong_key_is_a_startup_error_not_anonymous(app_dir):
    proc = subprocess.run(
        [sys.executable, "-m", "webcortex.cli", "mcp", "serve", "api.py", "--stdio"], cwd=app_dir,
        input=b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n', capture_output=True, timeout=60,
        env={**os.environ, "APP_KEY": "app-key-0123456789abcdef", "WEBCORTEX_API_KEY": "wrong-key-0123456789abcd"})
    assert proc.returncode == 4
    assert proc.stdout == b""
    assert b"WC603" in proc.stderr and b"wrong-key" not in proc.stderr


def test_a_legacy_client_can_initialize_over_stdio(server):
    server.request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "old", "version": "1"}}, modern=False)
    out = server.get()
    assert out["result"]["protocolVersion"] == "2025-06-18"
    server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    server.request(2, "tools/call", {"name": "chatty"}, modern=False)
    assert server.get()["result"]["structuredContent"] == {"n": 1}
