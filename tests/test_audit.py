"""The JSONL audit log (2.11, standalone W10; contract 10.6): one record per tool call, resource
read and prompt get on every agent surface, created 0600, never a value unless the tool says
audit_args="redacted" (then redacted), never a secret, refused calls recorded too."""
from __future__ import annotations

import json
import os
import stat

import pytest

from webcortex import ToolServer, guard
from webcortex.testing import MCPTestClient

TOKEN = "sk-audit-planted-0123456789"


def make(path):
    app = ToolServer("audited", audit=str(path))
    token = app.secret("AUDIT_TEST_TOKEN")

    @app.tool(read_only=True)
    def lookup(query: str, limit: int = 5) -> list:
        """Looks something up."""
        return [query] * limit

    @app.tool(read_only=True, audit_args="redacted")
    def noted(note: str) -> str:
        """Its argument values are written to the audit log, redacted."""
        return "ok"

    @app.tool(read_only=True, scopes=["admin:only"])
    def guarded() -> str:
        """Needs a scope."""
        return "no"

    @app.tool(destructive=True)
    def leaky() -> str:
        """Fails with the secret in its message."""
        raise guard.GuardError("net", "upstream_status", f"refused {token.reveal()}", {"status": 403})

    @app.mcp_resource("audited://doc")
    def doc() -> str:
        """A doc."""
        return "text"

    @app.mcp_prompt()
    def p(x: str) -> str:
        """A prompt."""
        return x

    return app


def records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_every_call_is_one_valid_record(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_TEST_TOKEN", TOKEN)
    log = tmp_path / "audit.jsonl"
    app = make(log)
    with MCPTestClient(app) as mcp:
        ok = mcp.call("lookup", query="invoice 42", limit=2)
        mcp.call("noted", note=f"call back {TOKEN} at 5")
        mcp.call("guarded")
        mcp.call("leaky")
        mcp.read("audited://doc")
        mcp.get_prompt("p", x="y")
    got = records(log)
    assert [r.get("tool") or r.get("resource") or r.get("prompt") for r in got] == \
        ["lookup", "noted", "guarded", "leaky", "audited://doc", "p"]
    for r in got:
        assert guard.validate_audit(r) == [], (r, guard.validate_audit(r))
        assert r["surface"] == "cli" and r["server"] == {"name": "audited", "version": "0+local"}
    lookup, noted, guarded, leaky = got[:4]
    assert lookup["outcome"] == "ok" and lookup["argument_keys"] == ["limit", "query"] and "arguments" not in lookup
    assert lookup["output_bytes"] > 0 and lookup["destructive"] is False
    assert len(lookup["arguments_sha256"]) == 64
    assert ok.raw["_meta"]["webcortex/audit_id"] == lookup["id"]
    assert noted["arguments"] == {"note": "call back [secret:AUDIT_TEST_TOKEN] at 5"}
    assert guarded["outcome"] == "refused" and guarded["code"] in ("WC601", "WC602")
    assert leaky["outcome"] == "refused" and leaky["code"] == "WC706" and leaky["capability"] == "net"
    assert leaky["destructive"] is True
    text = log.read_text(encoding="utf-8")
    assert TOKEN not in text and "invoice 42" not in text, "values are digested, never written"


def test_the_digest_matches_the_shared_canonical_form(tmp_path):
    import hashlib

    log = tmp_path / "a.jsonl"
    app = make(log)
    args = {"query": "é ü", "limit": 3}
    with MCPTestClient(app) as mcp:
        mcp.call("lookup", **args)
    assert records(log)[0]["arguments_sha256"] == hashlib.sha256(guard.canonical_json(args)).hexdigest()


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_the_log_is_created_0600_and_a_symlink_is_refused(tmp_path):
    log = tmp_path / "audit.jsonl"
    with MCPTestClient(make(log)) as mcp:
        mcp.call("lookup", query="x")
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    link = tmp_path / "link.jsonl"
    link.symlink_to(log)
    before = log.read_text(encoding="utf-8")
    with MCPTestClient(make(link)) as mcp:
        assert not mcp.call("lookup", query="y").is_error, "a failing sink never fails a call"
    assert log.read_text(encoding="utf-8") == before


def test_no_audit_path_no_records_and_no_id(tmp_path):
    app = ToolServer("quiet")

    @app.tool(read_only=True)
    def t() -> str:
        """T."""
        return "x"

    with MCPTestClient(app) as mcp:
        assert "webcortex/audit_id" not in mcp.call("t").raw.get("_meta", {})


def test_the_cli_envelope_names_the_audit_record(tmp_path, capsys):
    log = tmp_path / "audit.jsonl"
    app = make(log)
    assert app.cli(["lookup", "--query", "q"], prog="audited") == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["audit_id"] == records(log)[0]["id"]
