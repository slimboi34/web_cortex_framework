"""The guard's HTTP client and Upstream against real local servers (HTTP and HTTPS on 127.0.0.1).

Redirect chains and credential stripping, a server that trickles one byte at a time, gzip and
deflate bombs, oversized bodies, TLS verified by name while connecting to the vetted address,
a resolver that answers differently on the next call, and the environment's proxy variables
(ignored). Every case named in the vectors' "redirects" section has a test here.
"""
from __future__ import annotations

import gzip
import http.server
import json
import os
import socket
import ssl
import threading
import time
import zlib
from pathlib import Path

import pytest

from webcortex.guard import _core as core

DATA = Path(__file__).parent / "data" / "guard"
CA = str(DATA / "ca.pem")
TOKEN = "sk-test-0123456789abcdef"


class Recorder(http.server.BaseHTTPRequestHandler):
    """A tiny programmable server: ``routes[path] = callable(handler)``; every request is logged."""

    protocol_version = "HTTP/1.1"
    routes: dict = {}
    log: list = []

    def log_message(self, *args):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        type(self).log.append({"method": self.command, "path": self.path, "headers": dict(self.headers.items()),
                               "body": body})
        route = type(self).routes.get(self.path.split("?")[0]) or type(self).routes.get("*")
        if route is None:
            return self.send(404, b'{"error": "not found"}')
        return route(self)

    def send(self, status, body=b"", headers=None):
        self.send_response(status)
        sent = {k.lower() for k in (headers or {})}
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if "content-length" not in sent and "transfer-encoding" not in sent:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _handle


def serve(tls: bool = False):
    class Handler(Recorder):
        routes = {}
        log = []

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    if tls:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(DATA / "localhost-bundle.pem"))
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    server.handler = Handler
    return server


@pytest.fixture
def servers():
    made = []

    def make(tls=False):
        server = serve(tls)
        made.append(server)
        return server

    yield make
    for server in made:
        server.shutdown()
        server.server_close()


def local_upstream(server, policy=None, scheme="http", **options):
    policy = policy or core.Policy()
    host = "localhost" if scheme == "https" else "127.0.0.1"
    resolver = (lambda h, p: ["127.0.0.1"]) if scheme == "https" else None
    options.setdefault("allow_private", True)
    if scheme == "http":
        options.setdefault("allow_http", True)
    return core.Upstream(policy, "acme", f"{scheme}://{host}:{server.server_port}/v1", resolver=resolver,
                         ca_file=CA if scheme == "https" else None, **options)


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setenv("GUARD_TEST_TOKEN", TOKEN)
    return core.Secret("GUARD_TEST_TOKEN")


# ---------------------------------------------------------------------------- basics --


def test_get_json_with_injected_bearer(servers, secret):
    server = servers()
    server.handler.routes["/v1/issues/7"] = lambda h: h.send(200, b'{"id": 7}', {"Content-Type": "application/json"})
    acme = local_upstream(server, bearer=secret)
    assert acme.get("/issues/{id}", id=7).json() == {"id": 7}
    (entry,) = server.handler.log
    assert entry["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert entry["headers"]["Accept-Encoding"] == "gzip"


@pytest.mark.parametrize("value, path", [
    ("@127.0.0.1:8932/secret", "/v1/issues/%40127.0.0.1%3A8932%2Fsecret"),
    ("a/b?c#d", "/v1/issues/a%2Fb%3Fc%23d"),
    ("..a", "/v1/issues/..a"),
])
def test_path_variables_are_one_segment(servers, value, path):
    server = servers()
    server.handler.routes["*"] = lambda h: h.send(200, b"{}")
    local_upstream(server).get("/issues/{id}", id=value)
    assert server.handler.log[0]["path"] == path


@pytest.mark.parametrize("value", ["..", ".", "../admin", "..%2F..%2Fadmin", "%2E%2E", "a/../../admin"])
def test_dot_segment_path_variables_are_refused(servers, value):
    """Review round 1 (FINDINGS-guard 3): "..", sent as %2E%2E or ..%2F, climbed out of the base
    path on servers that decode then normalise. Now refused before any request."""
    server = servers()
    server.handler.routes["*"] = lambda h: h.send(200, b"{}")
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server).get("/issues/{id}", id=value)
    assert caught.value.reason == "path_invalid"
    assert server.handler.log == []


