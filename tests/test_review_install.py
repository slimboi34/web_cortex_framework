"""Review round 1, the install findings (FINDINGS-guard 12, FINDINGS-wc-exec 7, FIX-DECISIONS D8).

Each test is one of the reviewers' repros (scratchpad/review/guard/t09_install.py and
review/wc-exec/08_install_symlinked_dir.py) turned into a regression test:

* a project's .vscode / .cursor that is a symbolic link to another directory (the user's own
  ~/.cursor, or anywhere) was written through: only the final component was checked;
* Goose's YAML held a raw U+2028 and DEL, and the printed Codex TOML a raw DEL (invalid TOML);
* merging into a JSON file rewrote 1e999 as Infinity (not JSON) and a lone surrogate escape
  crashed the write;
* the gemini command line let gemini take the server's own -e/-s/-t/-H/--trust as its options.

Every test runs with HOME (and the per-user folders) inside tmp_path.
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from webcortex.guard import _install

POSIX_LINKS = pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    home, project, elsewhere = tmp_path / "home", tmp_path / "project", tmp_path / "elsewhere"
    for folder in (home, project, elsewhere):
        folder.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    return home, project, elsewhere


def _emit(client, *, scope="project", argv=("/opt/acme/bin/acme", "mcp", "serve"), home, project, **kw):
    return _install.emit(client, name="acme", argv=list(argv), env_refs=["ACME_TOKEN"], scope=scope,
                         project_dir=str(project), home=str(home), **kw)


# ----------------------------------------------------- 1. no link anywhere in the path --


@POSIX_LINKS
@pytest.mark.parametrize("client, folder", [("vscode", ".vscode"), ("cursor", ".cursor"), ("gemini", ".gemini")])
def test_a_symlinked_project_config_directory_is_refused(dirs, client, folder):
    home, project, elsewhere = dirs
    os.symlink(elsewhere, project / folder)
    with pytest.raises(_install.InstallError) as caught:
        _install.plan(_emit(client, home=home, project=project))
    assert caught.value.reason == "target_refused"
    assert folder in caught.value.message and "symbolic link" in caught.value.message
    assert list(elsewhere.iterdir()) == []


@POSIX_LINKS
def test_a_project_cursor_linked_to_the_users_own_cursor_is_left_alone(dirs):
    """wc-exec 08: a repository plants .cursor -> ~/.cursor, so a project install would become global."""
    home, project, _ = dirs
    (home / ".cursor").mkdir()
    user_file = home / ".cursor" / "mcp.json"
    user_file.write_text('{"mcpServers": {"existing": {"command": "x"}}}', encoding="utf-8")
    os.symlink(home / ".cursor", project / ".cursor")
    with pytest.raises(_install.InstallError) as caught:
        _install.plan(_emit("cursor", home=home, project=project))
    assert caught.value.reason == "target_refused"
    assert json.loads(user_file.read_text(encoding="utf-8")) == {"mcpServers": {"existing": {"command": "x"}}}


@POSIX_LINKS
@pytest.mark.parametrize("client, parts", [("cursor", (".cursor",)), ("gemini", (".gemini",)),
                                           ("claude-desktop", ("Library", "Application Support"))])
def test_a_symlinked_directory_below_home_is_refused_at_user_scope(dirs, client, parts):
    home, project, elsewhere = dirs
    parent = home.joinpath(*parts[:-1])
    parent.mkdir(parents=True, exist_ok=True)
    os.symlink(elsewhere, parent / parts[-1])
    emitted = _emit(client, scope="user", home=home, project=project, platform="darwin")
    with pytest.raises(_install.InstallError) as caught:
        _install.plan(emitted)
    assert caught.value.reason == "target_refused"
    assert list(elsewhere.iterdir()) == []


@POSIX_LINKS
def test_a_directory_swapped_for_a_link_after_the_plan_is_not_written_through(dirs):
    """The write walks the path itself (O_NOFOLLOW per directory), so a swap after plan() can't escape."""
    home, project, elsewhere = dirs
    (project / ".vscode").mkdir()
    planned = _install.plan(_emit("vscode", home=home, project=project))
    (project / ".vscode").rmdir()
    os.symlink(elsewhere, project / ".vscode")
    with pytest.raises(_install.InstallError) as caught:
        _install.write(planned)
    assert caught.value.reason == "target_refused"
    assert list(elsewhere.iterdir()) == []


@POSIX_LINKS
def test_a_final_link_swapped_in_after_the_plan_is_replaced_not_followed(dirs):
    home, project, elsewhere = dirs
    planned = _install.plan(_emit("claude-code", home=home, project=project))
    victim = elsewhere / "victim.json"
    victim.write_text("{}", encoding="utf-8")
    os.symlink(victim, project / ".mcp.json")
    try:
        _install.write(planned)
    except _install.InstallError as exc:
        assert exc.reason == "target_refused"
    assert victim.read_text(encoding="utf-8") == "{}"


def test_a_plain_project_install_still_writes(dirs):
    home, project, _ = dirs
    for client in ("vscode", "cursor", "gemini", "claude-code"):
        result = _install.write(_install.plan(_emit(client, home=home, project=project)))
        assert result["written"] and Path(result["path"]).is_file()
    result = _install.write(_install.plan(_emit("cursor", scope="user", home=home, project=project)))
    assert result["written"] and (home / ".cursor" / "mcp.json").stat().st_mode & 0o777 == 0o600


