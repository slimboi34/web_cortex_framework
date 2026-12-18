"""Scaffolds, `webcortex check`'s agent-surface problems, context and doctor (2.11, step 10)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from webcortex import WebCortex, starters
from webcortex.cli import main
from mcp_helpers import serve


@pytest.mark.parametrize("template", ["mcp", "cli"])
def test_the_new_starters_check_clean_and_pass_their_own_tests(template, tmp_path):
    files = starters.files_for(template, "Demo App", "a demo")
    for relative, contents in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("WEBCORTEX_")},
           "WEBCORTEX_API_KEY": "test-key-abcdefghijklmnop"}
    check = subprocess.run([sys.executable, "-m", "webcortex.cli", "check", "api.py"], cwd=tmp_path, env=env,
                           capture_output=True, text=True, timeout=120)
    assert check.returncode == 0, check.stderr
    report = json.loads(check.stdout)
    levels = {p["level"] for p in report["agent_surface"]["problems"]}
    assert not levels & {"error", "warn"}, report["agent_surface"]["problems"]
    tests = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=tmp_path,
                           env=env, capture_output=True, text=True, timeout=300)
    assert tests.returncode == 0, tests.stdout[-3000:] + tests.stderr[-2000:]
    if template == "mcp":
        cfg = json.loads(files[".mcp.json"])
        assert cfg["mcpServers"]["Demo-App"]["args"] == ["mcp", "serve", "api.py", "--stdio"]
        assert "test-key" not in files[".mcp.json"]
    else:
        assert '[project.scripts]\ndemo-app = "api:main"' in files["pyproject.toml"]
        assert "<!-- webcortex:agent-surfaces:start -->" in files["AGENTS.md"]


def _problems(app: WebCortex) -> dict:
    return {p["id"]: p for p in app.check()["agent_surface"]["problems"]}


def _tool_app(**auth) -> WebCortex:
    app = WebCortex("p")
    if auth.get("key"):
        app.api_key("K", id="k", scopes=auth["key"])
    return app


def test_tool_no_description_and_long_description():
    app = _tool_app()
    app.static("POST", "/a", {}, tool=True, tool_name="bare", destructive=False)
    app.static("POST", "/b", {}, tool=True, tool_name="wordy", destructive=False, description="x" * 1100)
    p = _problems(app)
    assert p["tool.no_description"]["subject"] == "tool bare" and p["tool.no_description"]["level"] == "warn"
    assert p["tool.long_description"]["subject"] == "tool wordy"


def test_tool_destructive_undeclared_and_public():
    app = _tool_app(key=["webcortex:mcp", "w"])

    @app.tool(description="d")
    def change() -> dict:
        return {}

    @app.delete("/x/{id}", tool=True)
    def remove(id: int) -> dict:
        """d"""
        return {}

    p = _problems(app)
    assert p["tool.destructive_undeclared"]["subject"] == "tool change"
    assert p["tool.destructive_public"]["level"] == "error" and p["tool.destructive_public"]["subject"] == "tool delete_x_by_id"


def test_check_exits_1_on_an_error(tmp_path, monkeypatch, capsys):
    (tmp_path / "api.py").write_text(
        "from webcortex import WebCortex\napp = WebCortex('e')\napp.api_key('K', id='k', scopes=['webcortex:mcp'])\n"
        "@app.delete('/x/{id}', tool=True)\ndef remove(id: int) -> dict:\n    '''Remove.'''\n    return {}\n",
        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert main(["check"]) == 1
    assert "tool.destructive_public" in capsys.readouterr().err


def test_tool_name_length_and_reserved_cli_name():
    app = _tool_app()
    app.static("GET", "/a", {}, tool=True, tool_name="n" * 65, description="d")
    app.static("GET", "/b", {}, tool=True, tool_name="list", description="d")
    p = _problems(app)
    assert p["tool.name_length"]["level"] == "warn"
    assert p["tool.reserved_cli_name"]["level"] == "info" and p["tool.reserved_cli_name"]["subject"] == "tool list"


def test_schema_problems():
    app = _tool_app()
    app.static("POST", "/a", {}, tool=True, tool_name="flat", description="d", destructive=False,
               input_schema={"type": "array"})
    app.static("POST", "/b", {}, tool=True, tool_name="loose", description="d", destructive=False,
               input_schema={"type": "object", "properties": {"anything": {}, "json": {"type": "string"},
                                                              "bad name": {"type": "string"}}})
    app.static("POST", "/c", {}, tool=True, tool_name="dangling", description="d", destructive=False,
               input_schema={"type": "object", "properties": {"x": {"$ref": "#/$defs/Nope"}}})
    problems = app.check()["agent_surface"]["problems"]
    ids = {(p["id"], p["subject"]) for p in problems}
    assert ("schema.not_object", "tool flat") in ids
    assert ("schema.untyped_param", "tool loose") in ids
    assert sum(1 for p in problems if p["id"] == "schema.cli_flag" and p["subject"] == "tool loose") == 2
    assert ("schema.unresolved_ref", "tool dangling") in ids
    assert ("schema.output_unvalidated", "tool flat") in ids


def test_resource_and_prompt_problems_are_boot_refusals():
    app = WebCortex("r")
    app.mcp_resource("n://same", name="a")(lambda: {})
    app.mcp_resource("n://same", name="b")(lambda: {})
    with pytest.raises(ValueError, match="overlap"):  # resource.bad_uri
        app.check()
    app = WebCortex("g")
    app.get("/r", tool=True, approval="required", resource="n://r")(lambda: {})
    with pytest.raises(ValueError, match="requires approval"):  # resource.gated
        app.check()
    app = WebCortex("pg")

    @app.mcp_prompt()
    def p(x: str) -> str:
        return x

    app._routes[-1]["approval"] = "required"
    app._routes[-1]["tool"]["expose"] = True
    with pytest.raises(ValueError, match="requires approval"):  # prompt.gated
        app.check()
    with pytest.raises(ValueError, match="must be annotated str"):  # prompt.non_string_arg
        WebCortex("n").mcp_prompt("n")(lambda n: "")


def test_mcp_unreachable():
    app = _tool_app(key=["read"])
    app.static("GET", "/a", {}, tool=True, tool_name="a", description="d")
    assert _problems(app)["mcp.unreachable"]["level"] == "warn"
    app.anonymous_scopes("webcortex:mcp")
    assert "mcp.unreachable" not in _problems(app)


def test_context_and_doctor_describe_the_agent_surfaces(tmp_path, monkeypatch):
    for relative, contents in starters.files_for("mcp", "demo", "a demo").items():
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(contents, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WEBCORTEX_API_KEY", "test-key-abcdefghijklmnop")
    from webcortex.cli import _load_app

    app = _load_app("api.py")
    pack = app.context_pack()
    assert "## Agent surfaces" in pack and "delete_note" in pack and "notes://recent" in pack
    checks = {c["id"]: c for c in app.doctor()["checks"]}
    assert checks["mcp.surface"]["status"] == "ok" and checks["cli.surface"]["status"] == "ok"


def test_doctor_online_asks_the_running_app_which_revisions_it_speaks(tmp_path, monkeypatch):
    source = "from webcortex import WebCortex\napp = WebCortex('live', port=__PORT__)\n" \
             "@app.tool(read_only=True)\ndef hi() -> dict:\n    '''Hi.'''\n    return {}\n"
    with serve(source, tmp_path) as base:
        monkeypatch.chdir(tmp_path)
        from webcortex.cli import _load_app

        app = _load_app("api.py")
        checks = {c["id"]: c for c in app.doctor(online=True, url=base)["checks"]}
        assert checks["mcp.online"]["status"] == "ok", checks["mcp.online"]
        assert "2026-07-28" in checks["mcp.online"]["message"] and "2025-11-25" in checks["mcp.online"]["message"]
