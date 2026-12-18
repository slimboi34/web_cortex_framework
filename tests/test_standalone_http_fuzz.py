"""A seeded raw-socket fuzz of `<prog> mcp serve --http` (2.11; oss-dev playbook B).

Host header variants (case, ports, trailing dots, IP spellings, userinfo, repeats), absolute-form
request targets, h2c upgrades, and credential variants, sent byte for byte. Properties: no tool runs
without the token or from a Host that does not name this machine, every 4xx/5xx with a body carries
a code, and the server survives (it answers a good request at the end)."""
from __future__ import annotations

import json
import os
import random
import socket

import pytest

from standalone_helpers import INIT, call, env, free_port, http_server, make_package

TOKEN = "fuzz-token-0123456789abcdef"
MCP_TOKEN = "fuzz-mcp-token-0123456789abcdef"
SEED = int(os.environ.get("WEBCORTEX_FUZZ_SEED", "20261124"))
CASES = int(os.environ.get("WEBCORTEX_FUZZ_CASES", "300"))


def send(port: int, data: bytes) -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
        s.sendall(data)  # (no half-close: hyper drops a connection whose reading side ended)
        out = b""
        try:
            while chunk := s.recv(65536):
                out += chunk
        except (ConnectionResetError, TimeoutError):
            pass
    if not out.startswith(b"HTTP/"):
        return 0, out
    head, _, body = out.partition(b"\r\n\r\n")
    return int(head.split()[1]), body


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    pkg = make_package(tmp_path_factory.mktemp("fuzz"))
    (pkg["root"] / "work").mkdir()
    port = free_port()
    with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--token-env", "ACME_MCP_TOKEN"],
                     cwd=pkg["root"] / "work", environ=env(ACME_API_TOKEN=TOKEN, ACME_MCP_TOKEN=MCP_TOKEN),
                     port=port) as proc:
        yield port, proc


def hosts(port: int) -> list[tuple[str, bool]]:
    """(Host value, names this machine)."""
    good = [f"127.0.0.1:{port}", f"localhost:{port}", "localhost", "LOCALHOST", f"[::1]:{port}", "127.0.0.1"]
    bad = ["evil.example", f"evil.example:{port}", "localhost.evil.example", "localhost.", f"localhost.:{port}",
           "127.0.0.1.nip.io", "2130706433", "0x7f.1", "127.1", "user@localhost", f"localhost:{port}@evil",
           "", " ", "localhost:", "[::1", "evil.example, localhost", "localhost, evil.example", "0.0.0.0",
           "%6c%6fcalhost", "localhost\x00.evil", "lo\tcalhost"]
    return [(h, True) for h in good] + [(h, False) for h in bad]


def request(rng: random.Random, port: int) -> tuple[bytes, bool, bool]:
    """(raw request, Host names this machine, carries the right token)."""
    host, host_ok = rng.choice(hosts(port))
    method = rng.choice(["POST", "POST", "POST", "GET", "PUT", "OPTIONS"])
    target = rng.choice(["/_webcortex/mcp", "/_webcortex/mcp", f"http://evil.example/_webcortex/mcp",
                         f"http://127.0.0.1:{port}/_webcortex/mcp", "/_webcortex/mcp?x=1", "/_webcortex//mcp",
                         "/tools/read_note", "/_webcortex/status", "*"])
    credential = rng.choice(["good", "good", "none", "wrong", "lower", "basic", "key", "twice"])
    headers = []
    if host or rng.random() < 0.9:
        headers.append(("Host", host))
    elif target.startswith(f"http://127.0.0.1:{port}/"):
        host_ok = True  # no Host: the absolute-form authority names this machine (a browser never sends this)
    else:
        host_ok = False
    if rng.random() < 0.15:
        headers.append(("Host", rng.choice(["evil.example", f"127.0.0.1:{port}"])))
        host_ok = False
    token_ok = credential in ("good", "lower", "key")
    headers += {"good": [("Authorization", f"Bearer {MCP_TOKEN}")], "none": [],
                "wrong": [("Authorization", "Bearer not-the-token-0123456789")],
                "lower": [("authorization", f"bearer {MCP_TOKEN}")],
                "basic": [("Authorization", f"Basic {MCP_TOKEN}")], "key": [("x-api-key", MCP_TOKEN)],
                "twice": [("Authorization", f"Bearer {MCP_TOKEN}"), ("Authorization", "Bearer x")]}[credential]
    if rng.random() < 0.2:
        headers += [("Connection", "Upgrade, HTTP2-Settings"), ("Upgrade", "h2c"), ("HTTP2-Settings", "AAMAAABkAAQAAP__")]
    if rng.random() < 0.2:
        headers.append(("Origin", rng.choice(["http://evil.example", "null", f"http://127.0.0.1:{port}"])))
    body = json.dumps(call("read_note", {"name": "hello.md"})).encode()
    headers += [("Content-Type", "application/json"), ("Accept", "application/json"),
                ("Content-Length", str(len(body))), ("Connection", "close")]
    lines = [f"{method} {target} HTTP/1.1"] + [f"{k}: {v}" for k, v in headers]
    raw = "\r\n".join(lines).encode("utf-8", "surrogateescape") + b"\r\n\r\n" + body
    return raw, host_ok, token_ok


def test_fuzz_no_tool_runs_without_the_token_or_a_good_host_and_every_error_has_a_code(server):
    port, proc = server
    rng = random.Random(SEED)
    ran = silent = 0
    for i in range(CASES):
        raw, host_ok, token_ok = request(rng, port)
        status, body = send(port, raw)
        if status == 0:
            # No answer at all: hyper refused the request line or a header before WebCortex saw it
            # (a NUL, a bare tab) and closed the connection; nothing ran.
            assert b"\x00" in raw or b"\t" in raw.split(b"\r\n\r\n")[0], (i, raw[:300])
            silent += 1
            continue
        tool_ran = b"hello from the notes root" in body
        if tool_ran:
            ran += 1
            assert host_ok and token_ok, (i, raw[:300])
        if status >= 400 and body.strip():
            try:
                doc = json.loads(body)
            except ValueError:
                doc = None
            assert isinstance(doc, dict) and doc.get("error", {}).get("code", "").startswith("WC"), (i, status, body[:200])
        assert status < 500 or status in (502, 503, 504), (i, status, body[:200])
        assert proc.poll() is None, f"the server died at case {i}"
    assert ran > 0, "some well-formed requests must run the tool"
    assert silent < CASES // 20, f"{silent} requests got no answer"
    good = [f"POST /_webcortex/mcp HTTP/1.1", f"Host: 127.0.0.1:{port}", f"Authorization: Bearer {MCP_TOKEN}",
            "Content-Type: application/json", "Accept: application/json"]
    body = json.dumps(call("read_note", {"name": "hello.md"})).encode()
    status, out = send(port, ("\r\n".join(good + [f"Content-Length: {len(body)}", "Connection: close"])
                               + "\r\n\r\n").encode() + body)
    assert status == 200 and b"hello from the notes root" in out
