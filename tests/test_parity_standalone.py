"""The standalone CLI transcript shared with Jongo (2.11; PLAN-shared 8.5).

The script Jongo runs against its `tool-server` starter runs here against WebCortex's, with the API
faked the same way, and each step's contract-level outcome is compared with the shared golden
(tests/data/parity/standalone_cli.json, byte-identical with Jongo's): the exit status, `ok`,
`untrusted`, and for an error what it means, its `capability` and whether it is `retryable`. The
envelopes' other keys are each framework's own (Jongo adds `explain`, WebCortex `status` and
`tool`) and are not compared; the code prefix (J/WC) is mapped to a meaning first."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from webcortex import cli

GOLDEN = Path(__file__).parent / "data" / "parity" / "standalone_cli.json"
MEANING = {"WC327": "confirmation_required", "WC706": "upstream_status", "WC707": "path_refused",
           "WC720": "not_found", "WC110": "usage", "WC314": "usage", "WC206": "usage"}

RUNNER = r'''
import json, os, sys
os.environ["ACME_TOOLS_API_TOKEN"] = "test-token-0123456789abcdef"
sys.path.insert(0, "src")
import io, contextlib
from webcortex.testing import FakeUpstream
from acme_tools_tools import server
issue = {"id": 7, "title": "Printer on fire", "state": "open"}
routes = {"GET /v1/issues/7": issue, "GET /v1/issues": [issue], "DELETE /v1/issues/7": (204, None),
          "GET /v1/issues/404": (404, {"error": "no"}), "GET /v1/issues/500": (500, {"error": "boom"}),
          "GET /v1/issues/429": (429, {"error": "slow down"}, {"Retry-After": "30"})}
out = []
server.token.reload()
with FakeUpstream(routes) as fake:
    server.api = server.api.replace(fake.url + "/v1", allow_private=True, allow_http=True)
    for argv in json.loads(sys.argv[1]):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = server.app.cli(argv, prog="acme-tools")
        text = buf.getvalue().strip()
        out.append({"argv": argv, "exit": code, "envelope": json.loads(text) if text else None})
print(json.dumps(out))
'''


def normalise(step: dict) -> dict:
    envelope = step["envelope"] or {}
    error = envelope.get("error") or {}
    code = error.get("code")
    return {"argv": step["argv"], "exit": step["exit"], "ok": envelope.get("ok"),
            "untrusted": envelope.get("untrusted", False),
            "error": {"meaning": MEANING.get(code, code and "other"), "capability": error.get("capability"),
                      "retryable": error.get("retryable")} if error else None}


@pytest.fixture(scope="module")
def transcript(tmp_path_factory):
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    root = tmp_path_factory.mktemp("parity")
    cwd = os.getcwd()
    os.chdir(root)
    try:
        assert cli.main(["new", "acme-tools", "-t", "tool-server"]) == 0
    finally:
        os.chdir(cwd)
    home = root / "home"
    (home / "acme-tools-notes").mkdir(parents=True)
    (home / "acme-tools-notes" / "standup.md").write_text("ship it", encoding="utf-8")
    env = {**os.environ, "HOME": str(home), "WEBCORTEX_LOG": "error", "WEBCORTEX_TESTING": "1"}
    env.pop("WEBCORTEX_AUDIT_LOG", None)
    done = subprocess.run([sys.executable, "-c", RUNNER, json.dumps([s["argv"] for s in golden])],
                          cwd=root / "acme-tools", capture_output=True, text=True, timeout=120, env=env)
    assert done.returncode == 0, done.stderr
    return [normalise(step) for step in json.loads(done.stdout)], golden


def test_the_transcript_matches_the_shared_golden(transcript):
    got, golden = transcript
    assert [s["argv"] for s in got] == [s["argv"] for s in golden]
    for mine, theirs in zip(got, golden):
        want = {k: theirs[k] for k in ("argv", "exit", "ok", "untrusted", "error")}
        assert mine == want, mine["argv"]
