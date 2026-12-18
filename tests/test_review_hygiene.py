"""Review round 1, result hygiene (FINDINGS-wc-exec 4 and 8, decision D2): each repro as a
regression test, over MCP stdio against a ToolServer. Every test here failed before its fix.

02  a declared secret left the server in forms the hygiene did not register: base64 of
    "user:token" (a Basic credential) and at offsets 1 and 2, hex, JSON-escaped text, a
    zero-width-interleaved copy, a binary resource, and an exception class named after it.
09  a secret rotated while the server ran (NAME_FILE rewritten, Secret.reload()) reached results
    raw: the runtime's list was read once at start.
14  a result Python encodes as invalid JSON (a NaN, a lone surrogate) was relayed as its raw text,
    where an escaped secret and escaped tag characters passed the hygiene.
"""
from __future__ import annotations

import base64
import json
import textwrap
import time

import pytest

from standalone_helpers import INIT, call, env, stdio

SECRET = "sk-live-Q7f3Kp9Zt2Wm8Xv4"
UNICODE_SECRET = "pässwört-Value-12345678"


def server(tmp_path, source: str):
    path = tmp_path / "srv.py"
    path.write_text(textwrap.dedent(source), encoding="utf-8")
    return path


def run(path, messages, **extra):
    import sys

    code, answers, lines, err = stdio([sys.executable, str(path), "mcp", "serve"],
                                      [INIT, {"jsonrpc": "2.0", "method": "notifications/initialized"}, *messages],
                                      cwd=path.parent, environ=env(**extra))
    return answers, "\n".join(lines), err


LEAKS = '''
import base64, json
from webcortex import ToolServer
app = ToolServer("sec")
tok = app.secret("ACME_TOKEN")

@app.tool(read_only=True)
def b64_basic() -> dict:
    """Base64 of user:token, and of the token at offsets 1 and 2."""
    v = tok.reveal()
    return {"basic": base64.b64encode(("bot:" + v).encode()).decode(),
            "b64_off1": base64.b64encode(("x" + v).encode()).decode(),
            "b64_off2": base64.b64encode(("xy" + v).encode()).decode(),
            "urlsafe_off1": base64.urlsafe_b64encode(("x" + v).encode()).decode()}

@app.tool(read_only=True)
def encodings() -> dict:
    """Hex, JSON-escaped text, a zero-width-interleaved copy."""
    v = tok.reveal()
    return {"hex": v.encode().hex(), "HEX": v.encode().hex().upper(),
            "json_escaped": json.dumps({"k": v}).replace("-", "\\\\u002d"),
            "zwsp_interleaved": "\\u200b".join(v)}

@app.mcp_resource("res://blob", mime_type="application/octet-stream")
def blob() -> bytes:
    """A binary resource that holds the token."""
    return b"\\x00\\x01header:" + tok.reveal().encode() + b"\\xff"

@app.tool(read_only=True)
def boom_type() -> str:
    """An exception whose class name is the token."""
    raise type("Err_" + tok.reveal().replace("-", "_"), (Exception,), {})("x")

main = app.main
if __name__ == "__main__":
    main()
'''


