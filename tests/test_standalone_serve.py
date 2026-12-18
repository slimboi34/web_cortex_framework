"""`<prog> mcp serve` from a package's own console script (2.11, standalone W4; contract 10.2).

The package is "installed" into a throwaway venv (site-packages holds it and its dist-info; a .pth
points at this WebCortex build) and run through its console script, from another directory."""
from __future__ import annotations

import json
import os
import stat

import pytest

from standalone_helpers import INIT, call, env, free_port, http_server, make_package, raw, stdio

TOKEN = "acme-token-0123456789abcdef"
MCP_TOKEN = "mcp-client-token-0123456789abcdef"


@pytest.fixture(scope="module")
def pkg(tmp_path_factory):
    root = tmp_path_factory.mktemp("acme-pkg")
    out = make_package(root)
    (root / "work").mkdir()
    out["work"] = root / "work"
    return out


def test_stdio_is_the_default_and_the_server_has_its_packages_identity(pkg):
    code, answers, lines, err = stdio([pkg["acme"], "mcp", "serve"], [INIT, call("read_note", {"name": "hello.md"})],
                                      cwd=pkg["work"], environ=env(ACME_API_TOKEN=TOKEN))
    assert code == 0, err
    assert answers[1]["result"]["serverInfo"] == {"name": "acme", "version": "1.2.0"}
    assert answers[2]["result"]["structuredContent"]["text"] == "hello from the notes root"
    assert "webcortex_status" not in json.dumps(answers), "no built-in tools on a tool server"


def test_a_required_secret_missing_refuses_to_start_on_stderr(pkg):
    code, answers, lines, err = stdio([pkg["acme"], "mcp", "serve", "--stdio"], [INIT], cwd=pkg["work"], environ=env())
    assert code == 8 and lines == [] and "WC106" in err and "ACME_API_TOKEN" in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_env_file_must_be_private_and_then_supplies_the_secret(pkg, tmp_path):
    env_file = tmp_path / "acme.env"
    env_file.write_text(f"# acme\nexport ACME_API_TOKEN='{TOKEN}'\n", encoding="utf-8")
    env_file.chmod(0o644)
    code, _, lines, err = stdio([pkg["acme"], "mcp", "serve", "--env-file", env_file], [INIT], cwd=pkg["work"],
                                environ=env())
    assert code == 8 and lines == [] and "WC714" in err and "chmod 600" in err
    env_file.chmod(0o600)
    code, answers, _, err = stdio([pkg["acme"], "mcp", "serve", "--env-file", env_file], [INIT, call("token_length")],
                                  cwd=pkg["work"], environ=env())
    assert code == 0, err
    assert answers[2]["result"]["structuredContent"] == {"result": len(TOKEN)}  # wrapped in 2025-06-18
    assert TOKEN not in json.dumps(answers)


def test_read_only_and_tools_offer_fewer_tools_everywhere(pkg):
    lst = {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}
    code, answers, _, err = stdio([pkg["acme"], "mcp", "serve", "--read-only"], [INIT, lst, call("purge", {}, rid=4)],
                                  cwd=pkg["work"], environ=env(ACME_API_TOKEN=TOKEN))
    assert code == 0, err
    assert sorted(t["name"] for t in answers[3]["result"]["tools"]) == ["read_note", "token_length"]
    assert answers[4]["error"]["data"]["code"] == "WC314", "a hidden tool is unknown, not callable"
    code, answers, _, _ = stdio([pkg["acme"], "mcp", "serve", "--tools", "read_note"], [INIT, lst],
                                cwd=pkg["work"], environ=env(ACME_API_TOKEN=TOKEN))
    assert [t["name"] for t in answers[3]["result"]["tools"]] == ["read_note"]
    code, _, _, err = stdio([pkg["acme"], "mcp", "serve", "--tools", "nope"], [INIT], cwd=pkg["work"],
                            environ=env(ACME_API_TOKEN=TOKEN))
    assert code == 2 and "WC110" in err


