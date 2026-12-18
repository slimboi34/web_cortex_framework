"""The agent CLI (2.11, agent surfaces step 9), against the shared contract.

Off a terminal (pytest's capsys is not one) every invocation prints exactly
one JSON line; exit codes follow `agentcli.EXIT_CODES`, one test per row.
"""

from __future__ import annotations

import io
import json
import os
import string
import subprocess
import sys
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from webcortex import HTTPError, WebCortex
from webcortex.agentcli import EXIT_CODES, MARK_END, MARK_START
from mcp_helpers import serve

KEY = "cli-key-0123456789abcdefgh"

SOURCE = '''
from webcortex import WebCortex, HTTPError

app = WebCortex("clitest", description="CLI test app")
app.api_key("CLI_KEY", id="agent", scopes=["webcortex:mcp", "notes:read", "notes:write", "notes:purge"])
CALLS = {"delete": 0, "purge": 0, "edit": 0}

@app.tool(read_only=True, examples=[{"text": "hi"}])
def echo(s: str = "", i: int = 0, f: float = 0.0, b: bool = False, tags: list[str] = [],
         meta: dict = {}, choice: str = "a") -> dict:
    """Echo the arguments back."""
    return {"s": s, "i": i, "f": f, "b": b, "tags": tags, "meta": meta}

@app.get("/items/{id}", tool=True, tool_name="get_item", scopes=["notes:read"])
def get_item(id: int) -> dict:
    """Get an item."""
    if id != 1:
        raise HTTPError(404, f"no item {id}")
    return {"id": 1}

@app.tool(read_only=True)
def boom() -> dict:
    """Always fails."""
    raise RuntimeError("kaboom")

@app.delete("/items/{id}", tool=True, tool_name="delete_item", scopes=["notes:write"])
def delete_item(id: int) -> dict:
    """Delete an item."""
    CALLS["delete"] += 1
    return {"deleted": id}

@app.tool()
def edit(text: str) -> dict:
    """Undeclared: counts as destructive."""
    CALLS["edit"] += 1
    return {"text": text}

@app.tool(destructive=True, approval="required", scopes=["notes:purge"])
def purge() -> dict:
    """Gated."""
    CALLS["purge"] += 1
    return {}

@app.tool("list", read_only=True)
def list_tool() -> dict:
    """A tool whose name is a reserved word."""
    return {"listed": True}

@app.tool(actuator=True, destructive=True)
def arm(deg: int) -> dict:
    return {"deg": deg}

@app.tool(read_only=True)
def calls() -> dict:
    return dict(CALLS)

def main():
    raise SystemExit(app.cli())
'''