@pytest.mark.parametrize("template, values", [
    ("//evil.example/x", {}), ("http://evil.example/", {}), ("/x?q=1", {}), ("/x#f", {}), ("x", {}),
    ("/issues/{id}", {}), ("/issues", {"id": 1}), ("/issues/{id}", {"id": ""}), ("/issues/{id}", {"id": None}),
    ("/a\\b", {}), ("/issues/{id", {}),
])
def test_bad_templates_are_refused_before_any_request(servers, template, values):
    server = servers()
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server).get(template, **values)
    assert caught.value.reason == "path_invalid"
    assert server.handler.log == []


def test_upstream_status_maps_and_never_shows_the_token(servers, secret):
    server = servers()
    server.handler.routes["/v1/x"] = lambda h: h.send(401, f"bad token {TOKEN}".encode())
    server.handler.routes["/v1/slow-down"] = lambda h: h.send(429, b"", {"Retry-After": "12"})
    acme = local_upstream(server, bearer=secret)
    with pytest.raises(core.GuardError) as caught:
        acme.get("/x")
    assert (caught.value.reason, caught.value.detail["status"]) == ("upstream_status", 401)
    assert TOKEN not in str(caught.value) and TOKEN not in json.dumps(caught.value.detail)
    with pytest.raises(core.GuardError) as caught:
        acme.get("/slow-down")
    assert caught.value.detail["retry_after"] == 12 and caught.value.retryable is True
    assert acme.get("/x", check=False).status == 401


def test_upstream_log_records_each_call(servers):
    server = servers()
    server.handler.routes["*"] = lambda h: h.send(204)
    acme = local_upstream(server)
    with core.upstream_log() as log:
        acme.delete("/issues/{id}", id=3, check=False)
        acme.head("/issues", check=False)
    assert [(e["method"], e["status"]) for e in log] == [("DELETE", 204), ("HEAD", 204)]
    assert log[0]["origin"] == f"http://127.0.0.1:{server.server_port}"


def test_request_headers_with_crlf_or_nul_are_refused(servers):
    server = servers()
    acme = local_upstream(server)
    for headers in ({"X-A": "a\r\nInjected: 1"}, {"X-A": "a\nb"}, {"X-A": "a\x00b"}, {"Bad Name": "x"},
                    {"X\r\nY": "z"}):
        with pytest.raises(core.GuardError) as caught:
            acme.get("/x", headers=headers)
        assert caught.value.reason == "header_invalid"
    assert server.handler.log == []


def test_request_body_cap(servers):
    server = servers()
    acme = local_upstream(server, max_request_bytes=1000)
    with pytest.raises(core.GuardError) as caught:
        acme.post("/x", data=b"x" * 1001)
    assert (caught.value.kind, caught.value.reason) == ("limit", "input_too_large")
    assert server.handler.log == []


def test_plain_http_and_private_addresses_need_saying(servers):
    policy = core.Policy()
    with pytest.raises(core.GuardError) as caught:
        core.Upstream(policy, "a", "http://api.example.com")
    assert caught.value.reason == "scheme_not_allowed"
    with pytest.raises(core.GuardError) as caught:
        core.Upstream(policy, "a", "https://127.0.0.1:9")
    assert caught.value.reason == "address_refused"
    with pytest.raises(core.GuardError):
        core.Upstream(policy, "a", "https://user:pw@api.example.com")
    with pytest.raises(core.GuardError):
        core.Upstream(policy, "a", "https://api.example.com/v1?key=1")


# ------------------------------------------------------------------------- redirects --


def _redirect(to, status=302):
    return lambda h: h.send(status, b"", {"Location": to})


