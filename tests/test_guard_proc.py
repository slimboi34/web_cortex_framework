"""The guard's program runner: declared programs only, no shell, a rebuilt environment, a timeout
that kills the whole process group, capped output, stdin closed unless given."""
from __future__ import annotations

import os
import sys
import time

import pytest

from webcortex.guard import _core as core


@pytest.fixture
def py():
    policy = core.Policy()
    return core.Program(policy, "python", path=sys.executable)


def refused(callable_, *args, **kwargs) -> core.GuardError:
    with pytest.raises(core.GuardError) as caught:
        callable_(*args, **kwargs)
    return caught.value


def test_runs_a_declared_program(py):
    done = py.run("-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)")
    assert (done.returncode, done.stdout.strip(), done.stderr.strip()) == (3, "out", "err")
    assert not done.ok and done.argv[0] == "python"


def test_a_shell_string_is_refused(py):
    assert refused(core.run_program, py.policy, "python -c 'print(1)'").reason == "shell_string"
    assert refused(core.run_program, py.policy, b"python").reason == "shell_string"


def test_undeclared_and_lookalike_programs_are_refused(py):
    for argv in (["sh", "-c", "echo hi"], [sys.executable, "-c", "print(1)"], ["./python"], ["python3"]):
        assert refused(core.run_program, py.policy, argv).reason == "not_declared", argv


def test_a_program_that_is_missing(tmp_path):
    policy = core.Policy()
    program = core.Program(policy, "no-such-program-xyz")
    assert program.problem() == "not_found"
    assert refused(program.run, "x").reason == "not_found"
    with pytest.raises(core.GuardError):
        core.Program(policy, "rel", path="bin/rel")
    with pytest.raises(core.GuardError):
        core.Program(policy, "bad name")


def test_arguments_with_nul_or_not_text_are_refused(py):
    assert refused(py.run, "a\x00b").reason == "argument_invalid"
    assert refused(core.run_program, py.policy, ["python", 3]).reason == "argument_invalid"
    assert refused(py.run, "-c", "1", env={"A": "x\x00"}).reason == "argument_invalid"


def test_the_environment_is_rebuilt(py, monkeypatch):
    monkeypatch.setenv("GUARD_SECRET_TOKEN", "sk-should-not-pass-0123")
    code = "import os, json; print(json.dumps(sorted(os.environ)))"
    names = py.run("-c", code).stdout
    assert "GUARD_SECRET_TOKEN" not in names
    assert "EXTRA" in py.run("-c", code, env={"EXTRA": "1"}).stdout


def test_stdin_is_closed_unless_given(py):
    assert py.run("-c", "import sys; print(len(sys.stdin.read()))").stdout.strip() == "0"
    assert py.run("-c", "import sys; print(sys.stdin.read().upper())", input="hi").stdout.strip() == "HI"


@pytest.mark.skipif(os.name == "nt", reason="process groups and kill(0) are POSIX here; CI covers Windows")
def test_timeout_kills_the_whole_group(py, tmp_path):
    marker = tmp_path / "child.pid"
    code = ("import subprocess, sys, time; "
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({str(marker)!r}, 'w').write(str(p.pid)); time.sleep(30)")
    started = time.perf_counter()
    error = refused(py.run, "-c", code, timeout=1.0)
    assert error.reason == "timeout" and time.perf_counter() - started < 5
    deadline = time.time() + 5
    child = int(marker.read_text())
    while time.time() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        except PermissionError:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the grandchild outlived the timeout")


def test_output_is_capped(py):
    started = time.perf_counter()
    error = refused(py.run, "-c", "import sys\nwhile True: sys.stdout.write('x' * 65536)", max_output=200_000)
    assert error.reason == "output_too_large" and time.perf_counter() - started < 10


def test_cwd_is_a_root(py, tmp_path):
    root = core.Root("work", tmp_path)
    assert py.run("-c", "import os; print(os.getcwd())", cwd=root).stdout.strip() == os.path.realpath(tmp_path)


def test_the_call_deadline_cuts_the_program_timeout(py):
    started = time.perf_counter()
    with core.deadline_scope(time.monotonic() + 0.5):
        error = refused(py.run, "-c", "import time; time.sleep(20)", timeout=30)
    assert error.reason == "timeout" and time.perf_counter() - started < 5


def test_after_options_and_refuse_options(py):
    argv = core.after_options(["python", "-c", "import sys; print(sys.argv[1:])"], ["--version", "-x"])
    assert argv[3] == "--"
    with pytest.raises(core.GuardError):
        core.refuse_options(["--upload-pack=evil"])


# -- review round 1 (FINDINGS-guard 2 and 7) ---------------------------------------------------

@pytest.mark.skipif(os.name != "posix", reason="a symlink to the interpreter")
@pytest.mark.skipif(bool(__import__("sysconfig").get_config_var("PYTHONFRAMEWORK")),
                    reason="a macOS framework Python re-executes itself through Python.app, so the child's "
                           "sys.orig_argv[0] is not the argv[0] it was started with")
def test_argv0_is_the_found_path(tmp_path):
    """vector "argv0_is_the_found_path": the pinned real path runs with argv[0] = the path it was
    found at (round 2, G6: not the bare name, which made an interpreter look itself up on PATH),
    so a multi-call binary (xzcat -> xz, rvim -> vim) still sees its declared basename."""
    (tmp_path / "toolcat").symlink_to(sys.executable)
    policy = core.Policy()
    program = core.Program(policy, "toolcat", path=str(tmp_path / "toolcat"))
    assert program.path == os.path.realpath(sys.executable)
    shown = program.run("-c", "import sys; print(sys.orig_argv[0])").stdout.strip()
    assert shown == str(tmp_path / "toolcat")


def test_cwd_string_refused(py, tmp_path):
    """vector "cwd_string_refused": a str cwd was silently ignored (the program ran in the
    server's directory); now it is refused."""
    error = refused(py.run, "-c", "print(1)", cwd=str(tmp_path))
    assert error.reason == "argument_invalid" and "Root" in error.message


def test_windows_batch_files_are_refused(tmp_path, monkeypatch):
    """A .bat/.cmd runs through cmd.exe on Windows (a shell): refused there."""
    batch = tmp_path / "tool.cmd"
    batch.write_text("@echo hi", encoding="utf-8")
    batch.chmod(0o755)
    policy = core.Policy()
    program = core.Program(policy, "tool", path=str(batch))
    monkeypatch.setattr(core.os, "name", "nt")
    assert program.problem() == "batch_file"


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_group_killed_after_exit(tmp_path):
    """vector "group_killed_after_exit" (round 2, G6): a background child left in the group outlived
    a normal exit."""
    policy = core.Policy()
    sh = core.Program(policy, "sh", path="/bin/sh")
    marker = tmp_path / "child.pid"
    done = sh.run("-c", f"sleep 30 & echo $! > {marker}; exit 0")
    assert done.returncode == 0
    pid = int(marker.read_text().strip())
    deadline = time.monotonic() + 5
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive
