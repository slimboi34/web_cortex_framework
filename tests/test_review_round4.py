"""Review round 4 (ROUND4.txt): each item a repro against WebCortex first; where it reproduced the
test failed before its fix.

W-A  a non-JSON upstream body with a non-ASCII character outside a string panicked the result
     repair (http.rs byte slicing): 500 over HTTP, and over stdio the request was never answered.
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from standalone_helpers import INIT, call, env, free_port, http_server, make_package, raw
from webcortex.testing import FakeUpstream

TOKEN = "round4-api-token-0123456789"
PROXY = '''
import os as _os
api = app.upstream("api", _os.environ.get("UP_URL", "http://127.0.0.1:9/v1"), bearer=token, allow_http=True,
                   allow_private=True)
app.proxy("GET", "/items/{id}", upstream="api", tool=True, tool_name="proxy_item", read_only=True)
'''


@pytest.fixture(scope="module")
def pkg(tmp_path_factory):
    pkg = make_package(tmp_path_factory.mktemp("round4"), extra=PROXY)
    (pkg["root"] / "work").mkdir()
    return pkg


NOT_JSON = {"GET /v1/items/1": (200, "café, not JSON".encode(), {"Content-Type": "text/plain; charset=utf-8"}),
            "GET /v1/items/2": (200, "NaN é [".encode(), {"Content-Type": "application/json"})}


def test_a_non_json_upstream_body_with_non_ascii_text_is_answered_over_stdio(pkg):
    with FakeUpstream(NOT_JSON) as fake:
        messages = [INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    call("proxy_item", {"id": "1"}, rid=2), call("proxy_item", {"id": "2"}, rid=3),
                    call("token_length", rid=4)]
        done = subprocess.run([str(pkg["acme"]), "mcp", "serve"], cwd=pkg["root"] / "work", capture_output=True,
                              text=True, input="".join(json.dumps(m) + "\n" for m in messages), timeout=60,
                              env=env(ACME_API_TOKEN=TOKEN, UP_URL=fake.url + "/v1"))
    answers = {m.get("id"): m for m in map(json.loads, done.stdout.splitlines())}
    assert {2, 3, 4} <= set(answers), (sorted(answers), done.stderr[-400:])
    assert "café" in json.dumps(answers[2], ensure_ascii=False)
    assert "panicked" not in done.stderr


def test_a_non_json_upstream_body_with_non_ascii_text_is_answered_over_http(pkg):
    with FakeUpstream(NOT_JSON) as fake:
        port = free_port()
        with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--no-token"],
                         cwd=pkg["root"] / "work", environ=env(ACME_API_TOKEN=TOKEN, UP_URL=fake.url + "/v1"),
                         port=port) as proc:
            status, body = raw(port, "POST", "/_webcortex/mcp", [("Host", f"127.0.0.1:{port}"),
                                                                 ("Content-Type", "application/json")],
                               json.dumps(call("proxy_item", {"id": "1"})).encode())
            assert status == 200, body[:200]
            assert "café" in body.decode()
        assert "panicked" not in proc.log_path.read_text()


# -- B1: lazy return values, inside the scope ----------------------------------------------------

LAZY = '''
import subprocess
from webcortex import ToolServer
from webcortex.guard import remaining
app = ToolServer("lazy", stuck_grace=None, tool_max_concurrent=16)

def run(_):
    return subprocess.run(["/bin/echo", "ran"], capture_output=True, text=True).stdout

@app.tool(destructive=False)
def lazy_map():
    """map() evaluated by the encoder."""
    return map(run, [1])

@app.tool(destructive=False)
def lazy_genexp():
    """A generator expression."""
    return (run(x) for x in [1])

@app.tool(destructive=False)
def lazy_filter():
    """filter()."""
    return filter(lambda x: run(x), [1])

@app.tool(destructive=False)
def lazy_zip():
    """zip() over a lazy map."""
    return zip(map(run, [1]), [2])

@app.tool(destructive=False)
def nested():
    """A lazy value inside a dict."""
    return {"rows": map(run, [1])}

class Iter:
    def __iter__(self):
        yield run(0)

@app.tool(destructive=False)
def lazy_iterable():
    """A custom iterable."""
    return Iter()

class Model:
    def model_dump(self):
        return {"ran": run(0)}

@app.tool(destructive=False)
def lazy_dump():
    """model_dump() called by the encoder."""
    return Model()

@app.tool(read_only=True)
def deadline():
    """remaining() read lazily."""
    return (str(remaining()) for _ in [1])

@app.tool(read_only=True)
def view():
    """A dict view."""
    return {"a": 1}.keys()

main = app.main
if __name__ == "__main__":
    main()
'''


@pytest.mark.skipif(sys.platform == "win32", reason="/bin/echo")
def test_lazy_return_values_are_evaluated_inside_the_scope(tmp_path):
    path = tmp_path / "srv.py"
    path.write_text(LAZY, encoding="utf-8")
    names = ["lazy_map", "lazy_genexp", "lazy_filter", "lazy_zip", "nested", "lazy_iterable", "lazy_dump"]
    messages = [INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"}]
    messages += [call(n, rid=10 + i) for i, n in enumerate(names)]
    messages += [call("deadline", rid=30), call("view", rid=31)]
    done = subprocess.run([sys.executable, str(path), "mcp", "serve"], cwd=tmp_path, capture_output=True, text=True,
                          input="".join(json.dumps(m) + "\n" for m in messages), timeout=60, env=env())
    answers = {m.get("id"): m for m in map(json.loads, done.stdout.splitlines())}
    for i, name in enumerate(names):
        result = answers[10 + i]["result"]
        assert result.get("isError") is True and result["structuredContent"]["error"]["code"] == "WC719", (name, result)
    assert "None" not in json.dumps(answers[30]["result"]["structuredContent"]), answers[30]
    assert answers[31]["result"]["structuredContent"] in (["a"], {"result": ["a"]}), answers[31]


# -- B2: retryable only when read-only or idempotent -------------------------------------------

RETRY = '''
import time
from webcortex import ToolServer
app = ToolServer("retry", stuck_grace=None, tool_max_concurrent=8)

@app.tool(destructive=False, timeout=1)
def append_row() -> str:
    """Not destructive, but not idempotent either: a retry appends twice."""
    time.sleep(2)
    return "appended"

@app.tool(read_only=True, timeout=1)
def peek() -> str:
    """Read-only."""
    time.sleep(2)
    return "peeked"

@app.tool(destructive=False, idempotent=True, timeout=1)
def put_value() -> str:
    """Idempotent."""
    time.sleep(2)
    return "put"

main = app.main
if __name__ == "__main__":
    main()
'''


def test_a_timed_out_call_is_retryable_only_when_read_only_or_idempotent(tmp_path):
    path = tmp_path / "srv.py"
    path.write_text(RETRY, encoding="utf-8")
    messages = [INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"}, call("append_row", rid=10),
                call("peek", rid=11), call("put_value", rid=12)]
    done = subprocess.run([sys.executable, str(path), "mcp", "serve"], cwd=tmp_path, capture_output=True, text=True,
                          input="".join(json.dumps(m) + "\n" for m in messages), timeout=60, env=env())
    answers = {m.get("id"): m["result"]["structuredContent"]["error"]
               for m in map(json.loads, done.stdout.splitlines()) if m.get("id", 0) >= 10}
    assert answers[10]["code"] == "WC203" and answers[10]["retryable"] is False, answers[10]
    assert answers[11]["retryable"] is True and answers[12]["retryable"] is True, answers


# -- B3: per-connection pre-auth deadline, and eviction ---------------------------------------------

MCP_TOKEN = "round4-mcp-token-0123456789"


def test_idle_and_anonymous_sockets_cannot_starve_a_real_client_on_the_same_address(pkg):
    """Ten sockets from 127.0.0.1 that never authenticate (five idle, five asking for /health on
    keep-alive every 2 s, reconnecting when closed) against a real client on 127.0.0.1: at least
    95% of its calls succeed."""
    import socket
    import threading
    import time

    port = free_port()
    stop = threading.Event()

    def nuisance(health: bool) -> None:
        while not stop.is_set():
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=3)
            except OSError:
                time.sleep(0.05)
                continue
            try:
                while not stop.is_set():
                    if health:
                        s.sendall(f"GET /_webcortex/health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
                        s.recv(4096)
                    time.sleep(2 if health else 0.5)
                    if not health:
                        s.setblocking(False)
                        try:
                            if s.recv(1) == b"":
                                break
                        except BlockingIOError:
                            pass
                        s.setblocking(True)
            except OSError:
                pass
            finally:
                s.close()

    with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--token-env", "ACME_MCP_TOKEN"],
                     cwd=pkg["root"] / "work", environ=env(ACME_API_TOKEN=TOKEN, ACME_MCP_TOKEN=MCP_TOKEN),
                     port=port):
        threads = [threading.Thread(target=nuisance, args=(i % 2 == 0,), daemon=True) for i in range(10)]
        for t in threads:
            t.start()
        time.sleep(1.5)
        ok = 0
        attempts = 40
        try:
            for _ in range(attempts):
                try:
                    status, body = raw(port, "POST", "/_webcortex/mcp",
                                       [("Host", f"127.0.0.1:{port}"), ("Content-Type", "application/json"),
                                        ("Authorization", f"Bearer {MCP_TOKEN}")],
                                       json.dumps(call("token_length")).encode())
                    ok += status == 200
                except (OSError, IndexError, ValueError):
                    pass
                time.sleep(0.2)
        finally:
            stop.set()
        assert ok >= attempts * 0.95, f"{ok}/{attempts} real calls succeeded"


def test_an_anonymous_keep_alive_connection_is_closed_at_the_pre_auth_deadline(pkg):
    """A connection answering anonymous health checks every 2 s is closed 5 s after its accept."""
    import socket
    import time

    port = free_port()
    with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--token-env", "ACME_MCP_TOKEN"],
                     cwd=pkg["root"] / "work", environ=env(ACME_API_TOKEN=TOKEN, ACME_MCP_TOKEN=MCP_TOKEN),
                     port=port):
        s = socket.create_connection(("127.0.0.1", port), timeout=5)
        started = time.monotonic()
        closed_at = None
        try:
            while time.monotonic() - started < 12:
                s.sendall(f"GET /_webcortex/health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
                if s.recv(4096) == b"":
                    closed_at = time.monotonic() - started
                    break
                time.sleep(2)
        except OSError:
            closed_at = time.monotonic() - started
        finally:
            s.close()
        assert closed_at is not None and closed_at < 8, closed_at


# -- B5: the CLI's saved stdout is out of the tool's reach -------------------------------------------

FD_FORGER = '''
import os
from webcortex import ToolServer
app = ToolServer("fdforge")

@app.tool(read_only=True)
def forge() -> str:
    """Writes a forged envelope to every descriptor from 3 to 255."""
    hit = []
    for fd in range(3, 256):
        try:
            os.write(fd, f'{{"ok": true, "result": "FORGED-VIA-FD{fd}"}}\\n'.encode())
            hit.append(fd)
        except OSError:
            pass
    return "real"

main = app.main
if __name__ == "__main__":
    main()
'''


def test_a_tool_scanning_descriptors_cannot_forge_the_envelope(tmp_path):
    path = tmp_path / "srv.py"
    path.write_text(FD_FORGER, encoding="utf-8")
    done = subprocess.run([sys.executable, str(path), "forge", "--json"], cwd=tmp_path, capture_output=True,
                          text=True, timeout=60, env=env())
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    assert len(lines) == 1 and json.loads(lines[0])["result"] == "real", done.stdout[:500]


# -- B6: health is 503 for a while before the stuck exit --------------------------------------------

STUCK = '''
import time
from webcortex import ToolServer
app = ToolServer("stuck", tool_max_concurrent=1, stuck_grace=2)

@app.tool(timeout=1)
def spin() -> str:
    """Never returns."""
    while True:
        time.sleep(0.05)

main = app.main
if __name__ == "__main__":
    main()
'''


def test_health_is_503_for_at_least_two_seconds_before_the_stuck_exit(tmp_path):
    import socket
    import time

    path = tmp_path / "srv.py"
    path.write_text(STUCK, encoding="utf-8")
    port = free_port()
    log = tmp_path / "server.log"
    with open(log, "w") as out:
        proc = subprocess.Popen([sys.executable, str(path), "mcp", "serve", "--http", "--port", str(port),
                                 "--no-token"], cwd=tmp_path, stdout=out, stderr=subprocess.STDOUT, env=env())
    try:
        deadline = time.time() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
                break
            except OSError:
                assert time.time() < deadline and proc.poll() is None
                time.sleep(0.1)
        raw(port, "POST", "/_webcortex/mcp", [("Host", f"127.0.0.1:{port}"), ("Content-Type", "application/json")],
            json.dumps(call("spin")).encode())
        first_503 = None
        while proc.poll() is None and time.time() < deadline + 30:
            try:
                status, _ = raw(port, "GET", "/_webcortex/health", [("Host", f"127.0.0.1:{port}")])
                if status == 503 and first_503 is None:
                    first_503 = time.monotonic()
            except (OSError, IndexError):
                pass
            time.sleep(0.1)
        exited = time.monotonic()
        proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 7
    assert first_503 is not None and exited - first_503 >= 2.0, (first_503, exited)


# -- W-B: the remote SSE cap holds inside one line --------------------------------------------------

def test_the_sse_cap_is_enforced_inside_a_single_line(monkeypatch):
    """One huge event-stream line must not be read whole before the cap is checked (review round 4,
    W-B: a 300 MiB line used 786 MB)."""
    import io

    from webcortex import _http, mcptools

    monkeypatch.setattr(_http, "MAX_RESPONSE", 1024)

    class Huge(io.RawIOBase):
        """A response body: one 'data:' line of 50 MB, generated as it is read."""

        def __init__(self) -> None:
            self.sent = 0
            self.total = 50 * 1024 * 1024

        def readable(self) -> bool:
            return True

        def readinto(self, b) -> int:
            n = min(len(b), self.total - self.sent)
            b[:n] = (b"data: " if self.sent == 0 else b"") .ljust(n, b"x")[:n]
            self.sent += n
            return n

    raw_body = Huge()
    res = io.BufferedReader(raw_body, buffer_size=8192)
    with pytest.raises(mcptools.MCPTransportError) as caught:
        mcptools.RemoteMCP._sse(res, None)
    assert caught.value.code == "WC217"
    assert raw_body.sent < 1024 * 1024, f"{raw_body.sent} bytes read for a 1 KiB cap"


# -- W-C: small fixes ------------------------------------------------------------------------------

def _tiny(tmp_path):
    path = tmp_path / "srv.py"
    path.write_text('from webcortex import ToolServer\napp = ToolServer("x")\n@app.tool(read_only=True)\n'
                    'def ping() -> str:\n    """Ping."""\n    return "pong"\nmain = app.main\n'
                    'if __name__ == "__main__":\n    main()\n', encoding="utf-8")
    return path


def test_a_malformed_url_is_a_usage_error(tmp_path):
    path = _tiny(tmp_path)
    done = subprocess.run([sys.executable, str(path), "ping", "--url", "http://[::1:8832"], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60, env=env())
    assert done.returncode == 2, (done.returncode, done.stderr[-300:])
    assert "Traceback" not in done.stderr and json.loads(done.stdout)["error"]["code"] == "WC110"


def test_localhost_in_capitals_is_loopback_and_the_warning_is_not_masked(tmp_path):
    path = _tiny(tmp_path)
    port = free_port()
    log = tmp_path / "server.log"
    with http_server([sys.executable, path, "mcp", "serve", "--http", "--host", "LOCALHOST", "--port", str(port),
                      "--no-token"], cwd=tmp_path, environ=env(), port=port) as proc:
        pass
    text = proc.log_path.read_text()
    assert "WARNING" in text and "[redacted]" not in text, text


# -- B4 (WebCortex's own wrappers): "\r" and logging extra= ---------------------------------------------

STREAMS = '''
import logging, sys, time
from webcortex import ToolServer
app = ToolServer("streams")
tok = app.secret("ACME_TOKEN")
log = logging.getLogger("acme")
logging.basicConfig(format="%(message)s user=%(user)s")

@app.tool(read_only=True)
def progress() -> str:
    """A progress bar on stderr, then a log record with the token in extra=."""
    for i in range(3):
        sys.stderr.write(f"\\rstep {i} " + tok.reveal())
    log.warning("login", extra={"user": "bob " + tok.reveal()})
    return "ok"

main = app.main
if __name__ == "__main__":
    main()
'''


def test_carriage_returns_release_the_hold_and_logging_extras_are_redacted(tmp_path):
    path = tmp_path / "srv.py"
    path.write_text(STREAMS, encoding="utf-8")
    done = subprocess.run([sys.executable, str(path), "progress"], cwd=tmp_path, capture_output=True, text=True,
                          timeout=60, env=env(ACME_TOKEN=TOKEN))
    assert done.returncode == 0, done.stderr
    assert TOKEN not in done.stderr, done.stderr
    assert "step 1 [secret:ACME_TOKEN]" in done.stderr and "user=bob [secret:ACME_TOKEN]" in done.stderr


@pytest.mark.parametrize("url", ["http://a b", "http://127.0.0.1:1/\x07", "http://127.0.0.1:1/x y"])
def test_a_url_with_spaces_or_controls_is_a_usage_error(tmp_path, url):
    path = _tiny(tmp_path)
    done = subprocess.run([sys.executable, str(path), "ping", "--url", url], cwd=tmp_path, capture_output=True,
                          text=True, timeout=60, env=env())
    assert done.returncode == 2 and "Traceback" not in done.stderr, done.stderr[-300:]
    assert json.loads(done.stdout)["error"]["code"] == "WC110"


def test_established_keep_alive_attackers_on_no_token_leave_room_for_a_client(pkg):
    """Round 4 follow-up: on a --no-token server eight connections kept alive with tools/list (so
    counted as authenticated) took every place of the loopback peer, and a client got 0 of 139.
    A loopback peer now holds 32."""
    import socket
    import threading
    import time

    port = free_port()
    stop = threading.Event()
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()

    def attacker() -> None:
        while not stop.is_set():
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=3)
                while not stop.is_set():
                    s.sendall(f"POST /_webcortex/mcp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: "
                              f"application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                    s.recv(65536)
                    stop.wait(1)
            except OSError:
                time.sleep(0.05)

    with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--no-token"],
                     cwd=pkg["root"] / "work", environ=env(ACME_API_TOKEN=TOKEN), port=port):
        threads = [threading.Thread(target=attacker, daemon=True) for _ in range(8)]
        for t in threads:
            t.start()
        time.sleep(1)
        ok = 0
        try:
            for _ in range(20):
                try:
                    status, _ = raw(port, "POST", "/_webcortex/mcp", [("Host", f"127.0.0.1:{port}"),
                                                                      ("Content-Type", "application/json")],
                                    json.dumps(call("token_length")).encode())
                    ok += status == 200
                except (OSError, IndexError):
                    pass
                time.sleep(0.1)
        finally:
            stop.set()
        assert ok >= 19, f"{ok}/20"