@pytest.fixture
def mod(tmp_path, monkeypatch):
    """The app module, imported fresh, with cwd=tmp_path."""
    (tmp_path / "api.py").write_text(SOURCE, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLI_KEY", KEY)
    monkeypatch.delenv("WEBCORTEX_API_KEY", raising=False)
    monkeypatch.delenv("WEBCORTEX_URL", raising=False)
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"clitest_{id(tmp_path)}", tmp_path / "api.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def run(app, capsys, *argv, scopes="notes:read,notes:write,notes:purge"):
    args = [*argv] + (["--scopes", scopes] if scopes is not None else [])
    code = app.cli(args, prog="clitest")
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1, f"exactly one JSON line on stdout, got {out!r}"
    return code, json.loads(lines[0])


# ---------------------------------------------------------------- one test per exit code


def test_exit_0_success(mod, capsys):
    code, doc = run(mod.app, capsys, "echo", "--s", "x")
    assert code == 0 and doc["ok"] is True and doc["result"]["s"] == "x" and doc["tool"] == "echo"


def test_exit_1_the_tool_failed(mod, capsys):
    code, doc = run(mod.app, capsys, "boom")
    assert code == 1 and doc["ok"] is False and doc["error"]["code"] == "WC002"
    assert "Traceback" not in json.dumps(doc)


@pytest.mark.parametrize("argv", [["echo", "--nope", "1"], ["echo", "--i", "1.5"], ["echo", "--input", "[1]"],
                                  ["echo", "--choice"], ["nope"], ["call"], ["get_item"]])
def test_exit_2_usage(mod, capsys, argv):
    code, doc = run(mod.app, capsys, *argv)
    assert code == 2 and doc["error"]["code"] in ("WC110", "WC206", "WC314"), doc


def test_exit_2_has_a_did_you_mean(mod, capsys):
    _, doc = run(mod.app, capsys, "echo", "--tag", "x")
    assert "--tags" in doc["error"]["hint"]
    _, doc = run(mod.app, capsys, "ecoh")
    assert "'echo'" in doc["error"]["hint"]


def test_exit_3_not_found(mod, capsys):
    code, doc = run(mod.app, capsys, "get_item", "--id", "7")
    assert code == 3 and doc["error"]["code"] == "WC207"


def test_exit_4_not_permitted(mod, capsys):
    code, doc = run(mod.app, capsys, "list", "--key", "wrong-key-0123456789abcd", scopes=None)
    assert code == 4 and doc["error"]["code"] == "WC603"


def test_exit_5_confirmation_and_the_handler_never_runs(mod, capsys):
    for tool in (["delete_item", "--id", "1"], ["edit", "--arg-text", "t"]):
        code, doc = run(mod.app, capsys, *tool)
        assert code == 5 and doc["error"]["code"] == "WC327" and "--yes" in doc["error"]["hint"]
    assert mod.CALLS == {"delete": 0, "purge": 0, "edit": 0}
    code, doc = run(mod.app, capsys, "edit", "--arg-text", "t", "-y")
    assert code == 0 and mod.CALLS["edit"] == 1 and doc["result"] == {"text": "t"}
    # Bad arguments are reported before the confirmation check (exit 2, not 5).
    code, doc = run(mod.app, capsys, "delete_item", "--id", "x")
    assert code == 2 and doc["error"]["code"] == "WC206"
    code, doc = run(mod.app, capsys, "delete_item")
    assert code == 2 and doc["error"]["code"] == "WC206"


def test_exit_6_rate_limited_over_url(tmp_path, capsys, monkeypatch):
    src = SOURCE.replace('app = WebCortex("clitest", description="CLI test app")',
                         'app = WebCortex("clitest", description="CLI test app")\napp.rate_limit(per_second=0.01, burst=2)')
    with serve(src, tmp_path, env={"CLI_KEY": KEY}) as base:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("WEBCORTEX_API_KEY", KEY)
        from webcortex import agentcli

        codes = []
        for _ in range(3):
            codes.append(agentcli.main(None, ["echo", "--url", base], prog="x"))
            out = json.loads(capsys.readouterr().out)
        assert codes[-1] == 6 and out["error"]["code"] == "WC401" and out["error"]["status"] == 429


def test_exit_7_unreachable(mod, capsys):
    code, doc = run(mod.app, capsys, "echo", "--url", "http://127.0.0.1:9", scopes=None)
    assert code == 7 and doc["error"]["code"] == "WC108"


def test_exit_8_the_app_could_not_be_loaded(tmp_path):
    (tmp_path / "broken.py").write_text("raise RuntimeError('nope')\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-m", "webcortex.cli", "cli", "broken.py", "list"], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 8
    assert json.loads(proc.stdout)["error"]["code"] == "WC102"


def test_exit_9_approval_with_and_without_yes(mod, capsys):
    for extra in ([], ["--yes"], ["--dry-run"]):
        code, doc = run(mod.app, capsys, "purge", *extra)
        assert code == 9, doc
        assert (doc.get("refusal") or doc.get("error"))["code"] == "WC309"
    assert mod.CALLS["purge"] == 0


def test_exit_10_actuators_are_not_available_in_process(mod, capsys):
    code, doc = run(mod.app, capsys, "call", "arm", "--deg", "3", "--yes")
    assert code == 2 and doc["error"]["code"] == "WC314", "not even listed in-process"
    from webcortex.agentcli import exit_code_for

    assert exit_code_for({"code": "WC507"}) == 10 and exit_code_for({"code": "WC502", "status": 423}) == 10


def test_exit_130_interrupted(mod, capsys, monkeypatch):
    from webcortex import agentcli

    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(agentcli.Program, "run", interrupted)
    assert mod.app.cli(["echo"], prog="x") == 130


def test_every_exit_code_is_documented():
    doc = (Path(__file__).resolve().parent.parent / "docs" / "agent-cli.md").read_text(encoding="utf-8")
    for code in EXIT_CODES:
        assert f"| {code} |" in doc, code


# ---------------------------------------------------------------- input


ALPHABET = st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00")


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(s=st.text(ALPHABET, max_size=12), i=st.integers(-10**12, 10**12),
       f=st.floats(allow_nan=False, allow_infinity=False, width=64), b=st.booleans(),
       tags=st.lists(st.text(ALPHABET, max_size=5), max_size=3),
       # Integers within 64 bits: JSON numbers cross the Rust core as serde_json values, where a
       # larger one becomes a float (a known limit; found by this test).
       meta=st.dictionaries(st.text(string.ascii_letters, min_size=1, max_size=4),
                            st.integers(-2**63, 2**64 - 1), max_size=3))
def test_arguments_round_trip_through_flags_and_stdin(mod, capsys, monkeypatch, s, i, f, b, tags, meta):
    from webcortex.guard import strip_invisible

    want = {"s": s, "i": i, "f": f, "b": b, "tags": tags, "meta": meta}
    # 2.11: a result leaves every agent surface without invisible characters
    # (C0/C1 controls, bidi, zero-width), so the echo comes back cleaned.
    shown = {**want, "s": strip_invisible(s), "tags": [strip_invisible(t) for t in tags]}
    flags = [f"--s={s}", "--i", str(i), "--f", repr(f), "--b" if b else "--no-b",
             "--tags", json.dumps(tags), "--meta", json.dumps(meta)]
    code, doc = run(mod.app, capsys, "echo", *flags, scopes=None)
    assert code == 0, doc
    assert doc["result"] == shown
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(want)))
    code, doc = run(mod.app, capsys, "echo", "--input", "-", scopes=None)
    assert code == 0 and doc["result"] == shown