def test_redirect_not_followed(servers, secret):
    """vector "not_followed": with redirects=0 the client returns the 3xx; Upstream refuses it."""
    server = servers()
    server.handler.routes["/v1/a"] = _redirect("/v1/b")
    acme = local_upstream(server, bearer=secret)
    assert acme.get("/a", check=False).status == 302
    with pytest.raises(core.GuardError) as caught:
        acme.get("/a")
    assert caught.value.reason == "redirect_refused"
    assert [e["path"] for e in server.handler.log] == ["/v1/a", "/v1/a"]


def test_redirect_same_origin_keeps_credentials(servers, secret):
    """vector "same_origin"."""
    server = servers()
    server.handler.routes["/v1/a"] = _redirect("/v1/b")
    server.handler.routes["/v1/b"] = lambda h: h.send(200, b'{"ok": true}')
    acme = local_upstream(server, bearer=secret, redirects=1)
    assert acme.get("/a").json() == {"ok": True}
    assert [e["headers"].get("Authorization") for e in server.handler.log] == [f"Bearer {TOKEN}"] * 2


def test_redirect_cross_origin_declared_drops_credentials(servers, secret):
    """vector "cross_origin_declared": followed, but the second origin gets no Authorization or Cookie."""
    first, second = servers(), servers()
    policy = core.Policy()
    policy.add_origin(core.Origin.parse(f"http://127.0.0.1:{second.server_port}", allow_private=True))
    second.handler.routes["*"] = lambda h: h.send(200, b'{"there": 1}')
    first.handler.routes["/v1/a"] = _redirect(f"http://127.0.0.1:{second.server_port}/landing")
    acme = local_upstream(first, policy, bearer=secret, redirects=1, headers={"Cookie": "sid=1", "X-Keep": "yes"})
    assert acme.get("/a").json() == {"there": 1}
    (landed,) = second.handler.log
    assert "Authorization" not in landed["headers"] and "Cookie" not in landed["headers"]
    assert "X-Keep" not in landed["headers"]   # round 2: only the safelist crosses origins


def test_redirect_cross_origin_undeclared_is_refused(servers, secret):
    """vector "cross_origin_undeclared": the second server never sees a request."""
    first, second = servers(), servers()
    first.handler.routes["/v1/a"] = _redirect(f"http://127.0.0.1:{second.server_port}/stolen")
    acme = local_upstream(first, bearer=secret, redirects=3)
    with pytest.raises(core.GuardError) as caught:
        acme.get("/a")
    assert caught.value.reason == "redirect_refused"
    assert second.handler.log == []


def test_redirect_https_to_http_is_refused(servers, secret):
    """vector "https_to_http": a downgrade is refused even to a declared http origin."""
    tls, plain = servers(tls=True), servers()
    policy = core.Policy()
    policy.add_origin(core.Origin.parse(f"http://127.0.0.1:{plain.server_port}", allow_private=True))
    tls.handler.routes["/v1/a"] = _redirect(f"http://127.0.0.1:{plain.server_port}/x")
    acme = local_upstream(tls, policy, scheme="https", bearer=secret, redirects=2)
    with pytest.raises(core.GuardError) as caught:
        acme.get("/a")
    assert caught.value.reason == "redirect_refused"
    assert plain.handler.log == []


def test_redirect_loop_is_refused(servers):
    """vector "loop"."""
    server = servers()
    server.handler.routes["/v1/a"] = _redirect("/v1/a")
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server, redirects=5).get("/a")
    assert caught.value.reason == "redirect_refused"
    assert len(server.handler.log) == 6


def test_redirect_count_is_capped(servers):
    """vector "count": three hops with redirects=2."""
    server = servers()
    server.handler.routes["/v1/1"] = _redirect("/v1/2")
    server.handler.routes["/v1/2"] = _redirect("/v1/3")
    server.handler.routes["/v1/3"] = _redirect("/v1/4")
    server.handler.routes["/v1/4"] = lambda h: h.send(200, b"{}")
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server, redirects=2).get("/1")
    assert caught.value.reason == "redirect_refused" and caught.value.detail["limit"] == 2


