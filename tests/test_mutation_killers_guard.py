"""Killer tests from the mutation pass over jongo/guard/_core.py (oss-dev playbook B).

Each test pins a boundary or a branch that a mutant changed without any other test noticing:
the redactor's thresholds and output, port and length limits, IPv6 literals, default ports and
flags, single-label wildcard subdomains, redirect statuses and the method a redirect keeps.
The survivors left are listed (with why they are equivalent) in the commit that added this file.
"""
from __future__ import annotations

import http.server
import threading

import pytest

from webcortex.guard import _core as core


# --------------------------------------------------------------------------------- redactor --

def test_the_shortest_registered_value_is_exactly_min_redact():
    redactor = core.Redactor()
    redactor.add("SIX", "abcdef")          # exactly MIN_REDACT: registered
    redactor.add("FIVE", "abcde")          # one shorter: ignored (it would scrub ordinary words)
    assert redactor.scrub("x abcdef y") == "x [secret:SIX] y"
    assert redactor.scrub("x abcde y") == "x abcde y"
    assert redactor.names() == ["SIX"]


def test_an_encoded_form_of_exactly_min_redact_is_registered():
    redactor = core.Redactor()
    redactor.add("S", "a/b:c+")            # URL-encoded forms are longer; base64 of 6 bytes is 8 characters
    assert "[secret:S]" in redactor.scrub("v=" + "YS9iOmMr")


def test_the_longest_form_is_replaced_first():
    redactor = core.Redactor()
    redactor.add("SHORT", "abcdefgh")
    redactor.add("LONG", "abcdefgh-ijklmnop")
    assert redactor.scrub("t=abcdefgh-ijklmnop") == "t=[secret:LONG]"


@pytest.mark.parametrize("text, shown", [
    ("Authorization: Bearer abc123def456", "Authorization: Bearer [redacted]"),
    ("authorization=xyz789xyz789", "authorization=[redacted]"),
    ("Proxy-Authorization: Basic dXNlcjpwYXNz", "Proxy-Authorization: Basic [redacted]"),
    ("bearer abcdef123", "bearer [redacted]"),
    ("token=abc&x=1", "token=[redacted]&x=1"),
    ('{"password": "hunter2"}', '{"password": "[redacted]"}'),
    ("postgres://u:pw@db/x", "postgres://u:***@db/x"),
])
def test_the_exact_masked_text(text, shown):
    assert core.Redactor().scrub(text) == shown


def test_the_cut_is_exactly_the_limit():
    redactor = core.Redactor()
    assert redactor.scrub("a" * 500, 500) == "a" * 500
    cut = redactor.scrub("a" * 501, 500)
    assert len(cut) == 500 and cut.endswith("…") and cut[:499] == "a" * 499
    assert redactor.scrub("abc", 1) == "…"


# ---------------------------------------------------------------------------- origins, urls --

def test_origin_defaults():
    assert core.Origin("https", "api.example.com").port == 443
    assert core.Origin("http", "api.example.com").port == 80
    assert core.Origin("http", "127.0.0.1", 80).allow_private is False
    assert core.Origin.parse("http://127.0.0.1:1").allow_private is False
    policy = core.Policy()
    policy.add_origin(core.Origin("http", "127.0.0.1", 8000))
    with pytest.raises(core.GuardError) as caught:
        core.vet_url(policy, "http://127.0.0.1:8000/")
    assert caught.value.reason == "address_refused"


@pytest.mark.parametrize("port, ok", [(1, True), (65535, True), (0, False), (65536, False)])
def test_origin_port_range(port, ok):
    if ok:
        assert core.Origin("https", "api.example.com", port).port == port
    else:
        with pytest.raises(core.GuardError):
            core.Origin("https", "api.example.com", port)


@pytest.mark.parametrize("text, port", [("https://[::1]:8443", 8443), ("https://[::1]", 443), ("http://[2001:db8::5]:81", 81)])
def test_origin_parse_ipv6(text, port):
    origin = core.Origin.parse(text, allow_private=True)
    assert origin.port == port and origin.host.startswith("[")


@pytest.mark.parametrize("text", ["https://[::1]x", "https://[::1]:", "https://[::1]:8x", "https://[::1", "https://a:b"])
def test_origin_parse_refusals(text):
    with pytest.raises(core.GuardError) as caught:
        core.Origin.parse(text)
    assert caught.value.reason == "origin_invalid"


def _policy(*origins):
    policy = core.Policy()
    for text, private in origins:
        policy.add_origin(core.Origin.parse(text, allow_private=private))
    return policy


