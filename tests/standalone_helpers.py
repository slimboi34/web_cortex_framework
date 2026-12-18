"""Helpers for the standalone tool-server tests (2.11): an "installed" package with its own
console script in a throwaway venv, and raw HTTP. Not a test module."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import webcortex

SERVER = '''
from typing import TypedDict
from webcortex import ToolServer

app = ToolServer("acme", instructions="Acme tracker tools.")
token = app.secret("ACME_API_TOKEN")
notes = app.files("notes", __NOTES__)


class Note(TypedDict):
    name: str
    text: str


@app.tool(read_only=True)
def read_note(name: str) -> Note:
    """Read a note from the notes folder."""
    return {"name": name, "text": notes.read_text(name)}


@app.tool(read_only=True)
def token_length() -> int:
    """How long the configured token is (never the token)."""
    return len(token.reveal())


@app.tool(destructive=True)
def purge(confirm: bool = False) -> str:
    """Delete everything (does nothing here)."""
    return "purged" if confirm else "not confirmed"


main = app.main
'''

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


def make_package(root: Path, *, version: str = "1.2.0", extra: str = "") -> dict:
    """``acme-tools`` installed into a venv under ``root``: its site-packages holds the package
    and a dist-info (version, console script ``acme``), plus a .pth to the WebCortex build."""
    notes = root / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "hello.md").write_text("hello from the notes root", encoding="utf-8")
    venv = root / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = Path(subprocess.run([str(py), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                               capture_output=True, text=True, check=True).stdout.strip())
    pkg = site / "acme_tools"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    source = SERVER.replace("__NOTES__", repr(str(notes)))
    if extra:  # more tools, declared before `main = app.main`
        source = source.replace("\nmain = app.main\n", "\n" + extra + "\n\nmain = app.main\n")
    (pkg / "server.py").write_text(source, encoding="utf-8")
    info = site / f"acme_tools-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: acme-tools\nVersion: {version}\n", encoding="utf-8")
    (info / "entry_points.txt").write_text("[console_scripts]\nacme = acme_tools.server:main\n", encoding="utf-8")
    (info / "top_level.txt").write_text("acme_tools\n", encoding="utf-8")
    (info / "RECORD").write_text("acme_tools/__init__.py,,\nacme_tools/server.py,,\n", encoding="utf-8")
    (site / "webcortex-dev.pth").write_text(str(Path(webcortex.__file__).parent.parent) + "\n", encoding="utf-8")
    bindir = py.parent
    script = bindir / "acme"
    script.write_text(f"#!{py}\nimport sys\nfrom acme_tools.server import main\nsys.exit(main())\n", encoding="utf-8")
    script.chmod(0o755)
    return {"root": root, "python": py, "acme": script, "site": site, "notes": notes, "bin": bindir}


def env(**extra: str) -> dict:
    out = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "WEBCORTEX_API_KEY",
                                                             "ACME_API_TOKEN", "WEBCORTEX_AUDIT_LOG")}
    out.update({"WEBCORTEX_LOG": "warn", **extra})
    return out


def stdio(argv: list, messages: list, *, cwd: Path, environ: dict, timeout: float = 60) -> tuple:
    """Run a stdio server over ``messages``: ``(returncode, {id: answer}, stdout lines, stderr)``."""
    r = subprocess.run([str(a) for a in argv], cwd=cwd, env=environ, capture_output=True, text=True,
                       input="".join(json.dumps(m) + "\n" for m in messages), timeout=timeout)
    lines = r.stdout.splitlines()
    answers = {}
    for line in lines:
        msg = json.loads(line)  # every stdout line is JSON-RPC
        answers[msg.get("id")] = msg
    return r.returncode, answers, lines, r.stderr


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def http_server(argv: list, *, cwd: Path, environ: dict, port: int):
    """Serve in the background; its stdout and stderr go to a file (``proc.log_path``) that tests
    can read. (A pipe nobody reads no longer stops a server: test_log_backpressure.py.)"""
    log_path = Path(cwd) / f"server-{port}.log"
    log = open(log_path, "w", encoding="utf-8")
    proc = subprocess.Popen([str(a) for a in argv], cwd=cwd, env=environ, stdout=log, stderr=subprocess.STDOUT,
                            text=True)
    proc.log_path = log_path
    deadline = time.time() + 40
    try:
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited {proc.returncode}: {log_path.read_text(encoding='utf-8')}")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    break
            except OSError:
                if time.time() > deadline:
                    raise RuntimeError("server never listened") from None
                time.sleep(0.1)
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def raw(port: int, method: str, path: str, headers: list, body: bytes = b"") -> tuple[int, bytes]:
    lines = [f"{method} {path} HTTP/1.1"] + [f"{k}: {v}" for k, v in headers]
    lines += [f"Content-Length: {len(body)}", "Connection: close", "", ""]
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        s.sendall("\r\n".join(lines).encode() + body)
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), rest


def call(name: str, arguments: dict | None = None, rid: int = 2) -> dict:
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}