def test_redirect_to_metadata_is_refused(servers, secret):
    """vector "to_metadata": never connects to 169.254.169.254."""
    server = servers()
    server.handler.routes["/v1/a"] = _redirect("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server, bearer=secret, redirects=3).get("/a")
    assert caught.value.reason == "redirect_refused"
    assert TOKEN not in str(caught.value)


def test_303_after_post_becomes_get_without_body(servers):
    server = servers()
    server.handler.routes["/v1/a"] = _redirect("/v1/b", 303)
    server.handler.routes["/v1/b"] = lambda h: h.send(200, b"{}")
    local_upstream(server, redirects=1).post("/a", json={"x": 1})
    assert [(e["method"], e["body"]) for e in server.handler.log] == [("POST", b'{"x":1}'), ("GET", b"")]


# --------------------------------------------------------------------- time and size --


def test_a_trickling_server_is_cut_at_the_deadline(servers):
    server = servers()

    def trickle(h):
        h.send_response(200)
        h.send_header("Content-Length", "1000")
        h.end_headers()
        for _ in range(100):
            try:
                h.wfile.write(b"x")
                h.wfile.flush()
            except OSError:
                return
            time.sleep(0.1)

    server.handler.routes["/v1/slow"] = trickle
    started = time.perf_counter()
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server, timeout=0.8).get("/slow")
    elapsed = time.perf_counter() - started
    assert caught.value.reason == "timeout"
    assert elapsed < 3.0


def test_trickled_headers_are_cut_too(servers):
    server = servers()

    def slow_headers(h):
        for chunk in (b"HTTP/1.1 200 OK\r\n", b"X-A: 1\r\n", b"X-B: 2\r\n", b"X-C: 3\r\n", b"X-D: 4\r\n") * 20:
            try:
                h.wfile.write(chunk)
                h.wfile.flush()
            except OSError:
                return
            time.sleep(0.1)

    server.handler.routes["/v1/h"] = slow_headers
    started = time.perf_counter()
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server, timeout=0.6).get("/h")
    assert caught.value.reason == "timeout" and time.perf_counter() - started < 3.0


def test_the_call_deadline_cuts_a_long_upstream_timeout(servers):
    server = servers()

    def sleepy(h):
        time.sleep(3)
        h.send(200, b"{}")

    server.handler.routes["/v1/s"] = sleepy
    started = time.perf_counter()
    with core.deadline_scope(time.monotonic() + 0.4):
        with pytest.raises(core.GuardError) as caught:
            local_upstream(server, timeout=30).get("/s")
    assert caught.value.reason == "timeout" and time.perf_counter() - started < 2.5


def test_a_spent_deadline_refuses_before_connecting(servers):
    server = servers()
    with core.deadline_scope(time.monotonic() - 1):
        with pytest.raises(core.GuardError) as caught:
            local_upstream(server).get("/x")
    assert (caught.value.kind, caught.value.reason) == ("limit", "timeout")
    assert server.handler.log == []


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "raw-deflate"])
def test_decompression_bombs_are_capped(servers, encoding):
    server = servers()
    payload = b"\0" * (20 * 1024 * 1024)
    if encoding == "gzip":
        body = gzip.compress(payload, 9)
    elif encoding == "deflate":
        body = zlib.compress(payload, 9)
    else:
        compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
        body = compressor.compress(payload) + compressor.flush()
    header = "gzip" if encoding == "gzip" else "deflate"
    server.handler.routes["/v1/bomb"] = lambda h: h.send(200, body, {"Content-Encoding": header})
    assert len(body) < 100_000
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server, max_response_bytes=1024 * 1024).get("/bomb")
    assert caught.value.reason == "response_too_large"


def test_gzip_under_the_cap_is_inflated(servers):
    server = servers()
    server.handler.routes["/v1/z"] = lambda h: h.send(200, gzip.compress(b'{"a": 1}'), {"Content-Encoding": "gzip"})
    assert local_upstream(server).get("/z").json() == {"a": 1}


