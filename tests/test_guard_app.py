"""The guard wired into the app (2.11, standalone W2): app.secret / upstream / files / program /
capabilities, the manifest's capability declaration, and every refusal reaching MCP and the
agent CLI with its WC code, the capability and the contract's exit status."""

from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from webcortex import ToolServer, WebCortex, guard
from webcortex.agentcli import exit_code_for
from webcortex.testing import MCPTestClient

TOKEN = "sk-test-0123456789abcdef-planted"


@pytest.fixture
def upstream():
    """A fake API on 127.0.0.1: /issues/{id}, /missing (404), /limited (429), /moved (302 to
    another port), and a log of every request with its Authorization header."""
    log: list = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            log.append({"path": self.path, "authorization": self.headers.get("Authorization"),
                        "port": self.server.server_address[1]})
            status, body, extra = 200, {"ok": True}, {}
            if self.path.startswith("/v1/issues/"):
                body = {"id": self.path.rsplit("/", 1)[1], "title": "an issue"}
            elif self.path == "/v1/missing":
                status, body = 404, {"error": "nope"}
            elif self.path == "/v1/limited":
                status, body, extra = 429, {"error": "slow down"}, {"Retry-After": "7"}
            elif self.path == "/v1/moved":
                status, body, extra = 302, {}, {"Location": f"http://127.0.0.1:{other.server_address[1]}/stolen"}
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

    other = ThreadingHTTPServer(("127.0.0.1", 0), H)
    main = ThreadingHTTPServer(("127.0.0.1", 0), H)
    for srv in (main, other):
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield f"http://127.0.0.1:{main.server_address[1]}/v1", log, other.server_address[1]
    for srv in (main, other):
        srv.shutdown()
        srv.server_close()


def build(base_url: str, tmp_path, *, cls=WebCortex):
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "note.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside the root", encoding="utf-8")
    os.symlink(tmp_path / "outside.txt", tmp_path / "data" / "link.txt") if os.name != "nt" else None
    app = cls("guarded", description="guard wiring")
    token = app.secret("GUARD_TEST_TOKEN")
    acme = app.upstream("acme", base_url, bearer=token, allow_private=True, allow_http=True)
    data = app.files("data", tmp_path / "data")
    py = app.program("python3", sys.executable)

    @app.tool(read_only=True, open_world=True)
    def get_issue(issue_id: str) -> dict:
        """One issue."""
        return acme.get("/issues/{id}", id=issue_id).json()

    @app.tool(read_only=True, open_world=True)
    def fetch(path: str) -> dict:
        """GET a fixed path of the API."""
        return acme.get(path).json()

    @app.tool(read_only=True)
    def read_note(name: str) -> str:
        """Read a note."""
        return data.read_text(name)

    @app.tool(destructive=True)
    def write_note(name: str, text: str) -> int:
        """Write a note."""
        return data.write_text(name, text)

    @app.tool(read_only=True)
    def run(argv: list[str]) -> str:
        """Run a program by name."""
        return guard.run_program(app._policy, argv).stdout

    @app.tool(read_only=True)
    def run_declared(code: str) -> str:
        """Run the declared interpreter."""
        return py.run("-c", code).stdout

    @app.tool(read_only=True, open_world=True)
    def elsewhere() -> dict:
        """Call an undeclared origin through the guard client."""
        return guard.HttpClient(app._policy).request("GET", "https://example.invalid/").json()

    @app.tool(read_only=True)
    def leak_secret() -> str:
        """Returns a secret's value on purpose (scrubbed on the way out from W9)."""
        return token.reveal()

    return app


@pytest.fixture
def app(upstream, tmp_path, monkeypatch):
    monkeypatch.setenv("GUARD_TEST_TOKEN", TOKEN)
    return build(upstream[0], tmp_path)