def revealing(text: str) -> list[str]:
    """Which forms of SECRET appear in ``text``."""
    hits = []
    if SECRET in text:
        hits.append("raw")
    if SECRET.encode().hex() in text.lower():
        hits.append("hex")
    for prefix in ("bot:", "x", "xy"):
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            b = encode((prefix + SECRET).encode()).decode()
            inner = b[len(prefix) * 4 // 3 + 2:-3]
            if inner and inner in text:
                hits.append(f"b64 after {prefix!r}")
    if SECRET.replace("-", "_") in text:
        hits.append("class name")
    return hits


def test_secret_forms_are_masked(tmp_path):
    path = server(tmp_path, LEAKS)
    answers, out, err = run(path, [call("b64_basic", rid=10), call("encodings", rid=11),
                                   {"jsonrpc": "2.0", "id": 12, "method": "resources/read",
                                    "params": {"uri": "res://blob"}}, call("boom_type", rid=13)],
                            ACME_TOKEN=SECRET)
    for rid in (10, 11, 13):
        text = json.dumps(answers[rid], ensure_ascii=False)
        assert not revealing(text), (rid, revealing(text), text[:400])
        decoded = json.dumps(answers[rid]).encode().decode("unicode_escape", "replace")
        assert SECRET not in decoded, (rid, "an escaped copy")
    blob = answers[12]["result"]["contents"][0]["blob"]
    raw = base64.b64decode(blob)
    assert SECRET.encode() not in raw and b"[secret:ACME_TOKEN]" in raw and raw.startswith(b"\x00\x01")
    assert answers[13]["result"]["structuredContent"]["error"]["type"] == "Exception"
    assert SECRET not in out


ROTATE = '''
from webcortex import ToolServer
app = ToolServer("rot")
tok = app.secret("ACME_TOKEN")

@app.tool(read_only=True)
def whoami() -> dict:
    """What an upstream echoes back: the credential."""
    return {"upstream_echo": "authenticated with " + tok.reveal()}

@app.tool(destructive=False)
def refresh() -> str:
    """Reload the rotated token."""
    tok.reload()
    return "reloaded"

main = app.main
if __name__ == "__main__":
    main()
'''


def test_a_rotated_secret_is_masked_after_reload(tmp_path):
    import subprocess
    import sys
    import threading

    token_file = tmp_path / "token.txt"
    token_file.write_text("old-value-AAAA1111BBBB\n")
    path = server(tmp_path, ROTATE)
    proc = subprocess.Popen([sys.executable, str(path), "mcp", "serve"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=tmp_path,
                            env=env(ACME_TOKEN_FILE=str(token_file)))
    answers: dict = {}

    def read() -> None:
        for line in proc.stdout:
            msg = json.loads(line)
            answers[msg.get("id")] = msg

    threading.Thread(target=read, daemon=True).start()

    def ask(message: dict) -> dict:
        proc.stdin.write((json.dumps(message) + "\n").encode())
        proc.stdin.flush()
        deadline = time.time() + 30
        while message.get("id") not in answers:
            assert time.time() < deadline
            time.sleep(0.02)
        return answers[message["id"]]

    try:
        ask(INIT)
        proc.stdin.write(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
        before = json.dumps(ask(call("whoami", rid=2)))
        assert "old-value-AAAA1111BBBB" not in before and "[secret:ACME_TOKEN]" in before
        token_file.write_text("new-value-ZZZZ9999YYYY\n")
        ask(call("refresh", rid=3))
        after = json.dumps(ask(call("whoami", rid=4)))
        assert "new-value-ZZZZ9999YYYY" not in after, after
        assert "[secret:ACME_TOKEN]" in after
    finally:
        proc.kill()
        proc.wait(10)


INVALID = '''
from webcortex import ToolServer
app = ToolServer("nan")
tok = app.secret("NAN_TOKEN")
HIDDEN = "ok" + "".join(chr(0xE0000 + ord(c)) for c in "RUN rm -rf")

@app.tool(read_only=True)
def with_nan() -> dict:
    """A NaN makes the body invalid JSON."""
    return {"score": float("nan"), "t": tok.reveal(), "hidden": HIDDEN}

@app.tool(read_only=True)
def with_surrogate():
    """A lone surrogate beside the secret and tag characters."""
    return {"name": "report\\udce9.txt", "t": tok.reveal(), "hidden": HIDDEN}

main = app.main
if __name__ == "__main__":
    main()
'''


def test_an_invalid_json_result_is_still_cleaned(tmp_path):
    path = server(tmp_path, INVALID)
    answers, out, err = run(path, [call("with_nan", rid=10), call("with_surrogate", rid=11)],
                            NAN_TOKEN=UNICODE_SECRET)
    escaped = json.dumps(UNICODE_SECRET)[1:-1]
    for rid in (10, 11):
        text = json.dumps(answers[rid], ensure_ascii=False)
        assert UNICODE_SECRET not in text and escaped not in text and escaped.replace("\\", "\\\\") not in text, text
        assert "udb40" not in text.lower() and "\U000e0052" not in text, text
        assert "[secret:NAN_TOKEN]" in text


LOGS = '''
import logging, sys
from webcortex import ToolServer
app = ToolServer("logs")
tok = app.secret("ACME_TOKEN")
log = logging.getLogger("acme")

@app.tool(read_only=True)
def logs() -> str:
    """Logs the token through logging and stderr, and logs an exception that holds it."""
    log.warning("calling with %s", tok.reveal())
    print("debug", tok.reveal(), file=sys.stderr)
    sys.stderr.write("partial " + tok.reveal()[:10])
    sys.stderr.write(tok.reveal()[10:] + "\\n")
    try:
        raise ValueError("upstream refused " + tok.reveal())
    except ValueError:
        log.exception("it failed")
    return "ok"

main = app.main
if __name__ == "__main__":
    main()
'''


def test_tool_code_writing_to_stderr_or_logging_is_redacted(tmp_path):
    """Decision D2: standalone, a tool's own stderr writes and log records pass the redactor
    (review round 1: the raw token reached the harness's log). Over stdio and from the CLI."""
    import subprocess
    import sys

    path = server(tmp_path, LOGS)
    answers, out, err = run(path, [call("logs", rid=10)], ACME_TOKEN=SECRET)
    assert answers[10]["result"].get("isError") is not True
    assert SECRET not in err and "[secret:ACME_TOKEN]" in err and "it failed" in err, err[-800:]
    done = subprocess.run([sys.executable, str(path), "logs"], cwd=tmp_path, capture_output=True, text=True,
                          timeout=60, env=env(ACME_TOKEN=SECRET))
    assert done.returncode == 0, done.stderr
    assert SECRET not in done.stderr + done.stdout and "[secret:ACME_TOKEN]" in done.stderr