def test_oversized_bodies_are_refused(servers):
    server = servers()
    server.handler.routes["/v1/big"] = lambda h: h.send(200, b"x" * 300_000)

    def chunked(h):
        h.send_response(200)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        for _ in range(50):
            try:
                h.wfile.write(b"2710\r\n" + b"y" * 10000 + b"\r\n")
            except OSError:
                return
        h.wfile.write(b"0\r\n\r\n")

    server.handler.routes["/v1/chunked"] = chunked
    acme = local_upstream(server, max_response_bytes=100_000)
    for path in ("/big", "/chunked"):
        with pytest.raises(core.GuardError) as caught:
            acme.get(path)
        assert caught.value.reason == "response_too_large"


def test_unreachable_is_retryable(servers):
    server = servers()
    port = server.server_port
    server.shutdown()
    server.server_close()
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server).get("/x")
    assert caught.value.reason in ("unreachable", "timeout") and caught.value.retryable
    assert str(port) in str(caught.value)


# ------------------------------------------------------------------------------- TLS --


def test_tls_verified_by_name_while_connecting_to_the_vetted_address(servers):
    server = servers(tls=True)
    server.handler.routes["/v1/ok"] = lambda h: h.send(200, b'{"tls": true}')
    acme = local_upstream(server, scheme="https")
    assert acme.get("/ok").json() == {"tls": True}


def test_tls_name_mismatch_is_refused(servers):
    server = servers(tls=True)
    server.handler.routes["*"] = lambda h: h.send(200, b"{}")
    acme = core.Upstream(core.Policy(), "acme", f"https://127.0.0.1:{server.server_port}", allow_private=True,
                         ca_file=CA)
    with pytest.raises(core.GuardError) as caught:
        acme.get("/x")
    assert caught.value.reason == "tls_failed"


def test_tls_unknown_ca_is_refused(servers):
    server = servers(tls=True)
    acme = core.Upstream(core.Policy(), "acme", f"https://localhost:{server.server_port}", allow_private=True,
                         resolver=lambda h, p: ["127.0.0.1"])
    with pytest.raises(core.GuardError) as caught:
        acme.get("/x")
    assert caught.value.reason == "tls_failed"


# ------------------------------------------------------------------- DNS and proxies --


def test_each_request_is_vetted_again_when_the_answer_changes(servers):
    server = servers()
    server.handler.routes["*"] = lambda h: h.send(200, b"{}")
    answers = [["127.0.0.1"], ["169.254.169.254"], ["127.0.0.1", "10.0.0.1"]]
    calls = []

    def resolver(host, port):
        calls.append(host)
        return answers[len(calls) - 1]

    acme = core.Upstream(core.Policy(), "acme", f"http://flip.test:{server.server_port}", allow_private=True,
                         allow_http=True, resolver=resolver)
    assert acme.get("/x").status == 200
    with pytest.raises(core.GuardError) as caught:
        acme.get("/x")
    assert (caught.value.reason, caught.value.detail["class"]) == ("address_refused", "metadata")
    assert acme.get("/x").status == 200  # 10.0.0.1 is private, which allow_private permits
    assert len(calls) == 3 and len(server.handler.log) == 2


def test_proxy_variables_are_ignored(servers, monkeypatch):
    server, proxy = servers(), servers()
    server.handler.routes["*"] = lambda h: h.send(200, b"{}")
    proxy.handler.routes["*"] = lambda h: h.send(200, b'{"via": "proxy"}')
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.server_port}")
    monkeypatch.setenv("NO_PROXY", "")
    assert local_upstream(server).get("/x").json() == {}
    assert proxy.handler.log == []


def test_a_name_that_resolves_to_loopback_is_refused_without_allow_private():
    acme = core.Upstream(core.Policy(), "acme", "https://api.acme.test", resolver=lambda h, p: ["127.0.0.1"])
    with pytest.raises(core.GuardError) as caught:
        acme.get("/x")
    assert (caught.value.reason, caught.value.detail["class"]) == ("address_refused", "loopback")