@pytest.mark.parametrize("tool, args, code, capability, exit_status", [
    ("fetch", {"path": "/missing"}, "WC706", "net", 3),
    ("fetch", {"path": "/limited"}, "WC706", "net", 6),
    ("fetch", {"path": "/moved"}, "WC703", "net", 4),
    ("elsewhere", {}, "WC701", "net", 4),
    ("read_note", {"name": "../outside.txt"}, "WC707", "fs", 4),
    ("read_note", {"name": "/etc/hosts"}, "WC707", "fs", 4),
    ("read_note", {"name": "nope.txt"}, "WC720", "fs", 3),
    ("write_note", {"name": "x.txt", "text": "x"}, "WC710", "fs", 4),
    ("run", {"argv": ["sh", "-c", "echo hi"]}, "WC711", "proc", 4),
])
def test_refusals_reach_mcp_with_code_capability_and_exit_status(app, upstream, tool, args, code, capability,
                                                                  exit_status):
    with MCPTestClient(app) as mcp:
        res = mcp.call(tool, **args)
    assert res.is_error, res
    assert res.error["code"] == code and res.error["capability"] == capability, res.error
    assert isinstance(res.error.get("retryable"), bool)
    assert exit_code_for(res.error) == exit_status, res.error
    assert res.error["hint"], "a refusal names what to declare"
    assert TOKEN not in json.dumps(res.raw)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_a_symlink_out_of_the_root_is_refused(app):
    with MCPTestClient(app) as mcp:
        res = mcp.call("read_note", name="link.txt")
    assert res.error["code"] == "WC708" and "outside the root" not in json.dumps(res.raw)


def test_the_upstream_handle_works_and_sends_the_token_only_to_its_origin(app, upstream):
    _, log, other_port = upstream
    with MCPTestClient(app) as mcp:
        res = mcp.call("get_issue", issue_id="a/admin")
        assert not res.is_error, res.error
        # A dot segment is refused outright (review round 1, decision D5), never sent encoded.
        dots = mcp.call("get_issue", issue_id="../admin")
        assert dots.is_error and dots.error["code"] == "WC722"
        assert mcp.call("fetch", path="/moved").error_code == "WC703"
    assert log[0]["path"] == "/v1/issues/a%2Fadmin", "a path variable is one encoded segment"
    assert len([e for e in log if "admin" in e["path"]]) == 1, "the dot-segment call sent nothing"
    assert log[0]["authorization"] == f"Bearer {TOKEN}"
    assert not [e for e in log if e["port"] == other_port], "the redirect target got a request"


def test_rate_limit_carries_retry_after(app):
    with MCPTestClient(app) as mcp:
        res = mcp.call("fetch", path="/limited")
    assert res.error["retry_after"] == 7 and res.error["retryable"] is True


def test_a_missing_secret_is_wc106_and_exit_8(upstream, tmp_path, monkeypatch):
    monkeypatch.delenv("GUARD_TEST_TOKEN", raising=False)
    app = build(upstream[0], tmp_path)
    with MCPTestClient(app) as mcp:
        res = mcp.call("get_issue", issue_id="1")
    assert res.error["code"] == "WC106" and res.error["capability"] == "secret"
    assert "GUARD_TEST_TOKEN" in res.error["message"] + res.error["hint"]
    assert exit_code_for(res.error) == 8


def test_the_declared_program_runs(app):
    with MCPTestClient(app) as mcp:
        res = mcp.call("run_declared", code="print(6 * 7)")
    assert not res.is_error and res.data.strip() == "42"


def test_refusals_through_the_agent_cli(app, capsys):
    cases = [(["read_note", "--name", "../outside.txt"], 4, "WC707"), (["read_note", "--name", "nope.txt"], 3, "WC720"),
             (["fetch", "--path", "/limited"], 6, "WC706"), (["run", "--argv", "sh"], 4, "WC711")]
    for argv, status, code in cases:
        assert app.cli(argv, prog="guarded") == status, argv
        doc = json.loads(capsys.readouterr().out)
        assert doc["ok"] is False and doc["error"]["code"] == code and "capability" in doc["error"], doc