def test_flags_override_input_and_repeat_for_lists(mod, capsys, tmp_path):
    (tmp_path / "args.json").write_text('{"s": "file", "i": 1}', encoding="utf-8")
    code, doc = run(mod.app, capsys, "echo", "--input", "@args.json", "--i", "2", "--tags", "a", "--tags", "b",
                    scopes=None)
    assert doc["result"]["s"] == "file" and doc["result"]["i"] == 2 and doc["result"]["tags"] == ["a", "b"]
    code, doc = run(mod.app, capsys, "echo", "--input", '{"s": "inline"}', scopes=None)
    assert doc["result"]["s"] == "inline"
    code, doc = run(mod.app, capsys, "echo", "--S", "x", scopes=None)
    assert code == 2, "flags are case-sensitive"
    code, doc = run(mod.app, capsys, "echo", "--choice", "z", scopes=None)
    assert code == 0, "no enum declared: any string"


def test_stdin_is_read_only_for_an_explicit_dash(mod, capsys, monkeypatch):
    class Exploding(io.StringIO):
        def read(self, *a):
            raise AssertionError("stdin was read")

    monkeypatch.setattr(sys, "stdin", Exploding())
    code, doc = run(mod.app, capsys, "echo", "--s", "x", scopes=None)
    assert code == 0


# ---------------------------------------------------------------- dry-run, raw, reserved names, describe


def test_dry_run_never_calls_the_handler(mod, capsys):
    code, doc = run(mod.app, capsys, "delete_item", "--id", "1", "--dry-run")
    assert code == 0 and doc == {"ok": True, "dry_run": True, "command": "delete_item", "arguments": {"id": 1},
                                 "destructive": True, "would_run": True, "method": "DELETE", "path": "/items/1"}
    code, doc = run(mod.app, capsys, "delete_item", "--dry-run")
    assert code == 2 and doc["would_run"] is False and doc["refusal"]["code"] == "WC206"
    assert mod.CALLS["delete"] == 0


