"""`doctor` for a tool server (2.11, standalone W5): secrets (never a value), roots, programs,
upstreams, strict mode, the audit log (WC754), the lock and the pin; the `<prog> doctor` built-in."""
from __future__ import annotations

import json
import os
import sys

import pytest

from webcortex import ToolServer, WebCortex
from webcortex.diagnostics import doctor

VALUE = "doctor-secret-value-0123456789"


def checks(app) -> dict:
    return {c["id"]: c for c in doctor(app)["checks"]}


def test_secrets_are_reported_never_shown(monkeypatch):
    monkeypatch.setenv("DOC_TOKEN", VALUE)
    monkeypatch.setenv("DOC_SHORT", "abc")
    monkeypatch.delenv("DOC_MISSING", raising=False)
    app = ToolServer("doc")
    app.secret("DOC_TOKEN")
    app.secret("DOC_SHORT")
    app.secret("DOC_MISSING")
    app.secret("DOC_OPTIONAL", required=False)
    report = doctor(app)
    by = {c["id"]: c for c in report["checks"]}
    assert by["secret:DOC_TOKEN"]["status"] == "ok"
    assert by["secret:DOC_SHORT"]["status"] == "fail" and "shorter" in by["secret:DOC_SHORT"]["message"]
    assert by["secret:DOC_MISSING"]["status"] == "fail" and by["secret:DOC_MISSING"]["code"] == "WC106"
    assert by["secret:DOC_OPTIONAL"]["status"] == "warn"
    assert report["ok"] is False
    assert VALUE not in json.dumps(report)


def test_roots_programs_upstreams_and_strict(tmp_path, monkeypatch):
    app = ToolServer("doc")
    app.files("data", tmp_path)
    app.files("gone", tmp_path / "missing")
    app.files("home", os.path.expanduser("~"))
    app.program("python3", sys.executable)
    app.upstream("local", "http://127.0.0.1:9", allow_http=True, allow_private=True)
    by = checks(app)
    assert by["files:data"]["status"] == "ok"
    assert by["files:gone"]["status"] == "fail" and by["files:gone"]["code"] == "WC107"
    assert by["files:home"]["status"] == "warn"
    assert by["program:python3"]["status"] == "ok"
    assert by["upstream:local"]["status"] == "warn" and "allow_http=True" in by["upstream:local"]["message"]
    assert by["strict"]["status"] == "ok"
    assert "security.rate_limit" not in by and by["security.auth"]["status"] == "ok"


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_an_audit_log_others_can_read_is_wc754(tmp_path):
    log = tmp_path / "audit.jsonl"
    log.write_text("", encoding="utf-8")
    log.chmod(0o644)
    by = checks(ToolServer("doc", audit=str(log)))
    assert by["audit"]["status"] == "warn" and by["audit"]["code"] == "WC754"
    log.chmod(0o600)
    assert checks(ToolServer("doc", audit=str(log)))["audit"]["status"] == "ok"


def test_strict_off_with_nothing_declared_is_wc753():
    app = ToolServer("doc")
    app.capabilities(strict=False)
    by = checks(app)
    assert by["strict"]["status"] == "warn" and by["strict"]["code"] == "WC753"


def test_a_plain_app_with_tools_and_no_auth_is_told_about_the_host_check():
    app = WebCortex("web")

    @app.tool(read_only=True)
    def t() -> str:
        """T."""
        return "x"

    by = checks(app)
    assert by["security.host"]["code"] == "WC754"
    assert "security.host" not in checks(WebCortex("web", allowed_hosts=["web.internal"]))


def test_the_doctor_built_in(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DOC_TOKEN", VALUE)
    app = ToolServer("doc")
    app.secret("DOC_TOKEN")
    assert app.cli(["doctor"], prog="doc") == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True and doc["result"]["ok"] is True and VALUE not in json.dumps(doc)
    monkeypatch.delenv("DOC_TOKEN")
    app2 = ToolServer("doc")
    app2.secret("DOC_TOKEN")
    assert app2.cli(["doctor"], prog="doc") == 1
