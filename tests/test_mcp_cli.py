"""`webcortex mcp config | install | list | call | read | prompt` (2.11, step 8)."""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import pytest

from webcortex import cli
from mcp_helpers import serve

SECRET = "sekret-value-0123456789abcdef"
SOURCE = '''
from webcortex import WebCortex
app = WebCortex("Notes App", description="notes")
app.api_key("NOTES_KEY", id="agent", scopes=["webcortex:mcp", "notes:read"])

@app.tool(read_only=True, scopes=["notes:read"])
def search(query: str) -> list:
    """Search."""
    return [query]

@app.mcp_resource("notes://recent")
def recent() -> list:
    return ["a"]

@app.mcp_prompt()
def summarise(id: str) -> str:
    return f"summarise {id}"
'''


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "api.py").write_text(SOURCE, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("WEBCORTEX_API_KEY", SECRET)
    monkeypatch.setenv("NOTES_KEY", SECRET)
    return tmp_path


def _run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err or "--show-secrets" in argv, "a key value was printed"
    return code, out.out, out.err


def _json(capsys, *argv):
    code, out, _ = _run(capsys, *argv)
    assert code == 0, out
    return json.loads(out)


@pytest.mark.parametrize("client, transport", [
    ("claude-code", "stdio"), ("claude-code", "http"), ("cursor", "stdio"), ("cursor", "http"),
    ("claude-desktop", "stdio"), ("codex", "stdio"), ("codex", "http"),
])
def test_config_entries_reference_the_key_and_use_absolute_paths(project, capsys, client, transport):
    doc = _json(capsys, "mcp", "config", "api.py", "--client", client, f"--{transport}", "--json")
    assert doc["name"] == "Notes-App"
    e = doc["entry"]
    if transport == "stdio":
        assert Path(e["command"]).is_absolute() and e["command"] == sys.executable
        assert e["args"][:5] == ["-m", "webcortex.cli", "mcp", "serve", str((project / "api.py").resolve())]
        assert e["args"][-2:] == ["--cwd", str(project.resolve())] and "--stdio" in e["args"]
    expected = {
        ("claude-code", "stdio"): lambda: e["env"] == {"WEBCORTEX_API_KEY": "${WEBCORTEX_API_KEY:-}"}
                                          and e["type"] == "stdio",
        ("claude-code", "http"): lambda: e == {"type": "http", "url": e["url"],
                                               "headers": {"x-api-key": "${WEBCORTEX_API_KEY:-}"}},
        ("cursor", "stdio"): lambda: e["env"] == {"WEBCORTEX_API_KEY": "${env:WEBCORTEX_API_KEY}"},
        ("cursor", "http"): lambda: e["headers"] == {"x-api-key": "${env:WEBCORTEX_API_KEY}"},
        ("claude-desktop", "stdio"): lambda: "env" not in e and doc["notes"],
        ("codex", "stdio"): lambda: e["env_vars"] == ["WEBCORTEX_API_KEY", "WEBCORTEX_TOKEN"] and e["cwd"],
        ("codex", "http"): lambda: e["env_http_headers"] == {"x-api-key": "WEBCORTEX_API_KEY"},
    }[(client, transport)]
    assert expected(), e
    if transport == "http":
        assert e["url"].endswith("/_webcortex/mcp")


def test_config_text_and_show_secrets(project, capsys):
    code, out, _ = _run(capsys, "mcp", "config", "api.py")
    assert code == 0 and '"mcpServers"' in out and "claude mcp add --scope project" in out
    code, out, _ = _run(capsys, "mcp", "config", "api.py", "--client", "codex")
    assert "[mcp_servers.Notes-App]" in out
    tomllib.loads(out.split("\n", 1)[1].split("\n#")[0])
    code, out, _ = _run(capsys, "mcp", "config", "api.py", "--http", "--show-secrets")
    assert SECRET in out, "--show-secrets embeds the value on stdout"
    code, out, _ = _run(capsys, "mcp", "config", "api.py", "--client", "claude-desktop", "--http")
    assert code == 0 and "custom connector" in out


def test_claude_code_user_scope_is_a_command_not_a_file(project, capsys):
    code, out, _ = _run(capsys, "mcp", "install", "api.py", "--client", "claude-code", "--scope", "user", "--yes")
    assert code == 0 and "claude mcp add --scope user -e 'WEBCORTEX_API_KEY=${WEBCORTEX_API_KEY:-}' " \
                          "--transport stdio Notes-App --" in out
    assert not (project / ".mcp.json").exists()


def test_install_merges_backs_up_and_refuses_to_clobber(project, capsys):
    target = project / ".mcp.json"
    target.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}), encoding="utf-8")
    code, out, _ = _run(capsys, "mcp", "install", "api.py", "--client", "claude-code", "--dry-run")
    assert code == 0 and "dry run" in out and "Notes-App" not in target.read_text()
    code, _, err = _run(capsys, "mcp", "install", "api.py", "--client", "claude-code")
    assert code == 1 and "WC322" in err, "off a terminal, only --yes writes"
    code, out, _ = _run(capsys, "mcp", "install", "api.py", "--client", "claude-code", "--yes")
    assert code == 0
    doc = json.loads(target.read_text())
    assert doc["keep"] == 1 and doc["mcpServers"]["other"] == {"command": "x"}
    assert doc["mcpServers"]["Notes-App"]["type"] == "stdio"
    assert (project / ".mcp.json.bak").exists()
    code, out, _ = _run(capsys, "mcp", "install", "api.py", "--client", "claude-code", "--yes")
    assert code == 0 and "already installed" in out
    code, _, err = _run(capsys, "mcp", "install", "api.py", "--client", "claude-code", "--http", "--yes")
    assert code == 1 and "WC109" in err and "--force" in err
    code, _, _ = _run(capsys, "mcp", "install", "api.py", "--client", "claude-code", "--http", "--yes", "--force")
    assert code == 0 and json.loads(target.read_text())["mcpServers"]["Notes-App"]["type"] == "http"
    code, _, _ = _run(capsys, "mcp", "install", "api.py", "--client", "cursor", "--yes", "--name", "notes")
    assert json.loads((project / ".cursor" / "mcp.json").read_text())["mcpServers"]["notes"]["type"] == "stdio"


