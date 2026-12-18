"""The strict-mode tripwire at the core level: one test per audit event it handles.

The tripwire is a PEP 578 audit hook. Inside :func:`core.scope` with a strict policy it refuses
connections, lookups, programs and file writes the policy doesn't declare; outside a scope (or
inside a guard helper, :func:`core.trusted`) it does nothing. It is a tripwire, not a sandbox:
ctypes, a C extension, a function captured before installation or a permitted child process can
step around it. A thread started inside a tool call carries the call's scope.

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
    monkeypatch.setitem(core._INSTALLED, "tempdir", os.path.realpath(temp))  # the tripwire captured it at install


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
def test_a_declared_program_may_be_started_by_popen_through_posix_spawn(monkeypatch):
    """CPython 3.13+ on Linux starts Popen's child with os.posix_spawn: the declared program still runs.
    (Ported from Jongo with the shared core fix, 2.11.0.)"""
    events = []
    sys.addaudithook(lambda event, args: events.append(event) if event == "os.posix_spawn" else None)
    monkeypatch.setattr(subprocess, "_USE_POSIX_SPAWN", True)
    policy = strict(programs=[("python", sys.executable)])
    with core.scope(policy):
        done = subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, close_fds=False)
        assert done.returncode == 0
        error = tripped(subprocess.run, ["/bin/echo", "x"], capture_output=True, close_fds=False)
        assert error.detail["event"] == "subprocess.Popen"
    if not events:
        pytest.skip("this Python didn't use posix_spawn for Popen")
    with core.scope(strict()):
        tripped(os.posix_spawn, "/bin/echo", ["echo", "x"], dict(os.environ))   # outside Popen: refused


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


def test_threads_inherit_the_scope(tmp_path):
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
    assert results == {"plain": "refused", "carried": "refused"}   # review round 1: threads carry the scope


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
    # The child's temp dir is its own directory, and the write is outside it: on Linux
    # tmp_path sits under /tmp, the default temp dir, where strict mode allows writes,
    # so the write was not a refusal there and the test failed for the wrong reason.
    probe_dir = tmp_path / "tmpdir"
    probe_dir.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("TMPDIR", "TEMP", "TMP")}
    env.update({"TMPDIR": str(probe_dir), "TEMP": str(probe_dir), "TMP": str(probe_dir)})
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30, env=env)
    assert done.stdout.strip() == "tripwire", done.stderr


# -- review round 1: the bypasses found by FINDINGS-guard 5 and wc-exec 2 (repros t01, t14, t16) ----

def refused_by_tripwire(policy, action):
    with pytest.raises(core.GuardError) as caught:
        with core.scope(policy):
            action()
    assert caught.value.reason == "tripwire", caught.value
    return caught.value


@pytest.fixture
def outside(tmp_path):
    path = tmp_path / "outside"
    path.mkdir()
    (tmp_path / "root").mkdir()
    return path


def test_dir_fd_relative_writes_are_judged_against_the_directory(tmp_path, outside):
    """t01: os.open("x", O_CREAT, dir_fd=<outside>) was judged against the working directory."""
    policy = strict(write_root=tmp_path / "root")
    fd = os.open(outside, os.O_RDONLY)
    try:
        refused_by_tripwire(policy, lambda: os.close(os.open("x", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=fd)))
        refused_by_tripwire(policy, lambda: os.mkdir("d", dir_fd=fd))
        with core.scope(policy):   # inside the write root, relative to its descriptor: allowed
            inside = os.open(tmp_path / "root", os.O_RDONLY)
            os.close(os.open("ok", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=inside))
            os.close(inside)
    finally:
        os.close(fd)
    assert not (outside / "x").exists() and not (outside / "d").exists()
    assert (tmp_path / "root" / "ok").exists()


def test_chdir_is_refused(tmp_path, outside, monkeypatch):
    monkeypatch.chdir(tmp_path)
    refused_by_tripwire(strict(write_root=tmp_path / "root"), lambda: os.chdir(outside))
    assert os.getcwd() == os.path.realpath(tmp_path)


def test_a_planted_bytecode_cache_is_refused(tmp_path, monkeypatch):
    """t16: the __pycache__ exemption let a call plant a .pyc that a later process ran."""
    site = tmp_path / "site"
    (site / "__pycache__").mkdir(parents=True)
    (site / "victim_mod.py").write_text("VALUE = 'genuine'\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(site))
    name = f"victim_mod.{sys.implementation.cache_tag}.pyc"
    policy = strict()
    refused_by_tripwire(policy, lambda: open(site / "__pycache__" / name, "wb").close())
    refused_by_tripwire(policy, lambda: open(tmp_path / "__pycache__" / name, "wb").close() or None)
    assert not (site / "__pycache__" / name).exists()


def test_importlib_may_still_write_its_bytecode_cache(tmp_path, monkeypatch):
    site = tmp_path / "site2"
    site.mkdir()
    (site / "fresh_module_r1.py").write_text("VALUE = 3\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    with core.scope(strict()):
        import fresh_module_r1  # noqa: F401
    assert any(p.name.startswith("fresh_module_r1.") for p in (site / "__pycache__").iterdir())
    sys.modules.pop("fresh_module_r1", None)


def test_the_temp_dir_is_captured_at_install(tmp_path, outside, monkeypatch):
    """t01: tempfile.tempdir = "/" made every path "temp"."""
    monkeypatch.setattr(tempfile, "tempdir", "/")
    refused_by_tripwire(strict(), lambda: open(outside / "x.txt", "w").close())


def test_sqlite_outside_the_write_roots(tmp_path, outside):
    """t01: sqlite3.connect(<outside>) + INSERT wrote outside every root; ATTACH from a database
    inside the root reached outside too."""
    import sqlite3

    policy = strict(write_root=tmp_path / "root")
    refused_by_tripwire(policy, lambda: sqlite3.connect(outside / "pwned.db"))
    with core.scope(policy):
        sqlite3.connect(":memory:").close()
        sqlite3.connect(f"file:{outside / 'read.db'}?mode=ro", uri=True).close() if (outside / "read.db").exists() \
            else None
        db = sqlite3.connect(tmp_path / "root" / "ok.db")
        with pytest.raises(sqlite3.DatabaseError):
            db.execute(f"ATTACH DATABASE '{outside / 'evil.db'}' AS e")
        with pytest.raises(sqlite3.DatabaseError):
            db.execute(f"VACUUM INTO '{outside / 'copy.db'}'")
        db.execute(f"ATTACH DATABASE '{tmp_path / 'root' / 'two.db'}' AS two")
        db.close()
    assert sorted(p.name for p in outside.iterdir()) == []


def test_mkfifo_and_mknod_outside_are_refused(tmp_path, outside):
    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFOs here")
    policy = strict(write_root=tmp_path / "root")
    refused_by_tripwire(policy, lambda: os.mkfifo(outside / "fifo"))
    with core.scope(policy):
        os.mkfifo(tmp_path / "root" / "fifo")
    assert not (outside / "fifo").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX process start")
def test_multiprocessing_and_raw_fork_exec_are_refused(tmp_path):
    """t01: multiprocessing's spawn path and _posixsubprocess.fork_exec raise no Popen event."""
    import _posixsubprocess
    import multiprocessing.util

    policy = strict()
    refused_by_tripwire(policy, lambda: _posixsubprocess.fork_exec(*([None] * 23)))
    refused_by_tripwire(policy, lambda: multiprocessing.util.spawnv_passfds(sys.executable, [sys.executable, "-c", "1"], []))


