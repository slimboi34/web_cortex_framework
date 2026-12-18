"""The guard's file roots on a real file system: links, races, special files, caps, writes.

Every case named in the vectors' "path_runtime" section has a test here. POSIX-only cases skip
on Windows, where Root is documented as best effort.
"""
from __future__ import annotations

import os
import socket
import stat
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
                # path_refused: the open saw ELOOP and the name flipped back before the stat (as Jongo's copy).
                assert exc.reason in ("symlink", "not_found", "special_file", "path_refused"), exc.reason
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
    """vector "hard_link": a file with more than one link is refused (one may be outside the root:
    review round 1, FINDINGS-guard 6), for reads, appends and truncating opens alike, unless the
    root opts in with hardlinks=True. A refused "w" open doesn't empty the outside file."""
    root, outside = tree
    try:
        os.link(outside / "secret.txt", root / "hard.txt")
    except OSError:
        pytest.skip("hard links unsupported here")
    data = core.Root("data", root, write=True)
    assert refused(data.read_text, "hard.txt").reason == "hardlink"
    assert refused(data.open, "hard.txt", "a").reason == "hardlink"
    assert refused(data.open, "hard.txt", "w").reason == "hardlink"
    assert refused(data.resolve, "hard.txt").reason == "hardlink"
    assert (outside / "secret.txt").read_text() == "top secret outside the root"
    assert core.Root("data", root, hardlinks=True).read_text("hard.txt") == "top secret outside the root"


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
    with pytest.raises(sqlite3.DatabaseError):
        connection.execute("INSERT INTO t VALUES (2)")
    connection.close()
    assert refused(core.sqlite_readonly, core.Root("data", root), "../x.db").reason == "path_refused"


# -- review round 1 (FINDINGS-guard 6, wc-exec 6) ------------------------------------------------

@pytest.mark.skipif(os.name != "posix", reason="the root is held open on POSIX")
def test_root_replaced_by_a_link(tree, tmp_path):
    """vector "root_replaced": the root directory replaced by a link elsewhere after declaration;
    reads still go to the directory opened then, and resolve() (a path) is refused."""
    root, outside = tree
    data = core.Root("data", root)
    (outside / "notes.txt").write_text("ESCAPED", encoding="utf-8")
    root.rename(tmp_path / "moved")
    root.symlink_to(outside)
    assert data.read_text("notes.txt") == "inside"
    assert refused(data.resolve, "notes.txt").reason == "symlink"


def test_write_keeps_mode(tree):
    """vector "write_keeps_mode": an overwrite keeps a 0600 file 0600 (it was 0644 after)."""
    root, _ = tree
    secret = root / "key.txt"
    secret.write_text("old", encoding="utf-8")
    os.chmod(secret, 0o600)
    core.Root("data", root, write=True).write_text("key.txt", "new")
    assert secret.read_text(encoding="utf-8") == "new"
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(secret).st_mode) == 0o600


def test_open_write_capped(tree):
    """vector "open_write_capped": a stream from open("wb"/"ab"/"w") stops at max_bytes."""
    root, _ = tree
    data = core.Root("data", root, write=True, max_bytes=100)
    with pytest.raises(core.GuardError) as caught:
        with data.open("out.bin", "wb") as stream:
            stream.write(b"x" * 100)
            stream.write(b"y")
    assert caught.value.reason == "too_large"
    assert (root / "out.bin").stat().st_size <= 100
    (root / "log.txt").write_text("a" * 90, encoding="utf-8")
    with pytest.raises(core.GuardError):
        with data.open("log.txt", "a") as stream:
            stream.write("b" * 20)
    with pytest.raises(core.GuardError):
        with data.open("text.txt", "w") as stream:
            stream.write("z" * 200)


def test_open_read_grows(tree):
    """vector "open_read_grows": a file small at the open, grown past max_bytes before the read."""
    root, _ = tree
    (root / "grow.bin").write_bytes(b"x" * 10)
    data = core.Root("data", root, max_bytes=100)
    stream = data.open("grow.bin", "rb")
    (root / "grow.bin").write_bytes(b"x" * 1000)
    with pytest.raises(core.GuardError) as caught:
        stream.read()
    stream.close()
    assert caught.value.reason == "too_large"


@pytest.mark.skipif(os.name != "posix", reason="POSIX links")
def test_sqlite_readonly_checks_the_file_it_opened(tree, monkeypatch):
    """The database is checked after connecting: a link swapped in between the root's walk and
    sqlite's open is refused (sqlite resolves links, so its file would be outside)."""
    import sqlite3

    root, outside = tree
    for where in (root / "app.db", outside / "other.db"):
        db = sqlite3.connect(where)
        db.execute("CREATE TABLE t (x)")
        db.commit()
        db.close()
    data = core.Root("data", root)
    real_check = data._check_path

    def swap():
        (root / "app.db").unlink()
        (root / "app.db").symlink_to(outside / "other.db")
        return real_check()

    monkeypatch.setattr(data, "_check_path", swap)
    assert refused(core.sqlite_readonly, data, "app.db").reason == "symlink"


def test_open_seek_write_capped(tree):
    """vector "open_seek_write_capped" (round 2, G5): seek(10 GB) + write(1 byte) made a 10 GB sparse file."""
    root, _ = tree
    data = core.Root("data", root, write=True, max_bytes=1024)
    with pytest.raises(core.GuardError) as caught:
        with data.open("sparse.bin", "wb") as stream:
            stream.seek(10 * 1024 ** 3)
            stream.write(b"x")
    assert caught.value.reason == "too_large"
    assert (root / "sparse.bin").stat().st_size <= 1024
    (root / "log.bin").write_bytes(b"a" * 1000)
    with pytest.raises(core.GuardError):
        with data.open("log.bin", "ab") as stream:
            stream.seek(0)
            stream.write(b"b" * 100)   # append mode writes at the end, wherever the position is


def test_open_truncate_capped(tree):
    """vector "open_truncate_capped" (round 2, G5): truncate(100 GB) on a write stream."""
    root, _ = tree
    data = core.Root("data", root, write=True, max_bytes=1024)
    with data.open("t.bin", "wb") as stream:
        with pytest.raises(core.GuardError) as caught:
            stream.truncate(100 * 1024 ** 3)
        stream.truncate(10)
    assert caught.value.reason == "too_large"
    assert (root / "t.bin").stat().st_size == 10


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs")
def test_exists_fifo(tree):
    """vector "exists_fifo" (round 2, G5): exists() said True for a FIFO that every read refuses."""
    root, _ = tree
    os.mkfifo(root / "pipe")
    data = core.Root("data", root)
    assert data.exists("pipe") is False
    assert data.exists("notes.txt") is True and data.exists("sub") is True
