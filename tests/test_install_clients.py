"""`<prog> mcp config | install` (2.11, standalone W4/W14; contract 10.10) through the shared
install code (python/webcortex/guard/_install.py, byte-identical with Jongo's).

Every emitter has a golden file under tests/data/install/ (shared with Jongo). Then a package
"installed" in a throwaway venv runs its own console script with HOME in tmp_path: entries are
pinned (uvx/pipx with the package's version), name each secret but never hold a value, never
point into site-packages, and a second install changes nothing."""
from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from webcortex.guard import _install
from standalone_helpers import env, make_package

GOLDEN = Path(__file__).parent / "data" / "install"
PINNED = ["uvx", "--from", "acme-tools==1.2.0", "acme", "mcp", "serve"]
PLANTED = "sk-planted-SECRET-value-0123456789"
EXT = {"json": "json", "toml": "toml", "yaml": "yaml", "text": "txt"}
CASES = [("claude-code", "stdio"), ("claude-code", "http"), ("claude-desktop", "stdio"), ("cursor", "stdio"),
         ("cursor", "http"), ("codex", "stdio"), ("codex", "http"), ("vscode", "stdio"), ("vscode", "http"),
         ("gemini", "stdio"), ("gemini", "http"), ("windsurf", "stdio"), ("windsurf", "http"), ("goose", "stdio"),
         ("goose", "http"), ("agent-sdk", "stdio"), ("agent-sdk", "http"), ("json", "stdio"), ("json", "http")]


def _emit(client, transport, scope="project"):
    return _install.emit(client, name="acme", argv=PINNED, env_refs=["ACME_API_TOKEN"], transport=transport,
                         url="https://acme.example.com/mcp", token_env="ACME_MCP_TOKEN", scope=scope,
                         project_dir="/work/acme", home="/home/dev", platform="linux", environ={})


@pytest.mark.parametrize("client, transport", CASES, ids=lambda v: v)
def test_golden(client, transport):
    emitted = _emit(client, transport)
    golden = GOLDEN / f"{client}.{transport}.{EXT[emitted['format']]}"
    assert emitted["text"] == golden.read_text(encoding="utf-8"), f"{golden.name} differs from the shared golden"
    if emitted["format"] == "json":
        node = json.loads(emitted["text"])
        for key in emitted["key_path"]:
            node = node[key]
        assert node == emitted["entry"]
    elif emitted["format"] == "toml":
        assert tomllib.loads(emitted["text"])["mcp_servers"]["acme"] == emitted["entry"]
    elif emitted["format"] == "text":
        ast.parse(emitted["text"].split("// TypeScript")[0])
    if emitted["command"]:
        for ref in ("${ACME_API_TOKEN}", "${ACME_MCP_TOKEN}"):
            if ref in emitted["command"]:
                assert "'" in emitted["command"].split(ref)[0], "a reference must be single-quoted"


@pytest.fixture(scope="module")
def pkg(tmp_path_factory):
    return make_package(tmp_path_factory.mktemp("acme-install"))


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    return h, project


def acme(pkg, home, *argv, check=True):
    h, project = home
    environ = env(HOME=str(h), USERPROFILE=str(h), XDG_CONFIG_HOME=str(h / ".config"), APPDATA=str(h / "AppData"),
                  ACME_API_TOKEN=PLANTED)
    r = subprocess.run([str(pkg["acme"]), *argv, "--json"], cwd=project, env=environ, capture_output=True, text=True,
                       timeout=120)
    doc = json.loads(r.stdout) if r.stdout.strip() else {}
    if check:
        assert r.returncode == 0, r.stdout + r.stderr
    assert PLANTED not in r.stdout + r.stderr, "a secret value was printed"
    return r.returncode, doc


def test_config_is_pinned_names_secrets_and_never_points_into_site_packages(pkg, home):
    _, doc = acme(pkg, home, "mcp", "config", "--client", ",".join(c for c, t in CASES if t == "stdio"))
    result = doc["result"]
    assert result["pinned"] is True and result["dist"] == "acme-tools" and result["version"] == "1.2.0"
    assert result["warnings"] == []
    site = str(pkg["site"])
    for c in result["clients"]:
        text = c["text"]
        assert "acme-tools==1.2.0" in text, c["client"]
        assert "ACME_API_TOKEN" in text + " ".join(c["notes"]), c["client"]  # Desktop: in the env-file note
        assert site not in text and site not in json.dumps(c["entry"])
    by = {c["client"]: c for c in result["clients"]}
    assert by["claude-code"]["entry"]["command"] == "uvx" and by["claude-code"]["entry"]["args"] == PINNED[1:]
    assert by["claude-desktop"]["entry"]["args"][-2] == "--env-file" and "env" not in by["claude-desktop"]["entry"]


@pytest.mark.parametrize("launcher, head", [("pipx", ["pipx", "run", "--spec", "acme-tools==1.2.0"]),
                                            ("path", None), ("python", None)])
