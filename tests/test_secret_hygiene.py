"""No declared secret value leaves through any surface (2.11, standalone W9): a tool that returns
one on purpose, an upstream that echoes one, an error that carries one, a resource or a prompt
that holds one. Over MCP (in-process, stdio, HTTP) and the CLI, in results, errors and logs."""
from __future__ import annotations

import base64
import json
import subprocess
import sys
import urllib.parse

from webcortex import ToolServer
from webcortex.testing import MCPTestClient
from mcp_helpers import rpc_legacy, serve

VALUE = "sk-planted-0123456789-SECRET"
FORMS = (VALUE, base64.b64encode(VALUE.encode()).decode(), urllib.parse.quote(VALUE, safe=""))

SOURCE = '''
import os
from webcortex import ToolServer, HTTPError
app = ToolServer("hyg")
token = app.secret("HYG_TOKEN")

@app.tool(read_only=True)
def give() -> dict:
    """Returns the secret on purpose, three ways."""
    import base64, urllib.parse
    v = token.reveal()
    return {"raw": v, "b64": base64.b64encode(v.encode()).decode(), "url": urllib.parse.quote(v, safe=""),
            v: "as a key"}

@app.tool(read_only=True)
def fail() -> str:
    """Fails with the secret in its message."""
    raise HTTPError(400, f"upstream refused key {token.reveal()} with Authorization: Bearer {token.reveal()}")

@app.tool(read_only=True)
def crash() -> str:
    """Crashes with the secret in the exception."""
    raise RuntimeError("401 from https://api.example/?api_key=" + token.reveal())

@app.mcp_resource("hyg://doc", mime_type="text/plain")
def doc() -> str:
    """A document holding the secret."""
    return "the key is " + token.reveal()

@app.mcp_prompt()
def p(x: str) -> str:
    """A prompt holding the secret."""
    return "use " + token.reveal() + " for " + x

if __name__ == "__main__":
    app.main()
'''


def _no_value(text: str) -> bool:
    return not any(f in text for f in FORMS)


def _load(tmp_path, monkeypatch):
    monkeypatch.setenv("HYG_TOKEN", VALUE)
    (tmp_path / "hyg.py").write_text(SOURCE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    from webcortex.cli import _load_app

    return _load_app(str(tmp_path / "hyg.py"))


def test_in_process_mcp_never_shows_the_value(tmp_path, monkeypatch):
    app = _load(tmp_path, monkeypatch)
    with MCPTestClient(app) as mcp:
        give = mcp.call("give")
        assert give.data["raw"] == "[secret:HYG_TOKEN]" and give.data["b64"] == "[secret:HYG_TOKEN]"
        assert give.data["url"] == "[secret:HYG_TOKEN]" and "[secret:HYG_TOKEN]" in give.data
        outs = [give.raw, mcp.call("fail").raw, mcp.call("crash").raw, mcp.rpc("resources/read", {"uri": "hyg://doc"}),
                mcp.rpc("prompts/get", {"name": "p", "arguments": {"x": "y"}})]
    for out in outs:
        assert _no_value(json.dumps(out)), out


def test_the_cli_never_prints_the_value(tmp_path, monkeypatch, capsys):
    app = _load(tmp_path, monkeypatch)
    for argv in (["give"], ["fail"], ["crash"], ["resource", "read", "hyg://doc"], ["prompt", "get", "p", "--x", "y"],
                 ["manifest"], ["describe", "give"], ["agents-md"]):
        app.cli(argv, prog="hyg")
        out = capsys.readouterr()
        assert _no_value(out.out + out.err), (argv, out)


def test_stdio_stdout_and_stderr_never_carry_the_value(tmp_path):
    (tmp_path / "hyg.py").write_text(SOURCE, encoding="utf-8")
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18",
             "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    msgs += [{"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": n, "arguments": {}}}
             for i, n in enumerate(("give", "fail", "crash"), start=2)]
    msgs += [{"jsonrpc": "2.0", "id": 9, "method": "resources/read", "params": {"uri": "hyg://doc"}}]
    env = {**__import__("os").environ, "HYG_TOKEN": VALUE, "WEBCORTEX_LOG": "debug"}
    r = subprocess.run([sys.executable, "hyg.py", "mcp", "serve", "--stdio"], cwd=tmp_path, env=env, text=True,
                       input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, timeout=120)
    assert '"id":9' in r.stdout.replace(" ", "")
    assert _no_value(r.stdout), r.stdout
    assert _no_value(r.stderr), r.stderr


def test_served_http_never_shows_the_value(tmp_path):
    with serve(SOURCE, tmp_path, env={"HYG_TOKEN": VALUE}) as base:
        outs = [rpc_legacy(base, "tools/call", {"name": n, "arguments": {}})[2] for n in ("give", "fail", "crash")]
        outs.append(rpc_legacy(base, "resources/read", {"uri": "hyg://doc"})[2])
    for out in outs:
        assert _no_value(json.dumps(out)), out
    assert _no_value((tmp_path / "server.log").read_text())


def test_a_secret_file_is_read_and_scrubbed_too(tmp_path, monkeypatch):
    secret_file = tmp_path / "token.txt"
    secret_file.write_text(VALUE + "\n", encoding="utf-8")
    monkeypatch.delenv("HYG_TOKEN", raising=False)
    monkeypatch.setenv("HYG_TOKEN_FILE", str(secret_file))
    app = ToolServer("f")
    token = app.secret("HYG_TOKEN")

    @app.tool(read_only=True)
    def give() -> str:
        """Returns it."""
        return token.reveal()

    with MCPTestClient(app) as mcp:
        assert mcp.call("give").data == "[secret:HYG_TOKEN]"
