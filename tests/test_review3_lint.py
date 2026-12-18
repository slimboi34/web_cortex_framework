"""Review round 3, the shared lint (ROUND3 H4).

The reviewer's repro (review/guard/r3_c_lint.py) found SQL passed by keyword (db.execute(sql=p))
and through an alias (run_sql = db.execute; run_sql(p)) unflagged, and helpers more than one
level deep (and name = lambda helpers) invisible. The fixture tests/data/lint/review3_evasions.py
is shared with WebCortex byte for byte. The lint says, in its output and the docs, that it is a
best-effort aid, not a proof.
"""
from __future__ import annotations

import re
import sys
import types
from pathlib import Path

import pytest

from webcortex.guard import _lint
from webcortex.guard._lint import NOTICE, lint

DATA = Path(__file__).parent / "data" / "lint"
FIXTURE = DATA / "review3_evasions.py"
CHECKED = ("sql_string", "path_taint")


def _expected(path: Path) -> dict:
    marker = re.compile(r"#\s*expect:\s*([\w, ]+)$")
    out: dict = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        found = marker.search(line)
        if found:
            for rule in found.group(1).split(","):
                out.setdefault(rule.strip(), set()).add(number)
    return out


@pytest.mark.parametrize("rule", CHECKED)
def test_the_fixture_is_flagged_exactly(rule):
    expected = _expected(FIXTURE).get(rule, set())
    found = {f["line"] for f in lint([FIXTURE]) if f["rule"] == rule and not f.get("allowed")}
    assert found == expected, f"{rule}: flagged {sorted(found)}, expected {sorted(expected)}"


def _lines(source: str, tmp_path, rule="sql_string") -> set:
    path = tmp_path / "srv.py"
    path.write_text(source, encoding="utf-8")
    return {f["line"] for f in lint([path]) if f["rule"] == rule}


def test_sql_by_keyword(tmp_path):
    source = "app = object()\n@app.tool\ndef t(name: str, db):\n    db.execute(sql=name)\n"
    assert _lines(source, tmp_path) == {4}


def test_sql_through_an_execute_alias(tmp_path):
    source = ("app = object()\n@app.tool\ndef t(name: str, db):\n    run_sql = db.execute\n    run_sql(name)\n"
              "    run_sql('SELECT ?', (name,))\n")
    assert _lines(source, tmp_path) == {5}


def test_a_read_only_connection_alias_stays_exempt(tmp_path):
    source = ("from webcortex.guard import sqlite_readonly\napp = object()\n@app.tool\ndef t(name: str):\n"
              "    con = sqlite_readonly(None, 'a.db')\n    q = con.execute\n    return q(name)\n")
    assert _lines(source, tmp_path) == set()


def test_helpers_more_than_one_level_deep(tmp_path):
    source = ("app = object()\nfirst = lambda p: open(p)\ndef inner(p):\n    return open(p)\n"
              "def outer(p):\n    return inner(p)\n@app.tool\ndef t(path: str):\n    outer(path)\n    first(path)\n")
    assert _lines(source, tmp_path, "path_taint") == {9, 10}


def test_a_recursive_helper_ends(tmp_path):
    source = ("app = object()\ndef a(p):\n    return b(p)\ndef b(p):\n    return a(p) or open(p)\n"
              "@app.tool\ndef t(path: str):\n    a(path)\n")
    assert _lines(source, tmp_path, "path_taint") == {8}


def test_the_lint_says_it_is_best_effort(tmp_path):
    """ROUND3 H4: the output and the docs say the lint is a best-effort aid, not a proof.
    (WebCortex's version: its own ToolServer, lint_app and guide.)"""
    assert "best-effort" in NOTICE and "not a proof" in NOTICE
    assert "not a proof" in (_lint.__doc__ or "")
    guide = (Path(__file__).parent.parent / "docs" / "tool-servers.md").read_text(encoding="utf-8")
    assert "best-effort aid, not a proof" in guide
    from webcortex import ToolServer
    from webcortex.lint import lint_app

    path = tmp_path / "review3_lint_app.py"
    path.write_text("from webcortex import ToolServer\napp = ToolServer('r3lint', version='1')\n"
                    "@app.tool(read_only=True)\ndef echo(word: str) -> str:\n    \"\"\"Echoes.\"\"\"\n    return word\n",
                    encoding="utf-8")
    sys.path.insert(0, str(tmp_path))
    try:
        import importlib

        module = importlib.import_module("review3_lint_app")
        report = lint_app(module.app)
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("review3_lint_app", None)
    assert report["note"] == NOTICE and report["files"]
    assert ToolServer is not None