def test_other_launchers(pkg, home, launcher, head):
    _, doc = acme(pkg, home, "mcp", "config", "--client", "json", "--launcher", launcher)
    entry = doc["result"]["clients"][0]["entry"]
    argv = [entry["command"], *entry["args"]]
    if head:
        assert argv[:4] == head
    elif launcher == "path":
        assert argv == [str(pkg["acme"]), "mcp", "serve"]
    else:
        assert argv[1:] == ["-m", "webcortex.cli", "mcp", "serve", "acme_tools.server:app", "--stdio"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_install_writes_merges_is_idempotent_and_keeps_user_files_private(pkg, home):
    h, project = home
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    clients = "claude-code,cursor,claude-desktop,codex,vscode,gemini"
    _, doc = acme(pkg, home, "mcp", "install", "--client", clients, "--write")
    written = {c["client"]: c for c in doc["result"]["clients"]}
    assert all(c["written"] for c in written.values()), written
    merged = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    assert set(merged["mcpServers"]) == {"other", "acme"}, "the other server is kept"
    assert (project / ".mcp.json.bak").exists()
    desktop = Path(written["claude-desktop"]["path"])
    codex = Path(written["codex"]["path"])
    assert str(desktop).startswith(str(h)) and str(codex).startswith(str(h))
    for user_file in (desktop, codex):
        assert stat.S_IMODE(user_file.stat().st_mode) == 0o600, user_file
    for f in [*project.rglob("*"), *h.rglob("*")]:
        if f.is_file():
            assert PLANTED not in f.read_text(encoding="utf-8", errors="replace"), f
            assert str(pkg["site"]) not in f.read_text(encoding="utf-8", errors="replace"), f
    _, again = acme(pkg, home, "mcp", "install", "--client", clients, "--write")
    assert not any(c["written"] for c in again["result"]["clients"]), "a second install changes nothing"


def test_install_needs_write_off_a_terminal_and_dry_run_writes_nothing(pkg, home):
    _, project = home
    code, doc = acme(pkg, home, "mcp", "install", "--client", "claude-code", check=False)
    assert code == 5 and doc["error"]["code"] == "WC322"
    _, doc = acme(pkg, home, "mcp", "install", "--client", "claude-code", "--dry-run")
    assert doc["result"]["clients"][0]["dry_run"] is True and not (project / ".mcp.json").exists()


def test_a_different_entry_needs_force(pkg, home):
    _, project = home
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"acme": {"command": "something-else"}}}),
                                       encoding="utf-8")
    code, doc = acme(pkg, home, "mcp", "install", "--client", "claude-code", "--write", check=False)
    assert code == 1 and doc["error"]["code"] == "WC109"
    _, doc = acme(pkg, home, "mcp", "install", "--client", "claude-code", "--write", "--force")
    assert json.loads((project / ".mcp.json").read_text())["mcpServers"]["acme"]["command"] == "uvx"
    assert "something-else" in (project / ".mcp.json.bak").read_text()


def test_never_written_inside_site_packages(pkg):
    environ = env(HOME=str(pkg["root"] / "h"), ACME_API_TOKEN=PLANTED)
    r = subprocess.run([str(pkg["acme"]), "mcp", "install", "--client", "claude-code", "--write", "--json"],
                       cwd=pkg["site"], env=environ, capture_output=True, text=True, timeout=120)
    assert r.returncode == 8 and json.loads(r.stdout)["error"]["code"] == "WC734"
    assert not (pkg["site"] / ".mcp.json").exists()


def test_http_entries_reference_the_token_by_name(pkg, home):
    _, doc = acme(pkg, home, "mcp", "config", "--client", "claude-code,vscode,codex", "--transport", "http",
                  "--url", "https://acme.example.com/mcp", "--token-env", "ACME_MCP_TOKEN")
    for c in doc["result"]["clients"]:
        assert "ACME_MCP_TOKEN" in c["text"] and "https://acme.example.com/mcp" in c["text"]


def test_lock_adds_expect_digest(pkg, home):
    _, project = home
    _, pin = acme(pkg, home, "mcp", "pin", "--write")
    assert (project / "tools.lock").exists()
    _, doc = acme(pkg, home, "mcp", "config", "--client", "json", "--lock", "tools.lock")
    entry = doc["result"]["clients"][0]["entry"]
    assert entry["args"][-2:] == ["--expect-digest", f"sha256:{pin['result']['sha256']}"]


def test_an_unpublished_app_gets_an_unpinned_entry_with_a_warning(tmp_path):
    (tmp_path / "tools.py").write_text(
        "from webcortex import ToolServer\napp = ToolServer('local')\n"
        "@app.tool(read_only=True)\ndef ping() -> str:\n    '''Ping.'''\n    return 'pong'\n"
        "if __name__ == '__main__':\n    app.main()\n", encoding="utf-8")
    r = subprocess.run([sys.executable, "tools.py", "mcp", "config", "--client", "claude-code", "--json"],
                       cwd=tmp_path, env=env(HOME=str(tmp_path)), capture_output=True, text=True, timeout=60)
    doc = json.loads(r.stdout)
    assert r.returncode == 0 and doc["result"]["pinned"] is False
    assert doc["result"]["warnings"][0]["code"] == "WC733"
    entry = doc["result"]["clients"][0]["entry"]
    assert entry["command"] == sys.executable and entry["args"][-2:] == [f"{tmp_path / 'tools.py'}:app", "--stdio"]


def test_unknown_client_is_a_usage_error(pkg, home):
    code, doc = acme(pkg, home, "mcp", "config", "--client", "notepad", check=False)
    assert code == 2 and doc["error"]["code"] == "WC110"
