"""Log output never stops a server (2.11; the raw-socket fuzz's finding).

Before: every log line was written on the thread that produced it, and a refused request writes
one, so a server whose stdout and stderr were pipes nobody read stopped answering anyone after a
few hundred unauthenticated requests (the fuzz hung at its 431st). Now lines go to a writer
thread through a bounded channel (dropped and counted when it is behind), and lines a caller
without a credential can cause are budgeted per kind (a burst of 20, then one a second), with what
was held back reported inline (`suppressed=N`) and every few seconds (`suppressed N similar log
lines`). The same holds for the Python side's per-request lines (an unhandled handler exception)
and for the stdio transport."""
from __future__ import annotations

import json
import re
import socket
import subprocess
import threading
import time

import pytest

from standalone_helpers import INIT, call, env, free_port, make_package

TOKEN = "backpressure-api-token-0123456789"
MCP_TOKEN = "backpressure-mcp-token-0123456789"
BOOM = '''
@app.tool()
def boom(n: int = 0) -> str:
    """Always fails (an unhandled exception, logged with its traceback)."""
    raise RuntimeError("boom " + "x" * 2000)
'''


def send(port: int, host: str, token: str | None, timeout: float = 10.0) -> tuple[int, bytes]:
    body = json.dumps(call("read_note", {"name": "hello.md"})).encode()
    lines = ["POST /_webcortex/mcp HTTP/1.1", f"Host: {host}", "Content-Type: application/json",
             "Accept: application/json", f"Content-Length: {len(body)}", "Connection: close"]
    if token:
        lines.append(f"Authorization: Bearer {token}")
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as s:
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        out = b""
        while chunk := s.recv(65536):
            out += chunk
    head, _, rest = out.partition(b"\r\n\r\n")
    return int(head.split()[1]), rest


def serve(pkg, port: int, *, stdout, stderr, level: str = "info") -> subprocess.Popen:
    proc = subprocess.Popen([str(pkg["acme"]), "mcp", "serve", "--http", "--port", str(port),
                             "--token-env", "ACME_MCP_TOKEN"], cwd=pkg["root"] / "work", stdout=stdout,
                            stderr=stderr, env=env(ACME_API_TOKEN=TOKEN, ACME_MCP_TOKEN=MCP_TOKEN,
                                                   WEBCORTEX_LOG=level))
    deadline = time.time() + 40
    while True:
        assert proc.poll() is None, "the server exited"
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return proc
        except OSError:
            assert time.time() < deadline, "the server never listened"
            time.sleep(0.1)


@pytest.fixture(scope="module")
def pkg(tmp_path_factory):
    pkg = make_package(tmp_path_factory.mktemp("logs"), extra=BOOM)
    (pkg["root"] / "work").mkdir()
    return pkg


def test_a_server_whose_output_nobody_reads_keeps_answering(pkg):
    """Thousands of refused requests (a wrong Host, no token, a wrong token) and some accepted
    ones (four clients at a time), at info level, with stdout and stderr pipes this test never reads: an authorised
    request still answers promptly, and so does every request along the way."""
    port = free_port()
    proc = serve(pkg, port, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        kinds = [("evil.example", MCP_TOKEN), (f"127.0.0.1:{port}", None), (f"127.0.0.1:{port}", "wrong-token-0123456789"),
                 (f"localhost:{port}", MCP_TOKEN)]
        failures: list = []
        counts = {"done": 0}
        lock = threading.Lock()

        def worker(offset: int) -> None:
            for i in range(offset, 4000, 4):
                host, token = kinds[i % len(kinds)]
                try:
                    status, _ = send(port, host, token)
                except OSError as exc:  # a stalled server times out here
                    with lock:
                        failures.append((i, repr(exc)))
                    return
                with lock:
                    counts["done"] += 1
                    if (host, token) == kinds[3] and status != 200:
                        failures.append((i, status))

        # Four at a time: within the tool server's per-peer cap (8) even while closed connections
        # are still being released (review round 2).
        threads = [threading.Thread(target=worker, args=(k,)) for k in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(300)
        assert not failures, failures[:5]
        assert counts["done"] == 4000
        started = time.monotonic()
        status, body = send(port, f"127.0.0.1:{port}", MCP_TOKEN, timeout=5)
        assert status == 200 and b"hello from the notes root" in body
        assert time.monotonic() - started < 2.0
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(10)


def test_refusal_lines_are_budgeted_and_what_was_held_back_is_reported(pkg, tmp_path):
    port = free_port()
    log_path = tmp_path / "server.log"
    with open(log_path, "w", encoding="utf-8") as log:
        proc = serve(pkg, port, stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(300):
                assert send(port, "evil.example", MCP_TOKEN)[0] == 403
            # The writer reports what the budget held back every 5 s.
            deadline = time.time() + 15
            while "similar log lines (host)" not in log_path.read_text(encoding="utf-8"):
                assert time.time() < deadline, log_path.read_text(encoding="utf-8")[-2000:]
                time.sleep(0.2)
        finally:
            proc.terminate()
            proc.wait(10)
    text = log_path.read_text(encoding="utf-8")
    written = [line for line in text.splitlines() if "Host does not name this machine" in line]
    assert 20 <= len(written) <= 40, len(written)
    inline = sum(int(m) for m in re.findall(r"Host does not name this machine.*suppressed=(\d+)", text))
    summary = sum(int(m) for m in re.findall(r"suppressed (\d+) similar log lines \(host\)", text))
    assert len(written) + inline + summary == 300, (len(written), inline, summary)
    # The access lines of those requests have their own budget (by code).
    access = [line for line in text.splitlines() if 'code="WC731"' in line]
    assert 20 <= len(access) <= 40, len(access)


def test_handler_tracebacks_over_stdio_are_budgeted_and_never_block(pkg):
    """The stdio transport, with stderr a pipe nobody reads: 600 calls of a tool that raises
    (each a 2 KB traceback) all answer, and stderr holds a budgeted number of tracebacks."""
    messages = [INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    messages += [call("boom", {"n": i}, rid=10 + i) for i in range(600)]
    proc = subprocess.Popen([str(pkg["acme"]), "mcp", "serve"], cwd=pkg["root"] / "work", stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=env(ACME_API_TOKEN=TOKEN, WEBCORTEX_LOG="info"))
    answers: dict = {}

    def read() -> None:
        for line in proc.stdout:
            msg = json.loads(line)
            answers[msg.get("id")] = msg

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    for m in messages:
        proc.stdin.write((json.dumps(m) + "\n").encode())
    proc.stdin.flush()
    deadline = time.time() + 120
    while len([k for k in list(answers) if isinstance(k, int) and k >= 10]) < 600:  # list(): atomic on 3.14t
        assert time.time() < deadline, f"{len(answers)} answers: the server stalled"
        assert proc.poll() is None or len(answers) >= 601
        time.sleep(0.05)
    assert all(answers[10 + i]["result"]["isError"] for i in range(600))
    proc.stdin.close()
    err = proc.stderr.read().decode()
    proc.wait(30)
    tracebacks = err.count("unhandled handler exception")
    assert 1 <= tracebacks <= 40, tracebacks
    assert TOKEN not in err