def test_install_writes_user_files_for_desktop_and_codex_and_never_rewrites_toml(project, capsys):
    home = Path.home()
    code, _, _ = _run(capsys, "mcp", "install", "api.py", "--client", "claude-desktop", "--yes")
    assert code == 0
    written = list(home.rglob("claude_desktop_config.json"))
    assert len(written) == 1 and "Notes-App" in json.loads(written[0].read_text())["mcpServers"]
    codex = home / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text('model = "o4"\n\n[mcp_servers.other]\ncommand = "x"\n', encoding="utf-8")
    code, _, _ = _run(capsys, "mcp", "install", "api.py", "--client", "codex", "--scope", "user", "--yes")
    assert code == 0
    text = codex.read_text()
    assert text.startswith('model = "o4"\n\n[mcp_servers.other]\ncommand = "x"\n'), "the file was rewritten"
    parsed = tomllib.loads(text)
    assert parsed["mcp_servers"]["Notes-App"]["env_vars"] == ["WEBCORTEX_API_KEY", "WEBCORTEX_TOKEN"]
    code, _, err = _run(capsys, "mcp", "install", "api.py", "--client", "codex", "--scope", "user", "--http",
                        "--yes", "--force")
    assert code == 1 and "never rewrites" in err


def test_no_key_value_reaches_any_written_file(project, capsys):
    for client in ("claude-code", "cursor", "codex", "claude-desktop"):
        for transport in ("stdio", "http"):
            if client == "claude-desktop" and transport == "http":
                continue
            _run(capsys, "mcp", "install", "api.py", "--client", client, f"--{transport}", "--yes", "--force",
                 "--name", f"n-{transport}")
    for f in [*project.rglob("*.json"), *project.rglob("*.toml"), *project.rglob("*.bak")]:
        assert SECRET not in f.read_text(), f


def test_list_call_read_prompt_in_process(project, capsys, monkeypatch):
    monkeypatch.delenv("WEBCORTEX_API_KEY")
    doc = _json(capsys, "mcp", "list", "api.py", "--scopes", "notes:read")
    assert [t["name"] for t in doc["tools"]] == ["search"]
    assert [r["uri"] for r in doc["resources"]][0] == "notes://recent"
    assert doc["prompts"][0]["name"] == "summarise"
    result = _json(capsys, "mcp", "call", "search", "api.py", "--scopes", "notes:read", "--args", '{"query": "q"}')
    assert result["structuredContent"] == ["q"] and result["resultType"] == "complete"
    code, out, _ = _run(capsys, "mcp", "call", "search", "api.py", "--args", '{"query": "q"}')
    assert code == 1 and json.loads(out)["isError"] is True, "no scopes: refused, and the exit says so"
    assert _json(capsys, "mcp", "read", "notes://recent", "api.py")["contents"][0]["text"] == '["a"]'
    got = _json(capsys, "mcp", "prompt", "summarise", "api.py", "--args", '{"id": "3"}')
    assert got["messages"][0]["content"]["text"] == "summarise 3"
    monkeypatch.setenv("WEBCORTEX_API_KEY", "wrong-key-0123456789abcdef")
    code, _, err = _run(capsys, "mcp", "list", "api.py")
    assert code == 1 and "WC603" in err


def test_list_and_call_against_a_served_app(project, capsys):
    with serve(SOURCE, project, env={"NOTES_KEY": SECRET}) as base:
        doc = _json(capsys, "mcp", "list", "--url", base)
        assert [t["name"] for t in doc["tools"]] == ["search"], "the key from the environment"
        result = _json(capsys, "mcp", "call", "search", "--url", base + "/_webcortex/mcp", "--args", '{"query": "x"}')
        assert result["structuredContent"] == ["x"]
        code, _, err = _run(capsys, "mcp", "list", "--url", base, "--key", "nope-nope-nope-nope-nope")
        assert code == 1 and "WC603" in err
    code, _, err = _run(capsys, "mcp", "list", "--url", "http://127.0.0.1:9")
    assert code == 1 and "WC108" in err