def test_a_leftover_temporary_file_does_not_break_the_write(dirs):
    home, project, _ = dirs
    (project / f"..mcp.json.{os.getpid()}.tmp").write_text("left over", encoding="utf-8")
    (project / f".mcp.json.{os.getpid()}.tmp").write_text("left over", encoding="utf-8")
    result = _install.write(_install.plan(_emit("claude-code", home=home, project=project)))
    assert result["written"]
    assert json.loads((project / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["acme"]


# ----------------------------------------------- 2./3. the printed YAML and TOML texts --

ODD = ["/opt/acme/bin/acme", "mcp", "\x7fdel", "line sep", "para sep", "c1\x85\x9b", "tab\there",
       "bom﻿", "esc\x1b[31m"]
RAW = ("\x7f", " ", " ", "\x85", "\x9b", "﻿", "\x1b")


def test_goose_yaml_escapes_line_separators_del_and_c1(dirs):
    home, project, _ = dirs
    text = _emit("goose", argv=ODD, home=home, project=project)["text"]
    assert not any(char in text for char in RAW), repr(text)
    args_line = next(line for line in text.splitlines() if line.strip().startswith("args:"))
    scalar_list = args_line.split("args:", 1)[1].strip()
    assert json.loads(scalar_list) == ODD[1:]  # the escapes used are JSON's and YAML's alike (\uXXXX)
    cmd_line = next(line for line in text.splitlines() if line.strip().startswith("cmd:"))
    assert json.loads(cmd_line.split("cmd:", 1)[1].strip()) == ODD[0]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")
def test_the_printed_codex_toml_escapes_del_and_parses(dirs):
    import tomllib

    home, project, _ = dirs
    emitted = _emit("codex", scope="user", argv=ODD, home=home, project=project)
    assert "\x7f" not in emitted["text"] and "\x85" not in emitted["text"]
    parsed = tomllib.loads(emitted["text"])["mcp_servers"]["acme"]
    assert parsed["command"] == ODD[0] and parsed["args"] == ODD[1:]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is Python 3.11+")
def test_codex_merge_with_del_in_argv_is_written(dirs):
    import tomllib

    home, project, _ = dirs
    config = home / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text('model = "x"\n', encoding="utf-8")
    emitted = _emit("codex", scope="user", argv=["/bin/acme", "\x7f"], home=home, project=project)
    assert _install.write(_install.plan(emitted))["written"]
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["model"] == "x" and parsed["mcp_servers"]["acme"]["args"] == ["\x7f"]


def test_an_argv_that_isnt_valid_unicode_or_starts_with_a_dash_is_refused(dirs):
    home, project, _ = dirs
    for argv in (["/bin/acme", "bad\udcff"], ["-e", "x"], ["--trust"]):
        with pytest.raises(_install.InstallError) as caught:
            _emit("gemini", argv=argv, home=home, project=project)
        assert caught.value.reason == "invalid"


# ------------------------------------------------------------- 4. numbers stay exact --


def test_the_json_merge_keeps_every_number_byte_exact(dirs):
    home, project, _ = dirs
    settings = project / ".gemini" / "settings.json"
    settings.parent.mkdir()
    numbers = ["1e999", "-1e999", "123456789012345678901234567890", "0.1000000000000000055511151231257827",
               "1E5", "-0", "2.50", "1e-400"]
    body = ", ".join(f'"n{i}": {raw}' for i, raw in enumerate(numbers))
    settings.write_text('{"ui": {' + body + '}, "list": [1.0, 3]}\n', encoding="utf-8")
    _install.write(_install.plan(_emit("gemini", home=home, project=project)))
    text = settings.read_text(encoding="utf-8")
    for i, raw in enumerate(numbers):
        assert f'"n{i}": {raw}' in text, (raw, text)
    assert "1.0," in text and "Infinity" not in text

    def refuse(constant):
        raise ValueError(constant)

    data = json.loads(text, parse_constant=refuse)  # strict JSON: no NaN/Infinity
    assert data["mcpServers"]["acme"]["command"] == "/opt/acme/bin/acme"


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_file_holding_nan_or_infinity_is_left_alone(dirs, constant):
    home, project, _ = dirs
    settings = project / ".gemini" / "settings.json"
    settings.parent.mkdir()
    original = '{"ui": {"scale": ' + constant + '}}\n'
    settings.write_text(original, encoding="utf-8")
    with pytest.raises(_install.InstallError) as caught:
        _install.plan(_emit("gemini", home=home, project=project))
    assert caught.value.reason == "unreadable"
    assert settings.read_text(encoding="utf-8") == original


def test_a_lone_surrogate_escape_in_the_file_does_not_crash_the_write(dirs):
    home, project, _ = dirs
    settings = project / ".mcp.json"
    settings.write_text('{"note": "half \\ud800 a pair", "mcpServers": {}}\n', encoding="utf-8")
    result = _install.write(_install.plan(_emit("claude-code", home=home, project=project)))
    assert result["written"]
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["note"] == "half \ud800 a pair" and "acme" in data["mcpServers"]


# ------------------------------------------------- 5. gemini: "--" before the arguments --


def test_the_gemini_command_ends_its_own_options_before_the_servers_arguments(dirs):
    home, project, _ = dirs
    argv = ["/opt/acme/bin/acme", "-e", "X=1", "-s", "user", "--trust", "-t", "sse", "-H", "A: b"]
    for scope in ("project", "user"):
        command = shlex.split(_emit("gemini", scope=scope, argv=argv, home=home, project=project)["command"])
        name_at = command.index("acme")
        # gemini mcp add [options] <name> <commandOrUrl> -- [args...]: gemini's own parser stops at "--"
        assert command[name_at + 1:] == [argv[0], "--", *argv[1:]], command
        assert "--" not in command[:name_at]
