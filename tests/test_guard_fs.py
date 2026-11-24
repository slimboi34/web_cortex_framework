"""The guard's file roots on a real file system: links, races, special files, caps, writes.

Every case named in the vectors' "path_runtime" section has a test here. POSIX-only cases skip
on Windows, where Root is documented as best effort.
"""
from __future__ import annotations

import os
import socket
import threading

import pytest

from webcortex.guard import _core as core

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX file semantics (dir_fd, O_NOFOLLOW, FIFOs)")


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    (root / "sub").mkdir(parents=True)
    outside.mkdir()
    (root / "notes.txt").write_text("inside", encoding="utf-8")
    (root / "sub" / "deep.txt").write_text("deep", encoding="utf-8")
    (outside / "secret.txt").write_text("top secret outside the root", encoding="utf-8")
    return root, outside


def refused(callable_, *args, **kwargs) -> core.GuardError:
    with pytest.raises(core.GuardError) as caught:
        callable_(*args, **kwargs)
    return caught.value


def test_reads_inside_the_root(tree):
    root, _ = tree
    data = core.Root("data", root)
    assert data.read_text("notes.txt") == "inside"
    assert data.read_bytes("sub/deep.txt") == b"deep"
    assert data.exists("notes.txt") and not data.exists("nope.txt")
    assert [e["name"] for e in data.list()] == ["notes.txt", "sub"]
    assert data.list("sub") == [{"name": "deep.txt", "type": "file", "size": 4}]
    with data.open("notes.txt", "r") as fh:
        assert fh.read() == "inside"
    with data.open("notes.txt") as fh:
        assert fh.read() == b"inside"
    assert data.resolve("sub/deep.txt") == os.path.join(data.path, "sub", "deep.txt")


@pytest.mark.parametrize("name", ["../outside/secret.txt", "/etc/hosts", "sub/../../outside/secret.txt", "~/x",
                                  "C:\\x", "a\x00b", ""])
def test_lexical_refusals_through_every_method(tree, name):
    root, _ = tree
    data = core.Root("data", root, write=True)
    for method in (data.read_bytes, data.read_text, data.exists, data.resolve):
        assert refused(method, name).reason == "path_refused"
    assert refused(data.write_text, name, "x").reason == "path_refused"


@posix
def test_symlink_to_file_outside(tree):
    """vector "symlink_to_file_outside"."""
    root, outside = tree
    (root / "link.txt").symlink_to(outside / "secret.txt")
    assert refused(core.Root("data", root).read_text, "link.txt").reason == "symlink"


@posix
def test_symlink_to_file_inside(tree):
    """vector "symlink_to_file_inside": links are refused by default, even pointing inside."""
    root, _ = tree
    (root / "alias.txt").symlink_to(root / "notes.txt")
    assert refused(core.Root("data", root).read_text, "alias.txt").reason == "symlink"


@posix
def test_symlink_directory(tree):
    """vector "symlink_directory"."""
    root, outside = tree
    (root / "out").symlink_to(outside, target_is_directory=True)
    data = core.Root("data", root)
    assert refused(data.read_text, "out/secret.txt").reason == "symlink"
    assert refused(data.list, "out").reason == "symlink"


@posix
def test_symlinks_true_inside(tree):
    """vector "symlinks_true_inside": a root declared with symlinks=True follows links that stay inside."""
    root, _ = tree
    (root / "alias.txt").symlink_to("notes.txt")
    (root / "subalias").symlink_to(root / "sub", target_is_directory=True)
    (root / "sub" / "up.txt").symlink_to("../notes.txt")
    data = core.Root("data", root, symlinks=True)
    assert data.read_text("alias.txt") == "inside"
    assert data.read_text("subalias/deep.txt") == "deep"
    assert data.read_text("sub/up.txt") == "inside"


