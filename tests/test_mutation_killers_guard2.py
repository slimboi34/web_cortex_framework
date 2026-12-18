"""Killer tests, second half of the guard-core mutation pass: Root's walk and caps, the response reader,
programs, the tripwire's address checks and the invisible-character edges."""
from __future__ import annotations

import gzip
import os
import socket
import stat
import sys
import tempfile
import zlib

import pytest

from webcortex.guard import _core as core

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX file semantics")


def refused(fn, *args, **kwargs):
    with pytest.raises(core.GuardError) as caught:
        fn(*args, **kwargs)
    return caught.value


# ------------------------------------------------------------------------------------- Root --

def test_a_read_never_creates_a_directory(tmp_path):
    data = core.Root("data", tmp_path)
    assert refused(data.read_bytes, "nodir/x.txt").reason == "not_found"
    assert refused(data._walk, "nodir/x.txt", final="file").reason == "not_found"
    assert not (tmp_path / "nodir").exists()


def test_write_bytes_creates_no_parents_unless_asked(tmp_path):
    data = core.Root("data", tmp_path, write=True)
    assert refused(data.write_bytes, "a/b.bin", b"x").reason == "not_found"
    assert not (tmp_path / "a").exists()
    data.write_bytes("a/b.bin", b"x", parents=True)
    assert (tmp_path / "a" / "b.bin").read_bytes() == b"x"


@posix
def test_written_files_are_not_executable_or_world_writable(tmp_path):
    core.Root("data", tmp_path, write=True).write_bytes("f.bin", b"x")
    mode = stat.S_IMODE(os.stat(tmp_path / "f.bin").st_mode)
    assert mode & 0o111 == 0 and mode & 0o002 == 0


def test_exact_caps(tmp_path):
    (tmp_path / "ten.bin").write_bytes(b"0123456789")
    data = core.Root("data", tmp_path, write=True, max_bytes=10)
    assert data.read_bytes("ten.bin") == b"0123456789"
    data.write_bytes("w.bin", b"x" * 10)
    assert refused(data.write_bytes, "w2.bin", b"x" * 11).reason == "too_large"
    (tmp_path / "eleven.bin").write_bytes(b"x" * 11)
    assert refused(data.read_bytes, "eleven.bin").reason == "too_large"


@posix
def test_a_file_used_as_a_directory(tmp_path):
    (tmp_path / "f.txt").write_text("x", encoding="utf-8")
    assert refused(core.Root("data", tmp_path).read_bytes, "f.txt/inner").reason == "special_file"


@posix
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_a_directory_without_permission(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "x.txt").write_text("x", encoding="utf-8")
    locked.chmod(0)
    try:
        error = refused(core.Root("data", tmp_path).read_bytes, "locked/x.txt")
        assert (error.reason, error.detail.get("why")) == ("path_refused", "permission")
    finally:
        locked.chmod(0o700)


@posix
def test_a_link_to_the_root_itself(tmp_path):
    (tmp_path / "here").symlink_to(".")
    (tmp_path / "n.txt").write_text("n", encoding="utf-8")
    data = core.Root("data", tmp_path, symlinks=True)
    assert data.read_text("here/n.txt") == "n"
    assert refused(data.read_bytes, "here").reason == "special_file"


@pytest.mark.parametrize("name, ok", [("a b.txt", True), ("a\x1fb", False), ("a\x7fb", False), ("a\x9fb", False),
                                      ("a\xa0b", True)])
def test_name_control_boundaries(name, ok):
    if ok:
        assert core.check_name(name) == [name]
    else:
        assert refused(core.check_name, name).detail["why"] == "control"


def test_a_name_of_exactly_the_longest_path():
    name = "/".join(["d" * 240] * 17)                          # 17 x 240 + 16 slashes = 4,096 bytes
    assert len(name.encode()) == 4096
    assert len(core.check_name(name)) == 17
    assert refused(core.check_name, name + "y").detail["why"] == "too_long"


# --------------------------------------------------------------------------- path variables --

@pytest.mark.parametrize("value, ok", [("a b", True), ("a\x1fb", False), ("a\x7fb", False), ("", False), (7, True),
                                       (1.5, True), (True, False)])
def test_segment_boundaries(value, ok):
    if ok:
        assert core._segment("v", value)
    else:
        assert refused(core._segment, "v", value).reason == "path_invalid"


