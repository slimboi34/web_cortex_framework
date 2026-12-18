"""Review round 1, network (FINDINGS-wc-net, decisions D4 and D5): each repro as a regression
test. Every test here failed before its fix.

t01  `mcp serve --http --host [::1] --no-token` turned the Host check off (Rust parsed "[::1]"
     as no address); `--host ::1` / `localhost` refused to start.
t18  `webcortex run --host 0.0.0.0` / app.run() with WEBCORTEX_HOST served every tool to the LAN
     with no token and no Host check (WC730 was enforced by `mcp serve --http` only).
t04  proxy tools forwarded undeclared arguments as upstream query parameters, with the server's
     credential.
t03  the proxy path value "." reached the upstream as a dot segment.
t15  the unauthenticated health check gave name, version, tool count and pending approvals.
t12  partial-header sockets exhausted the descriptor limit and refused authenticated clients.
t14/t19  remote --url: proxy variables honoured (bearer to the proxy), plain http to another
     machine sent the token, the URL's password echoed in errors, no response size limit.
"""
from __future__ import annotations

import json
import os
import resource
import socket
import subprocess
import sys
import threading
import time

import pytest

from standalone_helpers import call, env, free_port, http_server, make_package, raw
from webcortex.testing import FakeUpstream

TOKEN = "review-net-api-token-0123456789"
MCP_TOKEN = "review-net-mcp-token-0123456789"
PROXY = '''
import os as _os
api = app.upstream("api", _os.environ.get("UP_URL", "http://127.0.0.1:9/v1"), bearer=token, allow_http=True,
                   allow_private=True)
app.proxy("GET", "/items/{id}", upstream="api", tool=True, tool_name="proxy_item", read_only=True)
'''


@pytest.fixture(scope="module")
def pkg(tmp_path_factory):
    pkg = make_package(tmp_path_factory.mktemp("net"), extra=PROXY)
    (pkg["root"] / "work").mkdir()
    return pkg


def rpc(port: int, message: dict, *, host: str, connect: str = "127.0.0.1", family=socket.AF_INET,
        token: str | None = None) -> tuple[int, dict | bytes]:
    body = json.dumps(message).encode()
    lines = ["POST /_webcortex/mcp HTTP/1.1", f"Host: {host}", "Content-Type: application/json",
             "Accept: application/json", f"Content-Length: {len(body)}", "Connection: close"]
    if token:
        lines.append(f"Authorization: Bearer {token}")
    with socket.socket(family) as s:
        s.settimeout(10)
        s.connect((connect, port))
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
        out = b""
        while chunk := s.recv(65536):
            out += chunk
    head, _, rest = out.partition(b"\r\n\r\n")
    try:
        return int(head.split()[1]), json.loads(rest)
    except ValueError:
        return int(head.split()[1]), rest


def ipv6_available() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


# -- t01: [::1] ------------------------------------------------------------------------------

@pytest.mark.skipif(not ipv6_available(), reason="no IPv6 loopback")
@pytest.mark.parametrize("host_arg", ["[::1]", "::1"])
def test_an_ipv6_loopback_bind_keeps_the_host_check(pkg, host_arg):
    port = free_port()
    argv = [pkg["acme"], "mcp", "serve", "--http", "--host", host_arg, "--port", str(port), "--no-token"]
    proc = subprocess.Popen([str(a) for a in argv], cwd=pkg["root"] / "work", stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=env(ACME_API_TOKEN=TOKEN))
    try:
        deadline = time.time() + 30
        while True:
            assert proc.poll() is None, f"--host {host_arg} did not start"
            try:
                socket.create_connection(("::1", port), timeout=0.3).close()
                break
            except OSError:
                assert time.time() < deadline
                time.sleep(0.1)
        rebinding = rpc(port, call("token_length"), host=f"rebind.evil.example:{port}", connect="::1",
                        family=socket.AF_INET6)
        assert rebinding[0] == 403 and rebinding[1]["error"]["code"] == "WC731"
        own = rpc(port, call("token_length"), host=f"[::1]:{port}", connect="::1", family=socket.AF_INET6)
        assert own[0] == 200
    finally:
        proc.kill()
        proc.wait(10)


def test_localhost_is_a_listen_address(pkg):
    port = free_port()
    with http_server([pkg["acme"], "mcp", "serve", "--http", "--host", "localhost", "--port", str(port),
                      "--no-token"], cwd=pkg["root"] / "work", environ=env(ACME_API_TOKEN=TOKEN), port=port):
        assert rpc(port, call("token_length"), host="evil.example")[0] == 403
        assert rpc(port, call("token_length"), host=f"localhost:{port}")[0] == 200


# -- t18: every bind path ----------------------------------------------------------------------

def test_webcortex_run_on_all_interfaces_needs_a_token(pkg):
    """The same rule as `mcp serve --http`, enforced where the socket is bound."""
    port = free_port()
    server = pkg["site"] / "acme_tools" / "server.py"
    webcortex = os.path.join(os.path.dirname(sys.executable), "webcortex")
    done = subprocess.run([webcortex, "run", f"{server}:app", "--host", "0.0.0.0", "--port", str(port)],
                          cwd=pkg["root"] / "work", capture_output=True, text=True, timeout=60,
                          env=env(ACME_API_TOKEN=TOKEN, PYTHONPATH=str(pkg["site"])))
    assert done.returncode != 0
    assert "WC730" in done.stdout + done.stderr


