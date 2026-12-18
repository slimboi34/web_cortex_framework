"""Helpers for the agent-surface tests (2.11): boot an app in a subprocess
and speak MCP to it over HTTP in either era. Not a test module."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MODERN = "2026-07-28"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def serve(source: str, directory: Path, *, env: dict | None = None, ready_path: str = "/_webcortex/health"):
    """Write ``source`` as api.py in ``directory``, run it, yield the base URL."""
    port = free_port()
    (directory / "api.py").write_text(source.replace("__PORT__", str(port)), encoding="utf-8")
    log_path = directory / "server.log"
    full_env = {**os.environ, "WEBCORTEX_LOG": "warn", "WEBCORTEX_FAKE_PROVIDER": "1", **(env or {})}
    with log_path.open("w") as log:
        proc = subprocess.Popen([sys.executable, "-m", "webcortex.cli", "run", "api.py", "--port", str(port)],
                                cwd=directory, stdout=log, stderr=subprocess.STDOUT, env=full_env)
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 45
    try:
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited early:\n{log_path.read_text()}")
            try:
                with urllib.request.urlopen(base + ready_path, timeout=1):
                    break
            except urllib.error.HTTPError:
                break  # it answered
            except Exception:
                if time.time() > deadline:
                    raise RuntimeError(f"server never became ready:\n{log_path.read_text()}") from None
                time.sleep(0.1)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def header_value(value: str) -> str:
    """An MCP header value, base64-wrapped when it is not plain visible ASCII."""
    if value.isascii() and value.isprintable() and value == value.strip() and not value.startswith("=?base64?"):
        return value
    return "=?base64?" + base64.b64encode(value.encode()).decode() + "?="


def modern(method: str, params: dict | None = None, rid: int | str = 1) -> dict:
    """A 2026-07-28 request: the version and capabilities travel in _meta."""
    p = dict(params or {})
    meta = dict(p.get("_meta") or {})
    meta.setdefault("io.modelcontextprotocol/protocolVersion", MODERN)
    meta.setdefault("io.modelcontextprotocol/clientCapabilities", {})
    meta.setdefault("io.modelcontextprotocol/clientInfo", {"name": "tests", "version": "1"})
    p["_meta"] = meta
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": p}


def modern_headers(body: dict) -> dict:
    h = {"MCP-Protocol-Version": MODERN, "Mcp-Method": body["method"]}
    params = body.get("params") or {}
    name = params.get("uri") if body["method"] == "resources/read" else params.get("name")
    if body["method"] in ("tools/call", "prompts/get", "resources/read") and isinstance(name, str):
        h["Mcp-Name"] = header_value(name)
    return h


def post(base: str, body, *, headers: dict | None = None, path: str = "/_webcortex/mcp", raw: bytes | None = None,
         method: str = "POST", timeout: float = 30):
    """POST to the endpoint; returns (status, headers, json-or-None)."""
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    h = {"content-type": "application/json", "accept": "application/json, text/event-stream", **(headers or {})}
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read()
            return r.status, dict(r.headers), (json.loads(text) if text else None)
    except urllib.error.HTTPError as e:
        text = e.read()
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = text.decode(errors="replace")
        return e.code, dict(e.headers), parsed


def rpc_modern(base: str, method: str, params: dict | None = None, *, headers: dict | None = None, **kw):
    body = modern(method, params)
    return post(base, body, headers={**modern_headers(body), **(headers or {})}, **kw)


def rpc_legacy(base: str, method: str, params: dict | None = None, rid: int = 1, **kw):
    body = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        body["params"] = params
    return post(base, body, **kw)