def test_response_helpers():
    response = core.Response(200, "OK", [("Content-Type", "text/plain; charset=latin-1")], "café".encode("latin-1"),
                             "https://a.example/x")
    assert response.text == "café" and response.headers["content-type"].startswith("text/plain")
    assert response.ok and response.content == response.bytes
    with pytest.raises(core.GuardError) as caught:
        response.json()
    assert caught.value.reason == "upstream_invalid"


def test_basic_auth_value_is_registered_for_redaction(servers, monkeypatch):
    monkeypatch.setenv("GUARD_BASIC_PW", "correct-horse-battery")
    server = servers()
    server.handler.routes["*"] = lambda h: h.send(200, b"{}")
    acme = local_upstream(server, basic=("bot", core.Secret("GUARD_BASIC_PW")))
    acme.get("/x")
    header = server.handler.log[0]["headers"]["Authorization"]
    assert header.startswith("Basic ")
    assert header.split()[1] not in core.redact(f"leaked {header.split()[1]}")


# -- review round 1 (FINDINGS-guard 4, 8; wc-net 3) ----------------------------------------------

def test_a_secret_in_headers_is_dropped_on_a_cross_origin_redirect(servers, monkeypatch):
    """t04 #1: a per-call headers= Secret (X-App-Key) reached the redirect's second origin."""
    monkeypatch.setenv("GUARD_APP_KEY", "appkey-9876543210fedcba")
    key = core.Secret("GUARD_APP_KEY")
    first, second = servers(), servers()
    policy = core.Policy()
    policy.add_origin(core.Origin.parse(f"http://127.0.0.1:{second.server_port}", allow_private=True))
    second.handler.routes["*"] = lambda h: h.send(200, b"{}")
    first.handler.routes["/v1/a"] = _redirect(f"http://127.0.0.1:{second.server_port}/landing")
    acme = local_upstream(first, policy, redirects=1)
    acme.get("/a", headers={"X-App-Key": key, "X-Built": "Token appkey-9876543210fedcba", "X-Keep": "yes"})
    assert first.handler.log[0]["headers"]["X-App-Key"] == "appkey-9876543210fedcba"
    (landed,) = second.handler.log
    assert "X-App-Key" not in landed["headers"] and "X-Built" not in landed["headers"]


def test_superscript_digits_are_refused_not_crashing(servers):
    """t04 #2: str.isdigit() took "²", then int() raised ValueError out of the guard."""
    server = servers()
    server.handler.routes["/v1/retry"] = lambda h: h.send(429, b"", {"Retry-After": "²"})
    server.handler.routes["/v1/cl"] = lambda h: h.send(200, b"{}", {"Content-Length": "2", "X-N": "¹"})
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server).get("/retry")
    assert caught.value.reason == "upstream_status" and caught.value.detail.get("retry_after") is None
    with pytest.raises(core.GuardError) as caught:
        core.vet_url(core.Policy(), "http://127.0.0.1:8²/x")
    assert caught.value.reason == "url_invalid"
    assert core._digits("12") and not core._digits("²") and not core._digits("") and not core._digits("١")


def test_a_header_value_outside_latin1_is_refused_without_echo(servers):
    """t18: http.client raised UnicodeEncodeError carrying the value ('Bearer tok-€-…')."""
    server = servers()
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server).get("/x", headers={"X-Token": "Bearer tok-€-0123456789"})
    assert caught.value.reason == "header_invalid"
    assert "tok-" not in str(caught.value) and "tok-" not in repr(caught.value.detail)
    assert server.handler.log == []


def test_the_host_header_cannot_be_set(servers):
    server = servers()
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server).get("/x", headers={"Host": "internal-admin.local"})
    assert caught.value.reason == "header_invalid"


@pytest.mark.parametrize("charset, decoded", [
    ("utf-8", "hé"), ("latin-1", "hÃ©"), ("unicode_escape", "hé"), ("punycode", "hé"),
    ("rot13", "hé"), ("x-no-such", "hé"),
])
def test_response_text_decodes_only_allowlisted_charsets(charset, decoded):
    """t04 #3 / t05: an upstream charset of unicode_escape turned "\\x1b" text into escapes, and
    punycode on 1 MB took 10 s of CPU; only UTF-8/16/32, Latin-1 and ASCII are honoured."""
    response = core.Response(200, "OK", [("Content-Type", f"text/plain; charset={charset}")], "hé".encode(), "x")
    started = time.monotonic()
    assert response.text == decoded
    slow = core.Response(200, "OK", [("Content-Type", "text/plain; charset=punycode")], b"a" * 1_000_000, "x")
    slow.text
    assert time.monotonic() - started < 1.0


