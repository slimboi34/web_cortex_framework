"""The strict-mode tripwire at the core level: one test per audit event it handles.

The tripwire is a PEP 578 audit hook. Inside :func:`core.scope` with a strict policy it refuses
connections, lookups, programs and file writes the policy doesn't declare; outside a scope (or
inside a guard helper, :func:`core.trusted`) it does nothing. It is a tripwire, not a sandbox:
ctypes, a C extension or a child process can step around it, and a thread started inside a
tool call isn't watched unless it is started with the call's context.

Installing it is permanent for the process, so these tests install it once; every other test
in the suite then runs with it installed (and must be unaffected: it only acts inside a scope).
"""
from __future__ import annotations

import contextvars
import http.server
import os
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request

import pytest

from webcortex.guard import _core as core


@pytest.fixture(scope="module", autouse=True)
def tripwire():
    assert core.install_tripwire() is True
    assert core.install_tripwire() is True  # idempotent
    yield


@pytest.fixture(autouse=True)
def own_temp_dir(tmp_path, monkeypatch):
    """Writes under the process temp dir are allowed, and pytest's tmp_path is inside it: give the
    process another temp dir, so tmp_path counts as "outside every root"."""
    temp = tmp_path / "process-temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))


@pytest.fixture
def listener():
    class Quiet(http.server.BaseHTTPRequestHandler):
        hits = []

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            type(self).hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    server.hits = Quiet.hits
    yield server
    server.shutdown()
    server.server_close()


def strict(tmp_path=None, origins=(), write_root=None, programs=()):
    policy = core.Policy(enforce="strict")
    for text, private in origins:
        policy.add_origin(core.Origin.parse(text, allow_private=private))
    if write_root is not None:
        policy.roots["out"] = core.Root("out", write_root, write=True)
    for name, path in programs:
        core.Program(policy, name, path=path)
    return policy


def tripped(fn, *args, **kwargs) -> core.GuardError:
    with pytest.raises(core.GuardError) as caught:
        fn(*args, **kwargs)
    assert (caught.value.kind, caught.value.reason) == ("policy", "tripwire")
    return caught.value


def test_urllib_to_an_undeclared_host_is_refused():
    with core.scope(strict(origins=[("https://api.acme.com", False)])) as state:
        error = tripped(urllib.request.urlopen, "http://undeclared.invalid/", timeout=2)
    assert error.detail["event"] == "socket.getaddrinfo"
    assert state.violation is error


def test_a_connect_to_an_undeclared_address_is_refused(listener):
    with core.scope(strict(origins=[("https://api.acme.com", False)])):
        tripped(socket.create_connection, ("127.0.0.1", listener.server_port), 2)
    assert listener.hits == []


def test_a_declared_name_resolving_to_loopback_needs_allow_private(listener):
    port = listener.server_port
    with core.scope(strict(origins=[(f"http://localhost:{port}", False)])):
        tripped(urllib.request.urlopen, f"http://localhost:{port}/x", timeout=2)
    with core.scope(strict(origins=[(f"http://localhost:{port}", True)])):
        assert urllib.request.urlopen(f"http://localhost:{port}/y", timeout=5).read() == b"ok"
    assert listener.hits == ["/y"]


def test_a_declared_ip_literal_is_allowed(listener):
    port = listener.server_port
    with core.scope(strict(origins=[(f"http://127.0.0.1:{port}", True)])):
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/lit", timeout=5).read() == b"ok"


def test_a_connect_by_name_is_refused(listener):
    with core.scope(strict(origins=[(f"http://localhost:{listener.server_port}", True)])):
        sock = socket.socket()
        try:
            tripped(sock.connect, ("localhost", listener.server_port))
        finally:
            sock.close()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets")
def test_a_unix_socket_outside_every_root_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind("docker.sock")
    server.listen(1)
    server.settimeout(0.2)
    try:
        with core.scope(strict()):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                tripped(client.connect, "docker.sock")
            finally:
                client.close()
        with pytest.raises(socket.timeout):
            server.accept()  # nothing ever connected
    finally:
        server.close()


def test_programs(tmp_path):
    policy = strict(programs=[("python", sys.executable)])
    with core.scope(policy):
        tripped(subprocess.run, ["echo", "x"], capture_output=True)
        tripped(subprocess.run, "echo x", shell=True, capture_output=True)
        tripped(os.system, "echo x")
        error = tripped(subprocess.run, ["/bin/echo", "x"], capture_output=True)
        assert error.detail["event"] == "subprocess.Popen"
        # the declared program itself, by its absolute path, is allowed
        assert subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True).returncode == 0
        assert core.run_program(policy, ["python", "-c", "print(2)"]).stdout.strip() == "2"  # the helper


@pytest.mark.skipif(not hasattr(os, "posix_spawn"), reason="no posix_spawn")
def test_posix_spawn():
    with core.scope(strict()):
        tripped(os.posix_spawn, "/bin/echo", ["echo", "x"], dict(os.environ))