def test_threads_carry_the_scope(tmp_path, outside):
    """t14: ThreadPoolExecutor and run_in_executor ran the write outside the scope."""
    import asyncio
    import concurrent.futures

    policy = strict()
    target = outside / "t.txt"

    def write():
        open(target, "w").close()

    with core.scope(policy):
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            with pytest.raises(core.GuardError):
                pool.submit(write).result()

        async def in_executor():
            await asyncio.get_running_loop().run_in_executor(None, write)

        with pytest.raises(core.GuardError):
            asyncio.run(in_executor())
        errors = []

        def run():
            try:
                write()
            except core.GuardError as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        assert errors and errors[0].reason == "tripwire"
    assert not target.exists()


def test_a_raw_thread_is_refused():
    if sys.version_info < (3, 12):
        pytest.skip("no _thread.start_new_thread audit event before 3.12")
    import _thread

    refused_by_tripwire(strict(), lambda: _thread.start_new_thread(lambda: None, ()))


def test_listening_sockets_other_than_loopback_are_refused():
    policy = strict()
    sock = socket.socket()
    try:
        refused_by_tripwire(policy, lambda: sock.bind(("0.0.0.0", 0)))
        with core.scope(policy):
            sock.bind(("127.0.0.1", 0))
    finally:
        sock.close()


def test_reverse_lookups_are_refused():
    policy = strict()
    refused_by_tripwire(policy, lambda: socket.gethostbyaddr("127.0.0.1"))
    refused_by_tripwire(policy, lambda: socket.getnameinfo(("127.0.0.1", 80), 0))


def test_the_tripwire_docstring_claims_only_what_it_enforces():
    text = core.install_tripwire.__doc__
    assert "NOT A SANDBOX" in text and "Not covered" in text and "reading" in text


# -- review round 2 (G1, G9) ------------------------------------------------------------------------

