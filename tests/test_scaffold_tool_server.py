"""`webcortex new NAME -t tool-server` (2.11, standalone W6): the starter is a package with its
own command; its tests pass against FakeUpstream, `webcortex check` is clean (lock and pin
included), doctor is healthy with the token set, it serves stdio through its entry point,
installs for Claude Code, and its lock verifies."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from webcortex import cli

TOKEN = "scaffold-token-0123456789"


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = tmp_path_factory.mktemp("scaffold")
    home = root / "home"
    (home / "demo-notes").mkdir(parents=True)
    (home / "demo-notes" / "hello.md").write_text("hi", encoding="utf-8")
    cwd = os.getcwd()
    os.chdir(root)
    try:
        assert cli.main(["new", "demo", "-t", "tool-server"]) == 0
    finally:
        os.chdir(cwd)
    return root / "demo", home


def run(project, *argv, extra_env=None, input=None):
    path, home = project
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "DEMO_API_TOKEN", "WEBCORTEX_API_KEY")}
    env.update({"HOME": str(home), "PYTHONPATH": str(path / "src"), "WEBCORTEX_LOG": "error", **(extra_env or {})})
    return subprocess.run([str(a) for a in argv], cwd=path, env=env, capture_output=True, text=True, timeout=180,
                          input=input)


def entry(*args):
    return [sys.executable, "-c", "import sys; from demo_tools.server import main; sys.argv[0] = 'demo'; main()",
            *args]


def test_the_starters_files(project):
    path, _ = project
    for f in ("pyproject.toml", "src/demo_tools/server.py", "tests/test_tools.py", "tools.lock", "README.md",
              "AGENTS.md", "CLAUDE.md", ".github/workflows/publish.yml", ".gitignore"):
        assert (path / f).exists(), f
    py = (path / "pyproject.toml").read_text(encoding="utf-8")
    assert 'demo = "demo_tools.server:main"' in py and "web-cortex-framework>=2.11,<2.12" in py
    assert not (path / ".mcp.json").exists(), "no entry with a relative command: `demo mcp install` writes one"
    workflow = (path / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    assert all(len(line.split("@")[1].split()[0]) == 40 for line in workflow.splitlines() if "uses:" in line)


def test_its_own_tests_pass(project):
    r = run(project, sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    assert r.returncode == 0, r.stdout + r.stderr


def test_check_is_clean_including_the_lock_and_the_pin(project):
    r = run(project, sys.executable, "-m", "webcortex.cli", "check", "src/demo_tools/server.py")
    doc = json.loads(r.stdout)
    assert r.returncode == 0, r.stderr
    assert doc["security_lints"]["problems"] == [] and doc["security_lints"]["warnings"] == []


def test_doctor_is_healthy_with_the_token(project):
    r = run(project, *entry("doctor"), extra_env={"DEMO_API_TOKEN": TOKEN})
    doc = json.loads(r.stdout)
    assert r.returncode == 0 and doc["result"]["ok"] is True, doc
    assert TOKEN not in r.stdout
    r = run(project, *entry("doctor"))
    assert r.returncode == 1 and json.loads(r.stdout)["result"]["ok"] is False


def test_it_serves_stdio_and_installs_for_claude_code(project):
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    r = run(project, *entry("mcp", "serve"), extra_env={"DEMO_API_TOKEN": TOKEN}, input=json.dumps(init) + "\n")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout.splitlines()[0])["result"]["serverInfo"]["name"] == "demo"
    r = run(project, *entry("mcp", "install", "--client", "claude-code", "--write"))
    assert r.returncode == 0, r.stdout + r.stderr
    path, _ = project
    written = json.loads((path / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["demo"]
    assert written["env"] == {"DEMO_API_TOKEN": "${DEMO_API_TOKEN}"} and TOKEN not in json.dumps(written)


def test_the_lock_verifies_and_a_changed_description_does_not(project):
    path, _ = project
    assert run(project, *entry("mcp", "verify")).returncode == 0
    server = path / "src" / "demo_tools" / "server.py"
    original = server.read_text(encoding="utf-8")
    server.write_text(original.replace('"""One issue by id."""', '"""One issue by its id."""'), encoding="utf-8")
    try:
        r = run(project, *entry("mcp", "verify"))
        doc = json.loads(r.stdout)
        assert r.returncode == 8 and doc["error"]["code"] == "WC732" and "get_issue" in doc["error"]["message"]
        r = run(project, *entry("mcp", "serve", "--expect-digest",
                                "sha256:" + json.loads((path / "tools.lock").read_text())["sha256"]),
                extra_env={"DEMO_API_TOKEN": TOKEN})
        assert r.returncode == 8 and "WC732" in r.stderr
    finally:
        server.write_text(original, encoding="utf-8")