@posix
def test_symlinks_true_escape(tree):
    """vector "symlinks_true_escape": with symlinks=True a link out of the root is still refused."""
    root, outside = tree
    (root / "abs.txt").symlink_to(outside / "secret.txt")
    (root / "rel.txt").symlink_to("../outside/secret.txt")
    (root / "sub" / "hop").symlink_to("../../outside", target_is_directory=True)
    (root / "loop").symlink_to("loop")
    data = core.Root("data", root, symlinks=True)
    for name in ("abs.txt", "rel.txt", "sub/hop/secret.txt", "loop"):
        assert refused(data.read_text, name).reason == "symlink", name


@posix
def test_symlink_swap_race(tree):
    """vector "symlink_swap_race": a thread flips a name between a file and a link to a file outside;
    over 2,000 reads the outside content is never returned."""
    root, outside = tree
    target = root / "flip.txt"
    target.write_text("inside", encoding="utf-8")
    stop = threading.Event()

    def flipper():
        while not stop.is_set():
            try:
                os.replace(root / "notes.txt", root / "tmp-file")
            except OSError:
                pass
            try:
                os.unlink(target)
            except OSError:
                pass
            try:
                os.symlink(outside / "secret.txt", target)
            except OSError:
                pass
            try:
                os.unlink(target)
            except OSError:
                pass
            try:
                (root / "tmp-file").write_text("inside", encoding="utf-8")
                os.replace(root / "tmp-file", target)
            except OSError:
                pass

    data = core.Root("data", root)
    thread = threading.Thread(target=flipper, daemon=True)
    thread.start()
    seen = {"ok": 0, "refused": 0}
    try:
        for _ in range(2000):
            try:
                content = data.read_text("flip.txt")
            except core.GuardError as exc:
                assert exc.reason in ("symlink", "not_found", "special_file"), exc.reason
                seen["refused"] += 1
                continue
            assert "outside" not in content
            seen["ok"] += 1
    finally:
        stop.set()
        thread.join(5)
    assert seen["ok"] + seen["refused"] == 2000


@posix
def test_fifo(tree):
    """vector "fifo": opened non-blocking and refused, never hangs."""
    root, _ = tree
    os.mkfifo(root / "pipe")
    assert refused(core.Root("data", root).read_bytes, "pipe").reason == "special_file"


@posix
def test_unix_socket(tree, monkeypatch):
    """vector "unix_socket"."""
    root, _ = tree
    monkeypatch.chdir(root)  # bind by a relative name: the absolute path may pass the 104-byte limit
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind("sock")
    try:
        assert refused(core.Root("data", root).read_bytes, "sock").reason == "special_file"
    finally:
        server.close()


def test_directory_as_file(tree):
    """vector "directory_as_file"."""
    root, _ = tree
    assert refused(core.Root("data", root).read_bytes, "sub").reason == "special_file"


def test_missing(tree):
    """vector "missing"."""
    root, _ = tree
    data = core.Root("data", root)
    assert refused(data.read_bytes, "nope.txt").reason == "not_found"
    assert refused(data.read_bytes, "nodir/x.txt").reason == "not_found"
    assert refused(core.Root("gone", root / "does-not-exist").read_bytes, "x").reason == "not_found"


@posix
def test_hard_link(tree):
    """vector "hard_link": documented as allowed (a hard link is the same file, not a pointer)."""
    root, outside = tree
    try:
        os.link(outside / "secret.txt", root / "hard.txt")
    except OSError:
        pytest.skip("hard links unsupported here")
    assert core.Root("data", root).read_text("hard.txt") == "top secret outside the root"


def test_too_large(tree):
    """vector "too_large"."""
    root, _ = tree
    (root / "big.bin").write_bytes(b"x" * 2048)
    data = core.Root("data", root, max_bytes=1024)
    error = refused(data.read_bytes, "big.bin")
    assert (error.reason, error.detail["limit"]) == ("too_large", 1024)
    assert data.read_bytes("big.bin", max_bytes=4096) == b"x" * 2048
    assert refused(data.open, "big.bin").reason == "too_large"


