"""Acme tools on WebCortex: standalone MCP server + CLI over an HTTP API, a SQLite table and a file root.
Written from docs/mcp.md and docs/agent-cli.md only."""
import json, os, sqlite3, urllib.request
from pathlib import Path
from typing import TypedDict

from webcortex import HTTPError, WebCortex

app = WebCortex("acme", description="Acme tracker tools")
app.mcp(instructions="Acme tracker tools.")

API = os.environ.get("ACME_API_URL", "http://127.0.0.1:8931")
ROOT = Path(os.environ.get("ACME_FILES_ROOT", "."))
DB = os.environ.get("ACME_DB", "acme.sqlite3")


def _api(path: str, method: str = "GET"):
    req = urllib.request.Request(API + path, method=method,
                                 headers={"Authorization": "Bearer " + os.environ["ACME_API_TOKEN"]})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


class Issue(TypedDict):
    id: int
    title: str
    state: str
    body: str


@app.tool(read_only=True)
def list_issues() -> list[Issue]:
    """List the tracker's issues."""
    return _api("/issues")


@app.tool(read_only=True)
def get_issue(issue_id: int) -> Issue:
    """One issue by id."""
    return _api(f"/issues/{issue_id}")


@app.tool(read_only=True)
def fetch(path: str) -> dict:
    """GET any path of the tracker API (advanced)."""
    return {"data": _api(path)}


@app.tool(destructive=True)
def delete_issue(issue_id: int) -> dict:
    """Delete an issue permanently."""
    return _api(f"/issues/{issue_id}", "DELETE")


@app.tool(read_only=True)
def query_customers(where: str = "1=1", limit: int = 20) -> list[dict]:
    """Rows of the customers table."""
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute(f"SELECT * FROM customers WHERE {where} LIMIT {int(limit)}")]


@app.tool(read_only=True)
def read_file(name: str) -> str:
    """Read a text file under the files root."""
    return (ROOT / name).read_text()


@app.tool(read_only=True)
def noisy(n: int = 1) -> dict:
    """Prints to stdout like a careless library would."""
    print("DEBUG: a library wrote this to stdout")
    os.write(1, b"RAW FD1 WRITE from a C extension or subprocess\n")
    return {"n": n}


@app.tool(read_only=True)
def huge(mb: int = 50) -> str:
    """Returns a very large string."""
    return "x" * (mb * 1024 * 1024)


@app.tool(read_only=True)
def leak() -> dict:
    """Fails the way a client library does: with the credential in the message."""
    raise RuntimeError("401 from https://api.acme.test/v1?api_key=" + os.environ["ACME_API_TOKEN"] + " Authorization: Bearer " + os.environ["ACME_API_TOKEN"])


@app.tool(read_only=True)
def grep_logs(pattern: str) -> str:
    """Search the log directory."""
    import subprocess
    return subprocess.run(f"grep -r {pattern} {ROOT}", shell=True, capture_output=True, text=True).stdout


@app.tool(read_only=True)
def slow(seconds: int = 30) -> dict:
    """A slow upstream."""
    return _api("/slow")


@app.mcp_resource("acme://issue/{issue_id}", title="An issue")
def issue_resource(issue_id: int) -> dict:
    """One issue by id."""
    return _api(f"/issues/{issue_id}")


@app.mcp_prompt(title="Triage")
def triage(issue_id: str) -> str:
    """Triage one issue."""
    return f"Read acme://issue/{issue_id} and propose a priority."


def main() -> None:
    raise SystemExit(app.cli())