def test_options_helpers_refuse_values_that_are_not_text():
    for fn in (lambda v: core.after_options(["x"], v), core.refuse_options):
        assert refused(fn, [5]).reason == "argument_invalid"
        assert refused(fn, ["a\x00"]).reason == "argument_invalid"


# ------------------------------------------------------------------------- response reader --

class _Raw:
    def __init__(self, body: bytes, headers: dict):
        self._body, self._headers = body, {k.lower(): v for k, v in headers.items()}

    def getheader(self, name, default=None):
        return self._headers.get(name.lower(), default)

    def read1(self, n):
        chunk, self._body = self._body[:n], self._body[n:]
        return chunk


def _raw_deflate(data: bytes) -> bytes:
    compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
    return compressor.compress(data) + compressor.flush()


@pytest.mark.parametrize("body, headers, expected", [
    (b"x" * 10, {"Content-Length": "10"}, b"x" * 10),
    (b"x" * 10, {}, b"x" * 10),
    (gzip.compress(b"y" * 10), {"Content-Encoding": "gzip"}, b"y" * 10),
    (zlib.compress(b"hello zlib"), {"Content-Encoding": "deflate"}, b"hello zlib"),
    (_raw_deflate(b"raw deflate!"), {"Content-Encoding": "deflate"}, b"raw deflate!"),
    (b"", {"Content-Encoding": "deflate"}, b""),
    (b"", {"Content-Encoding": "gzip"}, b""),
])
def test_reader_exact_sizes_and_encodings(body, headers, expected):
    cap = 100 if headers.get("Content-Encoding") else 10   # exact caps for plain bodies; encodings decode right
    assert core._read_capped(_Raw(body, headers), cap, "GET") == expected


@pytest.mark.parametrize("body, headers, cap", [
    (b"x" * 11, {"Content-Length": "11"}, 10), (b"x" * 11, {}, 10),
    (gzip.compress(b"y" * 200), {"Content-Encoding": "gzip"}, 199),
])
def test_reader_one_byte_over(body, headers, cap):
    assert len(body) <= cap or not headers.get("Content-Encoding")
    assert refused(core._read_capped, _Raw(body, headers), cap, "GET").reason == "response_too_large"


def test_reader_inflated_exactly_at_the_cap():
    body = gzip.compress(b"y" * 200)
    assert core._read_capped(_Raw(body, {"Content-Encoding": "gzip"}), 200, "GET") == b"y" * 200


# --------------------------------------------------------------------------------- programs --

@pytest.fixture
def py():
    return core.Program(core.Policy(), "python", path=sys.executable)


def test_program_exact_output_cap_argv_and_timeout_retryable(py):
    done = py.run("-c", "import sys; sys.stdout.write('x' * 1000)", max_output=1000)
    assert len(done.stdout) == 1000 and done.argv == ["python", "-c", "import sys; sys.stdout.write('x' * 1000)"]
    assert refused(py.run, "-c", "import sys; sys.stdout.write('x' * 1001)", max_output=1000).reason == \
        "output_too_large"
    error = refused(py.run, "-c", "import time; time.sleep(10)", timeout=0.3)
    assert error.reason == "timeout" and error.retryable is True


# --------------------------------------------------------------------------------- tripwire --

@pytest.fixture(scope="module", autouse=True)
def _tripwire():
    core.install_tripwire()


@pytest.fixture
def listener():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(8)
    yield server
    server.close()


def strict(*origins, programs=()):
    policy = core.Policy(enforce="strict")
    for text, private in origins:
        policy.add_origin(core.Origin.parse(text, allow_private=private))
    for name, path in programs:
        core.Program(policy, name, path=path)
    return policy


def test_a_raw_connect_to_a_declared_literal_and_to_another_loopback(listener):
    port = listener.getsockname()[1]
    with core.scope(strict((f"http://127.0.0.1:{port}", True))):
        sock = socket.socket()
        sock.connect(("127.0.0.1", port))               # the declared literal, no lookup: allowed
        sock.close()
        other = socket.socket()
        try:
            assert refused(other.connect, ("127.0.0.2", port)).reason == "tripwire"
        finally:
            other.close()


def test_an_unresolved_public_address_is_refused():
    with core.scope(strict(("https://api.acme.com", False))):
        sock = socket.socket()
        sock.settimeout(0.5)
        try:
            assert refused(sock.connect, ("93.184.216.34", 443)).reason == "tripwire"  # refused before a packet
        finally:
            sock.close()