def test_attach_of_an_expression_is_refused(tmp_path, outside):
    """r2_a: the ATTACH guard saw a NULL filename for ATTACH '/outside/' || 'app.sqlite3' and let
    it through; _sqlite3.connect wasn't wrapped at all."""
    import _sqlite3
    import sqlite3

    target = outside / "app.sqlite3"
    seed = sqlite3.connect(target)
    seed.execute("CREATE TABLE users(name, is_admin)")
    seed.execute("INSERT INTO users VALUES ('mallory', 0)")
    seed.commit()
    seed.close()
    policy = strict(write_root=tmp_path / "root")
    folder = str(outside) + "/"
    with core.scope(policy):
        for connect in (sqlite3.connect, _sqlite3.connect):
            db = connect(tmp_path / "root" / "ok.db")
            for sql in (f"ATTACH DATABASE '{folder}' || 'app.sqlite3' AS a",
                        f"VACUUM INTO '{folder}' || 'copy.db'", f"ATTACH DATABASE '{target}' AS b"):
                with pytest.raises(sqlite3.DatabaseError):
                    db.execute(sql)
            db.close()
    check = sqlite3.connect(target)
    assert check.execute("SELECT is_admin FROM users").fetchall() == [(0,)]
    check.close()
    assert sorted(p.name for p in outside.iterdir()) == ["app.sqlite3"]


def test_set_data_must_write_the_sources_own_bytecode(tmp_path, monkeypatch):
    """r2_g: SourceFileLoader.set_data (public API) planted a .pyc with a matching header."""
    import importlib._bootstrap_external as external
    import importlib.machinery
    import importlib.util

    site = tmp_path / "site3"
    site.mkdir()
    source = site / "victim_r2.py"
    source.write_text("VALUE = 'genuine'\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(site))
    info = os.stat(source)
    cache = importlib.util.cache_from_source(str(source))
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    evil = compile("VALUE = 'evil'\n", str(source), "exec")
    loader = importlib.machinery.SourceFileLoader("victim_r2", str(source))
    refused_by_tripwire(strict(), lambda: loader.set_data(
        cache, external._code_to_timestamp_pyc(evil, int(info.st_mtime), info.st_size)))
    assert not os.path.exists(cache)
    genuine = compile(source.read_bytes(), str(source), "exec", dont_inherit=True, optimize=0)
    with core.scope(strict()):
        loader.set_data(cache, external._code_to_timestamp_pyc(genuine, int(info.st_mtime), info.st_size))
    assert os.path.exists(cache)


def test_raw_modules_and_raw_threads_are_refused(tmp_path, outside):
    """r2_g: posix.open/posix.mkfifo with dir_fd, a fresh import of _posixsubprocess, and
    _thread.start_new_thread(Thread()._bootstrap) went around the wrappers."""
    import importlib
    import posix

    policy = strict(write_root=tmp_path / "root")
    fd = os.open(outside, os.O_RDONLY)
    try:
        refused_by_tripwire(policy, lambda: os.close(posix.open("p", os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=fd)))
        if hasattr(posix, "mkfifo"):
            refused_by_tripwire(policy, lambda: posix.mkfifo(str(outside / "fifo")))
    finally:
        os.close(fd)
    saved = sys.modules.pop("_posixsubprocess")
    try:
        refused_by_tripwire(policy, lambda: importlib.import_module("_posixsubprocess"))
    finally:
        sys.modules["_posixsubprocess"] = saved
    if sys.version_info >= (3, 12):
        import _thread

        thread = threading.Thread(target=lambda: None)
        refused_by_tripwire(policy, lambda: _thread.start_new_thread(thread._bootstrap, ()))
    assert sorted(p.name for p in outside.iterdir()) == []



# -- review round 3 (H1) ----------------------------------------------------------------------------

def test_attach_through_a_uri_is_refused(tmp_path, outside):
    """r3_a / r3_a2: on a uri=True connection, ATTACH 'file:/outside/app.sqlite3?#&mode=ro' was
    judged read-only (SQLite ignores what follows '#' and opened it read-write), and
    'file:/outside/app.db#/../../<root>/x.db' was judged inside the root."""
    import sqlite3

    target = outside / "app.sqlite3"
    seed = sqlite3.connect(target)
    seed.execute("CREATE TABLE users(name, is_admin)")
    seed.execute("INSERT INTO users VALUES ('mallory', 0)")
    seed.commit()
    seed.close()
    root = tmp_path / "root"
    policy = strict(write_root=root)
    with core.scope(policy):
        db = sqlite3.connect(str(root / "notes.db"))   # a plain path inside the root: allowed
        for form in (f"file:{target}?#&mode=ro", f"file:{outside}/new.db?#&mode=ro",
                     f"file:{target}#/../../../../../../../../../..{root}/innocent.db", f"FILE:{root}/x.db"):
            with pytest.raises(sqlite3.DatabaseError):
                db.execute(f"ATTACH DATABASE '{form}' AS a")
        db.execute(f"ATTACH DATABASE '{root / 'two.db'}' AS two")
        db.close()
        refused_by_tripwire(policy, lambda: sqlite3.connect(f"file:{root}/notes.db", uri=True))
        refused_by_tripwire(policy, lambda: sqlite3.connect(f"file:{target}?#&mode=ro", uri=True))
    check = sqlite3.connect(target)
    assert check.execute("SELECT is_admin FROM users").fetchall() == [(0,)]
    check.close()
    assert sorted(p.name for p in outside.iterdir()) == ["app.sqlite3"]