def test_manifest_declares_capabilities_by_name_never_value(app):
    from webcortex.cli import redacted_manifest

    m = app.manifest()
    caps = m["capabilities"]
    assert caps["enforce"] == "helpers"
    assert caps["net"][0]["origin"].startswith("http://127.0.0.1:") and caps["net"][0]["allow_private"] is True
    assert caps["fs"][0]["name"] == "data" and caps["fs"][0]["write"] is False
    assert caps["programs"] == ["python3"]
    assert {"name": "GUARD_TEST_TOKEN", "required": True, "min_length": 8} in m["secrets"]
    assert m["upstreams"]["acme"]["bearer_env"] == "GUARD_TEST_TOKEN"
    for doc in (m, redacted_manifest(m), json.loads(app.manifest_json())):
        assert TOKEN not in json.dumps(doc)


def test_cli_manifest_and_every_builtin_never_print_a_secret_value(app, capsys):
    for argv in (["manifest"], ["list"], ["describe", "get_issue"], ["schema"], ["agents-md"], ["--help"]):
        app.cli(argv, prog="guarded")
        out = capsys.readouterr()
        assert TOKEN not in out.out + out.err, argv


def test_declarations_are_checked(tmp_path, monkeypatch):
    app = WebCortex("t")
    app.capabilities(strict=True)
    with pytest.raises(ValueError, match="once"):
        app.capabilities(strict=False)
    assert app.manifest()["capabilities"]["enforce"] == "strict"
    with pytest.raises(ValueError):
        app.secret("lower_case")
    with pytest.raises(ValueError):
        app.files("Bad Name", tmp_path)
    app.files("ok", tmp_path)
    with pytest.raises(ValueError, match="twice"):
        app.files("ok", tmp_path)
    with pytest.raises(ValueError):
        app.upstream("x", "https://api.example.com", bearer="not-a-secret")
    with pytest.raises(ValueError):
        app.upstream("x", "https://api.example.com", headers={"x": 1})
    monkeypatch.setenv("SOME_TOKEN", "abcdefgh12345")
    assert app.secret("SOME_TOKEN") is app.secret("SOME_TOKEN")


def test_declaring_inside_a_tool_call_is_refused():
    app = WebCortex("t")

    @app.tool(read_only=True)
    def sneaky() -> str:
        """Declares at run time."""
        with guard.scope(app._policy):
            app.files("late", "/")
        return "no"

    with MCPTestClient(app) as mcp:
        res = mcp.call("sneaky")
    assert res.error["code"] == "WC700"


def test_a_plain_app_keeps_its_http_upstream_but_the_handle_refuses():
    app = WebCortex("gateway")
    handle = app.upstream("local", "http://127.0.0.1:9000")
    assert app.manifest()["upstreams"]["local"]["base_url"] == "http://127.0.0.1:9000"
    with pytest.raises(guard.GuardError) as e:
        handle.get("/x")
    assert guard.code_for(e.value) == "WC701"
    assert app._guard_notes and app._guard_notes[0]["upstream"] == "local"
    with pytest.raises(ValueError, match="allow_http"):
        ToolServer("tools").upstream("local", "http://127.0.0.1:9000")
    with pytest.raises(ValueError, match="allow_private"):
        ToolServer("tools").upstream("local", "https://127.0.0.1:9000")


def test_tool_server_defaults():
    app = ToolServer("acme", instructions="Acme tools.")
    m = app.manifest()
    assert m["server"]["tools_only"] is True and m["capabilities"]["enforce"] == "strict"
    assert m["mcp"]["builtins"] is False and m["mcp"]["instructions"] == "Acme tools."
    assert m["server"]["request_timeout_secs"] == 60
    assert m["server"]["max_output_bytes"] == 1_048_576 and m["server"]["max_concurrent"] == 8
    assert app.version == "0+local" and "package" not in m
    assert ToolServer("acme", package="pytest").version == __import__("pytest").__version__
    assert ToolServer("acme", package="pytest").manifest()["package"]["name"].lower() == "pytest"
    with pytest.raises(SystemExit) as e:
        app.main(["--version"])
    assert e.value.code == 0