def test_a_declared_name_on_another_port(listener):
    port = listener.getsockname()[1]
    with core.scope(strict((f"http://localhost:{port}", True))):
        assert refused(socket.getaddrinfo, "localhost", port + 1).reason == "tripwire"
        socket.getaddrinfo("localhost", port)


def test_os_system_is_refused_even_for_a_declared_program():
    with core.scope(strict(programs=[("python", sys.executable)])):
        assert refused(os.system, sys.executable).reason == "tripwire"


def test_an_undecodable_path_is_not_under_a_write_root(tmp_path, monkeypatch):
    monkeypatch.setitem(core._INSTALLED, "tempdir", os.path.realpath(tempfile.gettempdir()))
    policy = strict()
    policy.roots["w"] = core.Root("w", tmp_path, write=True)
    assert core._under_write_root(policy, object()) is False
    assert core._under_write_root(policy, str(tmp_path / "x")) is True
    assert core._under_write_root(policy, os.path.join(tempfile.gettempdir(), "t")) is True


# ------------------------------------------------------------------------- invisible edges --

@pytest.mark.parametrize("text, expected", [
    ("a‍\U0001F600", "a\U0001F600"), ("\U0001F600‍a", "\U0001F600a"),
    ("‍\U0001F600", "\U0001F600"), ("\U0001F600‍", "\U0001F600"),
    ("a\x00b", "ab"), ("ab", "ab"), ("é\x07", "é"),
])
def test_zwj_and_fast_path_edges(text, expected):
    assert core.strip_invisible(text) == expected


@pytest.mark.parametrize("cp, emoji", [
    (0x1F000, True), (0x1FAFF, True), (0x1EFFF, False), (0x1FB00, False), (0x2600, True), (0x27BF, True),
    (0x25FF, False), (0x27C0, False), (0x2300, True), (0x23FF, True), (0x22FF, False), (0x2400, False),
    (0x2B00, True), (0x2BFF, True), (0x2AFF, False), (0x2C00, False), (0xFE0F, False), (0x1F3FB, True),
    (0x200D, False),
])
def test_emoji_range_boundaries(cp, emoji):
    assert core._emoji(chr(cp)) is emoji


# ------------------------------------------------------------------ the last killable mutants --

def test_a_declared_literal_without_allow_private_is_refused_on_a_raw_connect(listener):
    port = listener.getsockname()[1]
    with core.scope(strict((f"http://127.0.0.1:{port}", False))):
        sock = socket.socket()
        try:
            assert refused(sock.connect, ("127.0.0.1", port)).reason == "tripwire"
        finally:
            sock.close()


def test_a_lookup_of_a_declared_ipv6_literal_and_a_service_name():
    with core.scope(strict(("http://[::1]:8931", True), ("http://localhost", True))):
        socket.getaddrinfo("::1", 8931)                  # matched through the literal, not the host name
        socket.getaddrinfo("localhost", "http")          # "http" is port 80
        assert refused(socket.getaddrinfo, "::1", 8932).reason == "tripwire"


def test_origin_port_text_must_be_all_digits():
    assert refused(core.Origin.parse, "https://[::1]:x8").reason == "origin_invalid"


def test_more_url_boundaries():
    policy = core.Policy()
    policy.add_origin(core.Origin.parse("https://api.acme.com"))
    assert refused(core.vet_url, policy, "https://api.acme.com/\xa0").reason == "url_invalid"
    assert refused(core.vet_url, policy, "https://api.acme.com:1/").reason == "origin_not_allowed"


@pytest.fixture
def echo_server():
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        seen: list = []

        def log_message(self, *a):
            pass

        def _any(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            type(self).seen.append((self.command, dict(self.headers.items()), body))
            if self.path == "/see-other":
                self.send_response(303)
                self.send_header("Location", "/after")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST = _any

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    httpd.seen = Handler.seen
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def test_json_bodies_are_utf8_and_a_303_drops_the_body_headers(echo_server):
    api = core.Upstream(core.Policy(), "t", f"http://127.0.0.1:{echo_server.server_port}", allow_private=True,
                        allow_http=True, redirects=1)
    api.post("/x", json={"name": "café"})
    assert echo_server.seen[-1][2] == '{"name":"café"}'.encode("utf-8")
    api.post("/see-other", json={"a": 1})
    method, headers, body = echo_server.seen[-1]
    assert method == "GET" and body == b""
    assert "Content-Type" not in headers and "Content-Length" not in headers