def test_connection_close_keeps_the_deadline(servers):
    """wc-net t06: http.client hands the socket to a "Connection: close" response and drops
    conn.sock, so the watchdog found nothing to shut and a drip ran to 15 s on timeout=2."""
    server = servers()

    def drip(h):
        h.send_response(200)
        h.send_header("Content-Length", "40")
        h.send_header("Connection", "close")
        h.end_headers()
        for _ in range(40):
            time.sleep(0.1)
            try:
                h.wfile.write(b"a")
                h.wfile.flush()
            except OSError:
                return

    server.handler.routes["/v1/drip"] = drip
    started = time.monotonic()
    with pytest.raises(core.GuardError) as caught:
        local_upstream(server, timeout=0.6).get("/drip")
    assert caught.value.reason == "timeout"
    assert time.monotonic() - started < 2.0


def test_redirect_cross_origin_safelist(servers):
    """vector "cross_origin_safelist" (round 2, G3): a runtime JWT in X-Session and an unregistered
    X-Api-Key crossed origins, because only secret-looking headers were dropped. Now a redirect to
    another origin keeps Accept, Accept-Language, Content-Type and User-Agent, nothing else."""
    first, second = servers(), servers()
    policy = core.Policy()
    policy.add_origin(core.Origin.parse(f"http://127.0.0.1:{second.server_port}", allow_private=True))
    second.handler.routes["*"] = lambda h: h.send(200, b"{}")
    first.handler.routes["/v1/a"] = _redirect(f"http://127.0.0.1:{second.server_port}/landing", status=307)
    acme = local_upstream(first, policy, redirects=1)
    sent = {"X-Session": "eyJhbGciOiJIUzI1NiJ9.e30.runtime-jwt", "X-Api-Key": "unregistered-key-123", "Accept": "text/plain",
            "Accept-Language": "en", "User-Agent": "acme/1", "X-Trace": "abc", "Content-Type": "application/json"}
    acme.get("/a", headers=sent)   # round 3: a 307 carrying a body to another origin is refused outright
    (landed,) = second.handler.log
    got = {k.lower() for k in landed["headers"]}
    assert not got & {"x-session", "x-api-key", "x-trace", "authorization", "cookie"}
    assert landed["headers"]["Accept"] == "text/plain" and landed["headers"]["User-Agent"] == "acme/1"
    assert landed["headers"]["Accept-Language"] == "en" and landed["headers"]["Content-Type"] == "application/json"



@pytest.mark.parametrize("status", [307, 308])
def test_a_cross_origin_307_with_a_body_is_refused(servers, status):
    """r3_b (round 3 H2): a 307 to another origin re-sent the body ({"client_secret": ...})."""
    first, second = servers(), servers()
    policy = core.Policy()
    policy.add_origin(core.Origin.parse(f"http://127.0.0.1:{second.server_port}", allow_private=True))
    second.handler.routes["*"] = lambda h: h.send(200, b"{}")
    first.handler.routes["/v1/token"] = _redirect(f"http://127.0.0.1:{second.server_port}/token", status=status)
    first.handler.routes["/v1/page"] = _redirect(f"http://127.0.0.1:{second.server_port}/page", status=status)
    acme = local_upstream(first, policy, redirects=1)
    with pytest.raises(core.GuardError) as caught:
        acme.post("/token", json={"client_id": "acme", "client_secret": "s3cr3t-value"})
    assert caught.value.reason == "redirect_refused" and caught.value.detail["to"] == "cross_origin_body"
    assert second.handler.log == []
    acme.get("/page")   # no body: followed
    assert [entry["path"] for entry in second.handler.log] == ["/page"]