def test_file_writes(tmp_path):
    outside = tmp_path / "outside"
    inside = tmp_path / "inside"
    outside.mkdir()
    inside.mkdir()
    (outside / "existing.txt").write_text("keep", encoding="utf-8")
    policy = strict(write_root=inside)
    with core.scope(policy):
        tripped(open, outside / "new.txt", "w")
        tripped(open, outside / "existing.txt", "a")
        tripped(open, outside / "existing.txt", "r+")
        tripped(os.open, outside / "raw.txt", os.O_WRONLY | os.O_CREAT)
        tripped(os.remove, outside / "existing.txt")
        tripped(os.rename, outside / "existing.txt", outside / "moved.txt")
        tripped(os.mkdir, outside / "d")
        assert open(outside / "existing.txt", encoding="utf-8").read() == "keep"  # reads are not refused
        with open(inside / "ok.txt", "w", encoding="utf-8") as fh:
            fh.write("fine")
        with tempfile.NamedTemporaryFile("w", delete=True) as fh:
            fh.write("temp is fine")
        policy.roots["out"].write_text("helper.txt", "via the helper")
    assert (outside / "existing.txt").read_text(encoding="utf-8") == "keep"
    assert not (outside / "new.txt").exists() and not (outside / "raw.txt").exists()


def test_shutil_events(tmp_path):
    import shutil

    (tmp_path / "a").mkdir()
    (tmp_path / "f.txt").write_text("x", encoding="utf-8")
    with core.scope(strict()):
        tripped(shutil.rmtree, tmp_path / "a")
        tripped(shutil.copyfile, tmp_path / "f.txt", tmp_path / "g.txt")
    assert (tmp_path / "a").exists() and not (tmp_path / "g.txt").exists()


def test_ctypes_dlopen():
    ctypes = pytest.importorskip("ctypes")
    with core.scope(strict()):
        tripped(ctypes.CDLL, "libc-guard-test-nonexistent.so")


def test_bytecode_cache_writes_are_allowed(tmp_path, monkeypatch):
    module_dir = tmp_path / "mods"
    module_dir.mkdir()
    (module_dir / "guard_lazy_mod.py").write_text("VALUE = 7\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(module_dir))
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    with core.scope(strict()):
        import guard_lazy_mod  # noqa: F401 - the import writes __pycache__/*.pyc

    assert guard_lazy_mod.VALUE == 7
    sys.modules.pop("guard_lazy_mod", None)


def test_nothing_is_refused_outside_a_scope_or_in_helpers_mode(tmp_path, listener):
    with open(tmp_path / "w.txt", "w", encoding="utf-8") as fh:
        fh.write("x")
    socket.create_connection(("127.0.0.1", listener.server_port), 2).close()
    subprocess.run([sys.executable, "-c", "pass"], check=True)
    with core.scope(core.Policy(enforce="helpers")):
        with open(tmp_path / "w2.txt", "w", encoding="utf-8") as fh:
            fh.write("x")
        subprocess.run([sys.executable, "-c", "pass"], check=True)
    with core.scope(None):
        subprocess.run([sys.executable, "-c", "pass"], check=True)


def test_threads_inherit_the_scope_only_through_the_context(tmp_path):
    results = {}

    def write(key):
        try:
            with open(tmp_path / f"{key}.txt", "w", encoding="utf-8") as fh:
                fh.write("x")
            results[key] = "written"
        except core.GuardError:
            results[key] = "refused"

    with core.scope(strict()):
        plain = threading.Thread(target=write, args=("plain",))
        plain.start()
        plain.join()
        context = contextvars.copy_context()
        carried = threading.Thread(target=context.run, args=(write, "carried"))
        carried.start()
        carried.join()
    assert results == {"plain": "written", "carried": "refused"}


def test_the_message_says_it_is_not_a_sandbox(tmp_path):
    with core.scope(strict()):
        error = tripped(open, tmp_path / "x.txt", "w")
    assert "not a sandbox" in str(error)


def test_the_first_temp_dir_lookup_inside_a_call_does_not_deadlock(tmp_path):
    """Found by the adversarial tests: in a fresh process, tempfile.gettempdir() creates a probe file
    under a lock that isn't reentrant; the hook asking for it while judging a write must not recurse."""
    import subprocess

    code = ("import tempfile; assert tempfile.tempdir is None\n"
            "from webcortex.guard import _core as core\n"
            "core.install_tripwire()\n"
            "with core.scope(core.Policy(enforce='strict')):\n"
            "    try:\n"
            f"        open({str(tmp_path / 'x.txt')!r}, 'w')\n"
            "    except core.GuardError as exc:\n"
            "        print(exc.reason)\n")
    env = {k: v for k, v in os.environ.items() if k not in ("TMPDIR", "TEMP", "TMP")}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, env=env)
    assert done.stdout.strip() == "tripwire", done.stderr