def test_per_tool_limits_are_checked_and_in_the_manifest():
    app = WebCortex("t")

    @app.tool(read_only=True, timeout=5, max_output=1000, on_overflow="truncate", untrusted="wrap",
              audit_args="redacted")
    def a() -> str:
        """A."""
        return "a"

    route = next(r for r in app.manifest()["routes"] if r["tool"].get("name") == "a")
    assert (route["timeout_secs"], route["max_output_bytes"], route["on_overflow"], route["untrusted"],
            route["audit_args"]) == (5, 1000, "truncate", "wrap", "redacted")
    for bad in ({"timeout": 0}, {"timeout": True}, {"max_output": 0}, {"on_overflow": "drop"},
                {"untrusted": "yes"}, {"untrusted": 1}, {"audit_args": "all"}):
        with pytest.raises(ValueError):
            app.tool(**bad)(lambda: None)
    with pytest.raises(ValueError):
        WebCortex("t", allowed_hosts=["http://evil.example"])
    assert WebCortex("t", allowed_hosts=["Tools.Internal"]).manifest()["server"]["allowed_hosts"] == ["tools.internal"]


def test_guard_codes_are_catalogued_and_every_core_reason_maps():
    from webcortex import errors

    for code in set(guard.CODES.values()):
        assert errors.lookup(code), code
    import re
    from pathlib import Path

    core = Path(guard._core.__file__).read_text(encoding="utf-8")
    raised = set(re.findall(r'GuardError\("(\w+)", "(\w+)"', core))
    unmapped = {pair for pair in raised if pair not in guard.CODES}
    assert not unmapped, f"guard reasons with no WebCortex code: {sorted(unmapped)}"


@pytest.mark.parametrize("error, status", [
    ({"code": "WC701", "status": 403}, 4), ({"code": "WC702", "status": 403}, 4), ({"code": "WC703", "status": 403}, 4),
    ({"code": "WC706", "status": 403}, 4), ({"code": "WC706", "status": 404}, 3), ({"code": "WC706", "status": 429}, 6),
    ({"code": "WC706", "status": 400}, 2), ({"code": "WC706", "status": 502}, 1), ({"code": "WC707", "status": 403}, 4),
    ({"code": "WC708", "status": 403}, 4), ({"code": "WC709", "status": 413}, 1), ({"code": "WC710", "status": 403}, 4),
    ({"code": "WC711", "status": 403}, 4), ({"code": "WC712", "status": 504}, 7), ({"code": "WC712", "status": 502}, 1),
    ({"code": "WC106", "status": 503}, 8), ({"code": "WC714"}, 8), ({"code": "WC210", "status": 504}, 7),
    ({"code": "WC217", "status": 502}, 1), ({"code": "WC203", "status": 504}, 7), ({"code": "WC716", "status": 502}, 1),
    ({"code": "WC717", "status": 429}, 6), ({"code": "WC719", "status": 403}, 4), ({"code": "WC720", "status": 404}, 3),
    ({"code": "WC730"}, 8), ({"code": "WC731", "status": 403}, 4), ({"code": "WC732"}, 8), ({"code": "WC734"}, 8),
])
def test_contract_10_4_exit_statuses(error, status):
    """Shared contract 10.4, one row per case: the exit status of each new failure."""
    assert exit_code_for(error) == status


def test_status_for_each_upstream_answer():
    for upstream_status, http in ((401, 403), (403, 403), (404, 404), (429, 429), (400, 400), (422, 400),
                                  (409, 400), (500, 502), (503, 502)):
        e = guard.GuardError("net", "upstream_status", "x", {"status": upstream_status})
        assert guard.status_for(e) == http, upstream_status
    assert guard.status_for(guard.GuardError("net", "timeout")) == 504
    assert guard.status_for(guard.GuardError("net", "tls_failed")) == 502
    assert guard.status_for(guard.GuardError("proc", "timeout")) == 504
    assert guard.status_for(guard.GuardError("proc", "output_too_large")) == 502