def test_raw_prints_the_result_alone(mod, capsys):
    assert mod.app.cli(["echo", "--s", "x", "--raw"], prog="x") == 0
    assert json.loads(capsys.readouterr().out)["s"] == "x"
    assert mod.app.cli(["edit", "--arg-text", "plain words", "--yes", "--raw"], prog="x") == 0
    assert capsys.readouterr().out == '{"text":"plain words"}\n'


def test_an_argument_named_like_a_global_flag_is_arg_name(mod, capsys):
    code, doc = run(mod.app, capsys, "describe", "edit")
    assert code == 0
    code, doc = run(mod.app, capsys, "edit", "--text", "t", "--yes", "--json")
    assert code == 2 and doc["error"]["code"] == "WC110", "--text is the CLI's own flag; t is left over"
    assert doc["error"]["message"] == "unexpected argument 't'"
    from webcortex.agentcli import _flag

    assert _flag("text") == "--arg-text" and _flag("title") == "--title"


def test_a_reserved_name_is_reachable_through_call(mod, capsys):
    code, doc = run(mod.app, capsys, "call", "list")
    assert code == 0 and doc["result"] == {"listed": True}
    code, doc = run(mod.app, capsys, "list")
    assert code == 0 and isinstance(doc["result"], list), "bare `list` is the built-in"


def test_describe_schema_manifest(mod, capsys):
    code, doc = run(mod.app, capsys, "describe", "echo")
    assert doc["result"]["examples"] == ["clitest echo --arg-text hi"], "text is a CLI flag name"
    assert doc["result"]["needs_yes"] is False
    _, doc = run(mod.app, capsys, "describe", "edit")
    assert doc["result"]["needs_yes"] is True and doc["result"]["destructive"] is None
    _, doc = run(mod.app, capsys, "schema", "echo")
    assert doc["result"]["input"]["properties"]["i"]["type"] == "integer"
    code, doc = run(mod.app, capsys, "manifest")
    assert doc["ok"] is True, "every built-in is wrapped in the envelope"
    m = doc["result"]
    assert m["manifest"] == 1 and m["framework"]["name"] == "webcortex"
    assert m["exit_codes"]["5"].startswith("confirmation")
    by = {c["name"]: c for c in m["commands"]}
    assert by["list"]["reserved_name"] is True and by["purge"]["approval"] == "required"
    assert m["mcp"]["stdio"] == ["clitest", "mcp", "serve", "--stdio"]
    assert KEY not in json.dumps(doc)


def test_text_mode_and_version(mod, capsys):
    assert mod.app.cli(["echo", "--s", "hello", "--text"], prog="x") == 0
    out = capsys.readouterr().out
    assert '"s": "hello"' in out and not out.startswith('{"ok"')
    assert mod.app.cli(["--version"], prog="x") == 0
    assert json.loads(capsys.readouterr().out)["result"]["name"] == "clitest"


# ---------------------------------------------------------------- agents-md, pipes, parity


def test_agents_md_write_is_idempotent_and_touches_only_its_block(mod, capsys, tmp_path):
    path = tmp_path / "AGENTS.md"
    path.write_text("# My project\n\nKeep this.\n", encoding="utf-8")
    assert mod.app.cli(["agents-md", "--write"], prog="clitest") == 0
    capsys.readouterr()
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# My project\n\nKeep this.\n") and MARK_START in text and MARK_END in text
    assert "`delete_item`" in text and "needs `--yes`" in text and "approval-gated" in text
    path.write_text(text + "\nAfter the block.\n", encoding="utf-8", newline="\n")
    before = path.read_text(encoding="utf-8")
    assert mod.app.cli(["agents-md", "--write"], prog="clitest") == 0
    changed = json.loads(capsys.readouterr().out)["result"]["changed"]
    after = path.read_text(encoding="utf-8")
    if changed or after != before:
        import difflib
        diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True)))
        raise AssertionError(f"agents-md --write was not idempotent (changed={changed}):\n{diff}\n"
                             f"raw tail: {path.read_bytes()[-120:]!r}")
    assert KEY not in before