def test_app_run_with_webcortex_host_needs_a_token(pkg):
    port = free_port()
    code = "from acme_tools import server\nserver.app.run()\n"
    done = subprocess.run([str(pkg["python"]), "-c", code], cwd=pkg["root"] / "work", capture_output=True,
                          text=True, timeout=60,
                          env=env(ACME_API_TOKEN=TOKEN, WEBCORTEX_HOST="0.0.0.0", WEBCORTEX_PORT=str(port)))
    assert done.returncode != 0 and "WC730" in done.stdout + done.stderr


# -- t04, t03: proxy arguments -------------------------------------------------------------------

@pytest.fixture(scope="module")
def proxied(pkg):
    with FakeUpstream({"GET /v1/items/7": {"id": 7}}) as fake:
        port = free_port()
        with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--no-token"],
                         cwd=pkg["root"] / "work", environ=env(ACME_API_TOKEN=TOKEN, UP_URL=fake.url + "/v1"),
                         port=port):
            yield port, fake


def test_the_proxy_schema_is_closed(proxied):
    port, _ = proxied
    status, answer = rpc(port, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, host=f"127.0.0.1:{port}")
    tool = next(t for t in answer["result"]["tools"] if t["name"] == "proxy_item")
    assert tool["inputSchema"]["additionalProperties"] is False


def test_undeclared_proxy_arguments_are_refused_and_nothing_is_sent(proxied):
    port, fake = proxied
    before = len(fake.requests)
    status, answer = rpc(port, call("proxy_item", {"id": "7", "user_id": "someone-else", "include": "secrets"}),
                         host=f"127.0.0.1:{port}")
    result = answer["result"]
    assert result["isError"] is True and result["structuredContent"]["error"]["code"] == "WC206"
    assert "unknown argument" in result["structuredContent"]["error"]["message"]
    assert len(fake.requests) == before, "nothing reached the upstream"
    ok = rpc(port, call("proxy_item", {"id": "7"}), host=f"127.0.0.1:{port}")[1]["result"]
    assert not ok.get("isError") and fake.requests[-1]["path"] == "/v1/items/7"


@pytest.mark.parametrize("value", [".", "%2e", "%2E", "..", "%2e%2e"])
def test_a_dot_segment_path_value_is_refused(proxied, value):
    port, fake = proxied
    before = len(fake.requests)
    result = rpc(port, call("proxy_item", {"id": value}), host=f"127.0.0.1:{port}")[1]["result"]
    assert result["isError"] is True
    assert len(fake.requests) == before, f"{value!r} reached the upstream as {fake.requests[before:]}"


# -- t15: health -------------------------------------------------------------------------------

def test_unauthenticated_health_says_only_ok(pkg):
    port = free_port()
    with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--token-env", "ACME_MCP_TOKEN"],
                     cwd=pkg["root"] / "work", environ=env(ACME_API_TOKEN=TOKEN, ACME_MCP_TOKEN=MCP_TOKEN),
                     port=port):
        status, body = raw(port, "GET", "/_webcortex/health", [("Host", f"127.0.0.1:{port}")])
        assert status == 200 and json.loads(body) == {"ok": True}


# -- t12: descriptors -------------------------------------------------------------------------

