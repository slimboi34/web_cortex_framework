"""Strict mode (2.11, standalone W13; PLAN-shared D2): during a strict app's tool call, the
tripwire (a PEP 578 audit hook) refuses a connection, a program or a file write the app does not
declare, even when the code bypasses the guard helpers. It is a TRIPWIRE, NOT A SANDBOX: ctypes,
a C extension or a child process can step around it, and the docs say so."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from webcortex import ToolServer, WebCortex
from webcortex.testing import MCPTestClient


@pytest.fixture(scope="module")
def local_api():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def build(cls, port, tmp_path):
    app = cls("strict")
    if cls is WebCortex:
        app.capabilities(strict=False)
    api = app.upstream("api", f"http://127.0.0.1:{port}", allow_http=True, allow_private=True)
    out = app.files("out", tmp_path / "out", write=True, create=True)
    app.program("python3", sys.executable)

    @app.tool(read_only=True, open_world=True)
    def via_handle() -> dict:
        """The declared way."""
        return api.get("/x").json()

    @app.tool(read_only=True, open_world=True)
    def via_urllib() -> str:
        """Around the helper, to an origin nobody declared."""
        return urllib.request.urlopen(f"http://localhost:{port}/x", timeout=5).read().decode()

    @app.tool(read_only=True)
    def run_shell() -> str:
        """A program nobody declared."""
        return subprocess.run(["/bin/echo", "hi"], capture_output=True, text=True).stdout

    @app.tool(read_only=True)
    def run_declared() -> str:
        """The declared interpreter, around the helper."""
        return subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, text=True).stdout

    @app.tool(destructive=True)
    def write_outside(name: str) -> str:
        """A write outside every root."""
        with open(name, "w") as fh:
            fh.write("x")
        return "written"

    @app.tool(destructive=True)
    def write_inside() -> int:
        """A write inside the write root, with open()."""
        with open(os.path.join(out.path, "a.txt"), "w") as fh:
            return fh.write("x")

    @app.tool(read_only=True)
    def read_anything() -> int:
        """Reads are not the tripwire's business."""
        with open(__file__.replace(".pyc", ".py")) as fh:
            return len(fh.read(10))

    @app.tool(read_only=True)
    def swallow() -> str:
        """Catches the refusal and carries on."""
        try:
            socket.create_connection(("127.0.0.1", 9), timeout=1)
        except Exception:  # noqa: BLE001
            pass
        return "nothing happened"

    @app.tool(read_only=True)
    def in_a_thread() -> str:
        """A thread started in the call inherits its scope (review round 1, decision D7)."""
        result = {}

        def work():
            try:
                with open(os.devnull, "w"):
                    result["ok"] = True
            except Exception as e:  # noqa: BLE001
                result["error"] = type(e).__name__

        t = threading.Thread(target=work)
        t.start()
        t.join()
        return str(result)

    return app


@pytest.mark.parametrize("tool, args", [("via_urllib", {}), ("run_shell", {}), ("write_outside", {}), ("swallow", {})])
def test_strict_mode_refuses_what_the_server_does_not_declare(local_api, tmp_path, tool, args):
    # The process temp dir is allowed (libraries write there), so the target is in $HOME.
    outside = os.path.expanduser(f"~/.webcortex-tripwire-test-{os.getpid()}.txt")
    if tool == "write_outside":
        args = {"name": outside}
    try:
        with MCPTestClient(build(ToolServer, local_api, tmp_path)) as mcp:
            res = mcp.call(tool, **args)
        assert res.is_error and res.error["code"] == "WC719" and res.error["capability"] == "policy", res.error
        assert "not a sandbox" in res.error["message"]
        assert not os.path.exists(outside)
    finally:
        if os.path.exists(outside):
            os.remove(outside)


@pytest.mark.parametrize("tool", ["via_handle", "run_declared", "write_inside", "read_anything"])
def test_strict_mode_lets_declared_things_through(local_api, tmp_path, tool):
    with MCPTestClient(build(ToolServer, local_api, tmp_path)) as mcp:
        res = mcp.call(tool)
    assert not res.is_error, res.error


def test_a_thread_started_in_the_call_is_watched_too(local_api, tmp_path):
    """Through 2.11's first cut a thread escaped the call's scope; the shared core now copies
    the context into threads started inside a strict call (decision D7), so the thread's write
    to /dev/null (outside the write roots) is refused and fails the call even though the
    thread swallowed it."""
    with MCPTestClient(build(ToolServer, local_api, tmp_path)) as mcp:
        res = mcp.call("in_a_thread")
    assert res.is_error and res.error["code"] == "WC719", res.error


def test_a_plain_app_is_not_watched(local_api, tmp_path):
    with MCPTestClient(build(WebCortex, local_api, tmp_path)) as mcp:
        assert not mcp.call("via_urllib").is_error
        assert not mcp.call("run_shell").is_error


def test_outside_a_tool_call_nothing_is_refused(local_api, tmp_path):
    with MCPTestClient(build(ToolServer, local_api, tmp_path)):
        pass
    from webcortex.guard import _core

    assert _core.tripwire_installed()
    assert urllib.request.urlopen(f"http://127.0.0.1:{local_api}/x", timeout=5).status == 200
    assert subprocess.run(["/bin/echo", "ok"], capture_output=True).returncode == 0