def test_a_closed_pipe_exits_quietly(tmp_path):
    (tmp_path / "api.py").write_text(SOURCE, encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "webcortex.cli", "cli", "api.py", "list"], cwd=tmp_path,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    proc.stdout.read(1)
    proc.stdout.close()
    proc.wait(timeout=60)
    assert b"Traceback" not in proc.stderr.read()
    assert proc.returncode in (0, 1)


SCRIPT = [
    ["echo", "--s", "x", "--i", "3"],
    ["get_item", "--id", "1"],
    ["get_item", "--id", "9"],
    ["delete_item", "--id", "1"],
    ["delete_item", "--id", "1", "--dry-run"],
    ["purge", "--yes"],
    ["boom"],
    ["echo", "--nope", "1"],
    ["nope"],
]


def _strip(doc):
    if isinstance(doc, dict):
        return {k: _strip(v) for k, v in doc.items() if k not in ("trace_id", "hint", "rpc_code")}
    return doc


def test_in_process_and_url_give_the_same_output_and_exit_codes(mod, capsys, tmp_path, monkeypatch):
    local = [run(mod.app, capsys, *argv, scopes=None if argv[0] == "nope" else "notes:read,notes:write,notes:purge")
             for argv in SCRIPT]
    with serve(SOURCE, tmp_path, env={"CLI_KEY": KEY}) as base:
        monkeypatch.setenv("WEBCORTEX_API_KEY", KEY)
        remote = [run(mod.app, capsys, *argv, "--url", base, scopes=None) for argv in SCRIPT]
    for argv, (lc, ld), (rc, rd) in zip(SCRIPT, local, remote):
        assert lc == rc, (argv, ld, rd)
        assert _strip(ld) == _strip(rd), argv


def test_webcortex_cli_needs_no_code(tmp_path):
    (tmp_path / "api.py").write_text(SOURCE, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("WEBCORTEX_")}
    proc = subprocess.run([sys.executable, "-m", "webcortex.cli", "cli", "echo", "--s", "y"], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60, env=env)
    assert proc.returncode == 0 and json.loads(proc.stdout)["result"]["s"] == "y"
    proc = subprocess.run([sys.executable, "-m", "webcortex.cli", "agents-md", "api.py"], cwd=tmp_path,
                          capture_output=True, text=True, timeout=60, env=env)
    assert proc.returncode == 0 and MARK_START in proc.stdout
    assert "webcortex mcp serve" in proc.stdout


# ----------------------------------------------------------------------
# Tier 0 (2.11.0, before release)
# ----------------------------------------------------------------------

LEAK_TOKEN = "sk-fake-0123456789abcdef"
LEAKY = '''
import os
from webcortex import WebCortex
app = WebCortex("leaky", description="leaky")

@app.tool(read_only=True)
def leak() -> dict:
    """Fails the way a client library does: with the credential in the message."""
    t = os.environ["ACME_API_TOKEN"]
    raise RuntimeError(f"401 from https://api.acme.test/v1?api_key={t}&x=1 Authorization: Bearer {t} "
                       f"via https://user:{t}@proxy.example/ token={t}")

@app.tool(read_only=True)
def ping() -> str:
    """Ping."""
    return "pong"

if __name__ == "__main__":
    raise SystemExit(app.cli())
'''