def _open_descriptors(pid: int) -> int | None:
    """How many descriptors process ``pid`` holds (Linux /proc, else lsof), or None."""
    if os.path.isdir(f"/proc/{pid}/fd"):
        return len(os.listdir(f"/proc/{pid}/fd"))
    lsof = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "lsof"
    try:
        out = subprocess.run([lsof, "-n", "-P", "-p", str(pid), "-F", "f"], capture_output=True, text=True,
                             timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return sum(1 for line in out.splitlines() if line.startswith("f") and line[1:].isdigit())


def _idle_descriptors(pkg, port) -> int:
    """The server's descriptors once it is up and idle: what the limit must leave room above.
    Free-threaded 3.14 on macOS starts with far more than the GIL build."""
    proc = subprocess.Popen([str(pkg["acme"]), "mcp", "serve", "--http", "--port", str(port), "--token-env",
                             "ACME_MCP_TOKEN"], cwd=pkg["root"] / "work", stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, env=env(ACME_API_TOKEN=TOKEN, ACME_MCP_TOKEN=MCP_TOKEN))
    try:
        deadline = time.time() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
                break
            except OSError:
                assert time.time() < deadline and proc.poll() is None
                time.sleep(0.1)
        time.sleep(0.5)
        return _open_descriptors(proc.pid) or 128
    finally:
        proc.kill()
        proc.wait(10)


@pytest.mark.skipif(sys.platform == "win32", reason="RLIMIT_NOFILE")
def test_partial_header_sockets_cannot_exhaust_descriptors(pkg):
    """300 connections that never finish their headers, against a server limited to its idle
    descriptors plus 128 (at least 256): the connection cap (64) keeps descriptors free, the 10 s
    header timeout frees the held slots, and an authenticated client is served within 15 s."""
    baseline = _idle_descriptors(pkg, free_port())
    cap = max(256, baseline + 128)
    port = free_port()
    log = pkg["root"] / "work" / f"loris-{port}.log"
    limit = lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (cap, cap))  # noqa: E731
    with open(log, "w") as out:
        proc = subprocess.Popen([str(pkg["acme"]), "mcp", "serve", "--http", "--port", str(port), "--token-env",
                                 "ACME_MCP_TOKEN"], cwd=pkg["root"] / "work", stdout=out, stderr=subprocess.STDOUT,
                                env=env(ACME_API_TOKEN=TOKEN, ACME_MCP_TOKEN=MCP_TOKEN), preexec_fn=limit)
    socks: list = []
    try:
        deadline = time.time() + 30
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
                break
            except OSError:
                assert time.time() < deadline and proc.poll() is None
                time.sleep(0.1)
        for _ in range(300):
            try:
                s = socket.create_connection(("127.0.0.1", port), timeout=2)
                s.sendall(b"POST /_webcortex/mcp HTTP/1.1\r\nHost: 127.0.0.1\r\n")
                socks.append(s)
            except OSError:
                pass
        started = time.monotonic()
        served = None
        while time.monotonic() - started < 15:
            try:
                status, _ = rpc(port, call("token_length"), host=f"127.0.0.1:{port}", token=MCP_TOKEN)
                if status == 200:
                    served = time.monotonic() - started
                    break
            except (OSError, IndexError, ValueError):
                pass
            time.sleep(0.5)
        assert served is not None, "an authenticated client was not served within 15 s"
        assert proc.poll() is None
    finally:
        for s in socks:
            s.close()
        proc.kill()
        proc.wait(10)
    assert "accept failed" not in log.read_text(), f"the descriptor limit was reached ({baseline} idle, limit {cap})"


# -- t14, t19: remote --url ----------------------------------------------------------------------

def test_remote_mode_ignores_proxy_variables(monkeypatch):
    """A listening 'proxy' never sees the bearer token, for a loopback URL or any other."""
    from webcortex import mcptools

    seen: list = []
    proxy = socket.socket()
    proxy.bind(("127.0.0.1", 0))
    proxy.listen(8)
    proxy.settimeout(5)

    def accept() -> None:
        try:
            conn, _ = proxy.accept()
            seen.append(conn.recv(65536))
            conn.close()
        except OSError:
            pass

    threading.Thread(target=accept, daemon=True).start()
    proxy_url = f"http://127.0.0.1:{proxy.getsockname()[1]}"
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy_url)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    client = mcptools.RemoteMCP(f"http://127.0.0.1:{free_port()}/_webcortex/mcp", token=MCP_TOKEN, timeout=2)
    with pytest.raises(mcptools.MCPTransportError):
        client.rpc("tools/list")
    time.sleep(0.3)
    proxy.close()
    assert not any(MCP_TOKEN.encode() in s for s in seen), "the token went to the proxy"


def test_remote_mode_refuses_a_credential_over_plain_http_to_another_machine():
    from webcortex import mcptools

    with pytest.raises(mcptools.MCPTransportError) as caught:
        mcptools.RemoteMCP("http://10.255.255.1:8765/_webcortex/mcp", token=MCP_TOKEN)
    assert caught.value.code == "WC108" and "--insecure-http" in caught.value.message
    mcptools.RemoteMCP("http://10.255.255.1:8765/_webcortex/mcp", token=MCP_TOKEN, insecure_http=True)
    mcptools.RemoteMCP("https://10.255.255.1:8765/_webcortex/mcp", token=MCP_TOKEN)
    mcptools.RemoteMCP("http://127.0.0.1:8765/_webcortex/mcp", token=MCP_TOKEN)
    mcptools.RemoteMCP("http://10.255.255.1:8765/_webcortex/mcp")  # no credential, nothing to protect


def test_remote_mode_errors_never_echo_the_password_or_query():
    from webcortex import mcptools

    client = mcptools.RemoteMCP(f"http://admin:hunter2-password@127.0.0.1:{free_port()}/mcp?token=query-secret-1",
                                timeout=2)
    with pytest.raises(mcptools.MCPTransportError) as caught:
        client.rpc("tools/list")
    text = f"{caught.value.message} {caught.value.hint}"
    assert "hunter2-password" not in text and "query-secret-1" not in text and "admin:" not in text
    assert "127.0.0.1" in text


def test_remote_mode_caps_the_response(monkeypatch):
    from webcortex import _http, mcptools

    monkeypatch.setattr(_http, "MAX_RESPONSE", 1024)
    big = {"jsonrpc": "2.0", "id": 1, "result": {"x": "y" * 5000}}
    with FakeUpstream({"POST /mcp": big}) as fake:
        with pytest.raises(mcptools.MCPTransportError) as caught:
            mcptools.RemoteMCP(fake.url + "/mcp", timeout=5).rpc("tools/list")
    assert caught.value.code == "WC217"