@pytest.mark.parametrize("flags, code", [
    (["--http"], "WC730"),                                       # no token, no --no-token
    (["--http", "--host", "0.0.0.0", "--no-token"], "WC730"),    # --no-token is loopback-only
    (["--http", "--host", "0.0.0.0"], "WC730"),
    (["--http", "--token-env", "UNSET_TOKEN_VAR"], "WC106"),
    (["--http", "--stdio"], "WC110"),
    (["--bogus"], "WC110"),
])
def test_http_refusals(pkg, flags, code):
    import subprocess

    r = subprocess.run([str(pkg["acme"]), "mcp", "serve", *flags], cwd=pkg["work"], env=env(ACME_API_TOKEN=TOKEN),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode in (2, 8), (r.returncode, r.stdout, r.stderr)
    assert code in r.stdout + r.stderr
    assert '"jsonrpc"' not in r.stdout, "it never fell back to stdio"


@pytest.fixture(scope="module")
def served(pkg):
    port = free_port()
    environ = env(ACME_API_TOKEN=TOKEN, ACME_MCP_TOKEN=MCP_TOKEN)
    with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--token-env", "ACME_MCP_TOKEN"],
                     cwd=pkg["work"], environ=environ, port=port) as proc:
        yield port, proc


CALL = json.dumps(call("read_note", {"name": "hello.md"})).encode()
JSON = [("Content-Type", "application/json"), ("Accept", "application/json")]


def test_http_needs_the_token_and_takes_it_as_a_bearer(served):
    port, _ = served
    host = [("Host", f"127.0.0.1:{port}")]
    status, body = raw(port, "POST", "/_webcortex/mcp", host + JSON, CALL)
    assert status == 401 and b"hello from" not in body
    status, body = raw(port, "POST", "/_webcortex/mcp", host + JSON + [("Authorization", "Bearer wrong-token-xx")], CALL)
    assert status == 401
    status, body = raw(port, "POST", "/_webcortex/mcp", host + JSON + [("Authorization", f"Bearer {MCP_TOKEN}")], CALL)
    assert status == 200 and b"hello from the notes root" in body
    status, body = raw(port, "POST", "/_webcortex/mcp", host + JSON + [("x-api-key", MCP_TOKEN)], CALL)
    assert status == 200


@pytest.mark.parametrize("headers, status", [
    ([("Host", "evil.example:PORT")], 403),
    ([("Host", "evil.example:PORT"), ("Origin", "http://evil.example:PORT")], 403),
    ([("Host", "127.0.0.1:PORT"), ("Origin", "http://evil.example:PORT")], 403),
    ([("Host", "127.0.0.1:PORT"), ("Origin", "null")], 403),
    ([("Host", "localhost:PORT")], 200),
])
def test_the_host_and_origin_matrix_even_with_the_token(served, headers, status):
    port, _ = served
    headers = [(k, v.replace("PORT", str(port))) for k, v in headers]
    got, body = raw(port, "POST", "/_webcortex/mcp", headers + JSON + [("Authorization", f"Bearer {MCP_TOKEN}")], CALL)
    assert got == status, body


@pytest.mark.parametrize("method, path", [("POST", "/tools/read_note"), ("GET", "/_webcortex/status"),
                                          ("GET", "/_webcortex/traces"), ("GET", "/")])
def test_http_serves_only_mcp(served, method, path):
    port, _ = served
    got, _ = raw(port, method, path, [("Host", f"127.0.0.1:{port}"), ("Authorization", f"Bearer {MCP_TOKEN}")] + JSON,
                 b'{"name": "hello.md"}' if method == "POST" else b"")
    assert got == 404


def test_no_token_on_loopback_serves_with_a_warning(pkg):
    port = free_port()
    with http_server([pkg["acme"], "mcp", "serve", "--http", "--port", str(port), "--no-token"], cwd=pkg["work"],
                     environ=env(ACME_API_TOKEN=TOKEN), port=port) as proc:
        status, body = raw(port, "POST", "/_webcortex/mcp", [("Host", f"localhost:{port}")] + JSON, CALL)
        assert status == 200 and b"hello from" in body
        assert raw(port, "POST", "/_webcortex/mcp", [("Host", "evil.example")] + JSON, CALL)[0] == 403
        proc.terminate()
        proc.wait(10)
        err = proc.log_path.read_text(encoding="utf-8")
    assert "WARNING" in err and "without a token" in err


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_audit_log_flag_writes_a_private_log(pkg, tmp_path):
    log = tmp_path / "audit.jsonl"
    code, _, _, err = stdio([pkg["acme"], "mcp", "serve", "--audit-log", log], [INIT, call("token_length")],
                            cwd=pkg["work"], environ=env(ACME_API_TOKEN=TOKEN))
    assert code == 0, err
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert record["surface"] == "mcp-stdio" and record["tool"] == "token_length" and record["outcome"] == "ok"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
