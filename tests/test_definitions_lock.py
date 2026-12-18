"""The definitions digest and lock (2.11, standalone W12; contract 10.7): agent-defs-v1 over what
an unscoped local caller sees in the 2025-06-18 shape, the same algorithm as Jongo's (the shared
digest vectors fix it); `manifest` publishes it; a changed docstring changes exactly one tool hash."""
from __future__ import annotations

import json

from webcortex import ToolServer
from webcortex.standalone import digest, lock_document, verify


def make(doc: str = "One issue by id."):
    app = ToolServer("locked", instructions="Tracker tools.")

    @app.tool(read_only=True)
    def get_issue(issue_id: int) -> dict:
        return {"id": issue_id}

    get_issue.__doc__ = doc
    app._routes[-1]["description"] = doc
    app._routes[-1]["summary"] = doc

    @app.tool(read_only=True)
    def list_issues() -> list:
        """All issues."""
        return []

    @app.mcp_resource("locked://about")
    def about() -> str:
        """About."""
        return "x"

    @app.mcp_prompt()
    def triage(issue: str) -> str:
        """Triage one issue."""
        return issue

    return app


def test_a_changed_description_changes_exactly_one_tool_hash():
    a, b = digest(make()), digest(make("One issue, by its id."))
    assert a["algorithm"] == "agent-defs-v1" and a["sha256"] != b["sha256"]
    assert [n for n in a["tools"] if a["tools"][n] != b["tools"][n]] == ["get_issue"]
    assert a["resources"] == b["resources"] and a["prompts"] == b["prompts"]
    assert digest(make()) == a, "deterministic"


def test_the_manifest_publishes_the_digest(capsys):
    app = make()
    assert app.cli(["manifest"], prog="locked") == 0
    m = json.loads(capsys.readouterr().out)["result"]
    assert m["definitions"] == {"sha256": digest(app)["sha256"], "algorithm": "agent-defs-v1"}


def test_verify_names_what_changed(tmp_path):
    lock = tmp_path / "tools.lock"
    lock.write_text(json.dumps(lock_document(make())), encoding="utf-8")
    assert verify(make(), lock)["ok"] is True
    report = verify(make("Changed."), lock)
    assert report["ok"] is False and report["changed"]["tools"] == ["get_issue"]