def test_ipv6_literal_urls():
    policy = _policy(("http://[::1]:8931", True))
    origin, host, port, target = core.vet_url(policy, "http://[::1]:8931/x?y=1")
    assert (host, port, target) == ("[::1]", 8931, "/x?y=1")
    with pytest.raises(core.GuardError) as caught:
        core.vet_url(policy, "http://[::1]x/")
    assert caught.value.reason == "url_invalid"


def test_default_http_port_and_a_single_letter_subdomain():
    policy = _policy(("http://api.example.org", False), ("https://*.acme.com", False))
    assert core.vet_url(policy, "http://api.example.org/x")[2] == 80
    assert core.vet_url(policy, "https://a.acme.com/")[1] == "a.acme.com"


@pytest.mark.parametrize("url, reason", [
    ("https://api.acme.com:65535/", "origin_not_allowed"), ("https://api.acme.com:65536/", "url_invalid"),
    ("https://api.acme.com:0/", "url_invalid"), ("https://api.acme.com:/", "url_invalid"),
    ("localhost", "url_invalid"), ("https://api.acme.com/\x7f", "control_character"),
    ("https://api.acme.com/\x9f", "control_character"),
])
def test_url_boundaries(url, reason):
    with pytest.raises(core.GuardError) as caught:
        core.vet_url(_policy(("https://api.acme.com", False)), url)
    assert caught.value.reason == reason


def test_printable_edges_are_allowed_and_non_ascii_must_be_encoded():
    policy = _policy(("https://api.acme.com", False))
    assert core.vet_url(policy, "https://api.acme.com/a!b~c")[3] == "/a!b~c"
    assert core.vet_url(policy, "https://api.acme.com/caf%C3%A9")[3] == "/caf%C3%A9"
    with pytest.raises(core.GuardError) as caught:
        core.vet_url(policy, "https://api.acme.com/café")  # http.client can't send it: refused up front
    assert caught.value.reason == "url_invalid"


def test_an_unclosed_ipv6_origin_is_refused_not_a_crash():
    with pytest.raises(core.GuardError) as caught:
        core.Origin("https", "[::1")
    assert caught.value.reason == "origin_invalid"


def test_host_length():
    host = "a" * 63 + "." + "b" * 63 + "." + "c" * 63 + "." + "d" * 57 + ".com"   # 253 characters: allowed
    assert len(host) == 253
    assert core._ascii_host(host) == host
    with pytest.raises(core.GuardError):
        core._ascii_host(host.replace("d" * 57, "d" * 58))                       # 254


def test_empty_dns_answer_is_retryable():
    origin = core.Origin.parse("https://api.acme.com")
    with pytest.raises(core.GuardError) as caught:
        core.resolve_vetted(origin, "api.acme.com", 443, lambda h, p: [])
    assert caught.value.reason == "unreachable" and caught.value.retryable is True


# -------------------------------------------------------------------------- http requests --

@pytest.fixture
def server():
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        log = []

        def log_message(self, *a):
            pass

        def _any(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            type(self).log.append((self.command, self.path, body))
            path = self.path.split("?")[0]
            if path.startswith("/r"):
                status = int(path[2:5])
                self.send_response(status)
                self.send_header("Location", "/done")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _any

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    httpd.log = Handler.log
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def _upstream(server, **kw):
    return core.Upstream(core.Policy(), "t", f"http://127.0.0.1:{server.server_port}", allow_private=True,
                         allow_http=True, **kw)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_every_redirect_status_is_refused_unless_asked(server, status):
    with pytest.raises(core.GuardError) as caught:
        _upstream(server).get(f"/r{status}")
    assert caught.value.reason == "redirect_refused"
    assert _upstream(server, redirects=1).get(f"/r{status}").status == 200


@pytest.mark.parametrize("status, method", [(301, "GET"), (302, "GET"), (303, "GET"), (307, "POST"), (308, "POST")])
def test_the_method_a_redirect_keeps(server, status, method):
    _upstream(server, redirects=1).post(f"/r{status}", json={"a": 1})
    assert server.log[-1][0] == method
    assert (server.log[-1][2] == b'{"a":1}') == (method == "POST")


def test_head_stays_head_after_a_303(server):
    _upstream(server, redirects=1).head("/r303")
    assert server.log[-1][0] == "HEAD"


def test_list_params_repeat_the_key(server):
    _upstream(server).get("/x", params={"state": ["a", "b"]})
    assert server.log[-1][1] == "/x?state=a&state=b"


def test_a_body_of_exactly_the_cap_is_sent(server):
    _upstream(server, max_request_bytes=10).post("/x", data=b"0123456789")
    assert server.log[-1][2] == b"0123456789"