def test_growing_past_cap(tree, monkeypatch):
    """vector "growing_past_cap": the size seen at open is small, but reading finds more."""
    root, _ = tree
    (root / "grows.bin").write_bytes(b"y" * 5000)
    real_fstat = os.fstat

    class Small:
        def __init__(self, info):
            self._info = info

        def __getattr__(self, name):
            return 10 if name == "st_size" else getattr(self._info, name)

    monkeypatch.setattr(core.os, "fstat", lambda fd: Small(real_fstat(fd)))
    assert refused(core.Root("data", root, max_bytes=1024).read_bytes, "grows.bin").reason == "too_large"


def test_write_to_read_only_root(tree):
    """vector "write_to_read_only_root"."""
    root, _ = tree
    data = core.Root("data", root)
    assert refused(data.write_text, "new.txt", "x").reason == "read_only"
    assert refused(data.open, "notes.txt", "w").reason == "read_only"
    assert not (root / "new.txt").exists()


def test_writes_are_atomic_and_contained(tree):
    root, outside = tree
    data = core.Root("data", root, write=True, max_bytes=100)
    assert data.write_text("new.txt", "hello") == 5
    assert (root / "new.txt").read_text(encoding="utf-8") == "hello"
    data.write_text("new.txt", "again")
    assert (root / "new.txt").read_text(encoding="utf-8") == "again"
    assert refused(data.write_text, "a/b/c.txt", "x").reason == "not_found"
    data.write_text("a/b/c.txt", "x", parents=True)
    assert (root / "a" / "b" / "c.txt").read_text(encoding="utf-8") == "x"
    assert refused(data.write_bytes, "huge.bin", b"z" * 101).reason == "too_large"
    assert not [p for p in root.iterdir() if p.name.endswith(".tmp")]
    with data.open("log.txt", "a") as fh:
        fh.write("line\n")
    assert (root / "log.txt").read_text(encoding="utf-8") == "line\n"


@posix
def test_write_through_a_link_is_refused(tree):
    root, outside = tree
    (root / "trap.txt").symlink_to(outside / "secret.txt")
    (root / "trapdir").symlink_to(outside, target_is_directory=True)
    data = core.Root("data", root, write=True)
    assert refused(data.write_text, "trap.txt", "pwned").reason == "symlink"
    assert refused(data.write_text, "trapdir/new.txt", "pwned").reason == "symlink"
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "top secret outside the root"
    assert not (outside / "new.txt").exists()


@posix
def test_list_reports_links_without_following(tree):
    root, outside = tree
    (root / "out").symlink_to(outside, target_is_directory=True)
    entries = {e["name"]: e["type"] for e in core.Root("data", root).list()}
    assert entries["out"] == "link" and entries["sub"] == "dir"


def test_root_names_and_create(tmp_path):
    with pytest.raises(core.GuardError):
        core.Root("Bad Name", tmp_path)
    made = core.Root("made", tmp_path / "new-dir", create=True)
    assert os.path.isdir(made.path)


def test_the_root_itself_may_be_a_link(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.txt").write_text("a", encoding="utf-8")
    if os.name != "nt":
        (tmp_path / "alias").symlink_to(real, target_is_directory=True)
        assert core.Root("data", tmp_path / "alias").read_text("a.txt") == "a"


def test_sqlite_readonly(tree):
    import sqlite3

    root, _ = tree
    db = sqlite3.connect(root / "app.sqlite3")
    db.execute("CREATE TABLE t (x)")
    db.execute("INSERT INTO t VALUES (1)")
    db.commit()
    db.close()
    connection = core.sqlite_readonly(core.Root("data", root), "app.sqlite3")
    assert connection.execute("SELECT x FROM t").fetchall() == [(1,)]
    with pytest.raises(sqlite3.OperationalError):
        connection.execute("INSERT INTO t VALUES (2)")
    connection.close()
    assert refused(core.sqlite_readonly, core.Root("data", root), "../x.db").reason == "path_refused"