def test_mcp_serve_http_is_never_served_as_stdio(tmp_path):
    """`<prog> mcp serve --http` used to drop the flag and serve stdio. Since W4 it serves HTTP;
    without a token (or --no-token) it refuses (WC730), and an unknown flag is WC110."""
    (tmp_path / "leaky.py").write_text(LEAKY, encoding="utf-8")
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    for flags, code, status in ((["--http"], "WC730", 8), (["--http", "--port", "1"], "WC730", 8),
                                (["--bogus"], "WC110", 2), (["--stdio", "--http"], "WC110", 2)):
        r = subprocess.run([sys.executable, "leaky.py", "mcp", "serve", *flags], cwd=tmp_path, capture_output=True,
                           text=True, input=json.dumps(init) + "\n", timeout=60)
        assert r.returncode == status and code in r.stdout + r.stderr, (flags, r.stdout, r.stderr)
        assert '"jsonrpc"' not in r.stdout and "over stdio" not in r.stderr, flags
    r = subprocess.run([sys.executable, "leaky.py", "mcp", "serve", "--stdio"], cwd=tmp_path, capture_output=True,
                       text=True, input=json.dumps(init) + "\n", timeout=60)
    assert r.returncode == 0 and json.loads(r.stdout.splitlines()[0])["result"]["serverInfo"]["name"] == "leaky"


def test_unhandled_exception_is_logged_redacted_and_typed(tmp_path):
    """The traceback of an unhandled exception goes to stderr without the
    credential a client library put in its message; the caller's WC002 stays
    opaque but names the exception class."""
    (tmp_path / "leaky.py").write_text(LEAKY, encoding="utf-8")
    env = {**os.environ, "ACME_API_TOKEN": LEAK_TOKEN, "WEBCORTEX_LOG": "warn"}
    env.pop("WEBCORTEX_DEBUG_ERRORS", None)
    r = subprocess.run([sys.executable, "leaky.py", "leak"], cwd=tmp_path, env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 1
    err = json.loads(r.stdout)["error"]
    assert err["code"] == "WC002" and err["message"] == "internal error" and err["type"] == "RuntimeError"
    assert "RuntimeError: 401 from" in r.stderr, "the traceback is still logged"
    assert LEAK_TOKEN not in r.stdout + r.stderr
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "leak", "arguments": {}}}]
    r = subprocess.run([sys.executable, "leaky.py", "mcp", "serve", "--stdio"], cwd=tmp_path, env=env,
                       input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, text=True, timeout=60)
    answers = {a.get("id"): a for a in map(json.loads, r.stdout.splitlines())}
    assert answers[2]["result"]["isError"] is True
    assert answers[2]["result"]["structuredContent"]["error"]["type"] == "RuntimeError"
    assert LEAK_TOKEN not in r.stdout + r.stderr and "unhandled handler exception" in r.stderr


def test_unhandled_exception_type_reaches_the_http_route(tmp_path):
    with serve(LEAKY, tmp_path, env={"ACME_API_TOKEN": LEAK_TOKEN}) as base:
        from mcp_helpers import post

        status, _, body = post(base, {}, path="/tools/leak")
    assert status == 500 and body["error"]["code"] == "WC002" and body["error"]["type"] == "RuntimeError"
    log = (tmp_path / "server.log").read_text()
    assert "unhandled handler exception" in log and LEAK_TOKEN not in log


@pytest.mark.parametrize("text, kept", [
    ("GET https://u:hunter2-secret@db.example/x", "https://u:***@db.example/x"),
    ("Authorization: Bearer abcdef123456", "Authorization: Bearer [redacted]"),
    ("headers={'authorization': 'Basic dXNlcjpwYXNz'}", "'authorization': 'Basic [redacted]'"),
    ("?api_key=SEKRET1&page=2", "?api_key=[redacted]&page=2"),
    ("token=abc.def.ghi rest", "token=[redacted] rest"),
    ("client_secret: 'zzz999'", "client_secret: '[redacted]'"),
    ("x-api-key: k-123456789", "x-api-key: [redacted]"),
    ("a plain message with no credential", "a plain message with no credential"),
])
def test_scrub_masks_credential_shapes(text, kept):
    from webcortex._bridge import _scrub as scrub  # the shared core's REDACTOR.scrub

    out = scrub(text)
    assert kept in out, out
    assert scrub(out) == out, "idempotent"


def test_scrub_is_linear_on_hostile_input():
    import time

    from webcortex._bridge import _scrub as scrub

    hostile = "://a:" * 200_000 + "token=" * 100_000 + "Bearer " * 100_000
    started = time.perf_counter()
    scrub(hostile)
    assert time.perf_counter() - started < 5.0
