"""Progress, SSE and cancellation (2.11, agent surfaces step 7).

Progress comes from agent steps, `ctx.progress(...)` in behaviours and flow
steps; over HTTP it is an SSE response when the client asked for it (a
progressToken and Accept: text/event-stream), over stdio lines, in the test
client a list. Closing the stream, or a legacy notifications/cancelled from
the same caller, stops the run. Timing assertions use grace periods.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mcp_helpers import MODERN, modern, modern_headers, post, serve

KEYS = {"a": "alpha-key-0123456789abcdef", "b": "bravo-key-0123456789abcdef"}

SOURCE = '''
import time
from pathlib import Path
from webcortex import WebCortex

app = WebCortex("progress", request_timeout=2)
app.api_key("A_KEY", id="alice", scopes=["webcortex:mcp"])
app.api_key("B_KEY", id="bob", scopes=["webcortex:mcp"])
TICKS = Path("ticks.txt")

@app.tool(read_only=True)
def tick() -> dict:
    with TICKS.open("a") as f:
        f.write("x")
    return {}

@app.behaviour("spin", tools=["tick"])
def spin(ctx, input):
    n = int(input.get("n", 3))
    for i in range(n):
        ctx.call("tick")
        ctx.progress(i + 1, n, f"tick {i + 1}")
        time.sleep(float(input.get("pause", 0.0)))
    return {"ticks": n}

@app.behaviour("big", tools=["tick"])
def big(ctx, input):
    ctx.call("tick")
    return {"blob": "x" * (24 * 1024 * 1024)}

app.agent("helper", system="help", tools=["tick"], max_steps=5)
app.flow("pair", pipeline=["tick", "tick"])
'''


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    directory = tmp_path_factory.mktemp("progress")
    with serve(SOURCE, directory, env={"A_KEY": KEYS["a"], "B_KEY": KEYS["b"]}) as url:
        yield url, directory


def _ticks(directory: Path) -> int:
    p = directory / "ticks.txt"
    return len(p.read_text()) if p.exists() else 0


def _sse(base: str, body: dict, *, key: str, headers: dict | None = None, read: bool = True):
    """POST and return (status, content-type, events) for an SSE answer."""
    host, port = base.removeprefix("http://").split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=60)
    data = json.dumps(body).encode()
    h = {"content-type": "application/json", "accept": "application/json, text/event-stream",
         "x-api-key": key, **(headers or {})}
    conn.request("POST", "/_webcortex/mcp", body=data, headers=h)
    res = conn.getresponse()
    raw = res.read().decode()
    conn.close()
    events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
    return res.status, res.getheader("content-type"), events, raw


def _call(name, args, *, rid=1, token=None, era="modern"):
    params = {"name": name, "arguments": args}
    if era == "modern":
        msg = modern("tools/call", params, rid)
    else:
        msg = {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": params}
    if token is not None:
        msg["params"].setdefault("_meta", {})["progressToken"] = token
    return msg


@pytest.mark.parametrize("tool, args, minimum", [("spin", {"n": 4}, 4), ("helper", {"input": "tool:tick {}"}, 1),
                                                 ("pair", {}, 2)])
def test_progress_arrives_over_sse_before_the_result(site, tool, args, minimum):
    base, _ = site
    msg = _call(tool, args, token="tok-1")
    status, ctype, events, _ = _sse(base, msg, key=KEYS["a"], headers=modern_headers(msg))
    assert status == 200 and ctype == "text/event-stream"
    *progress, final = events
    assert final["id"] == 1 and final["result"]["isError"] is False, final
    assert len(progress) >= minimum
    values = [p["params"]["progress"] for p in progress]
    assert values == sorted(set(values)), "progress strictly increases"
    assert all(p["method"] == "notifications/progress" and p["params"]["progressToken"] == "tok-1" for p in progress)
    assert all(p["params"]["message"].startswith(("step", "tick")) for p in progress)


def test_a_legacy_client_gets_sse_progress_with_an_integer_token(site):
    base, _ = site
    status, ctype, events, _ = _sse(base, _call("spin", {"n": 2}, rid=9, token=9, era="legacy"), key=KEYS["a"])
    assert ctype == "text/event-stream"
    assert [e["params"]["progress"] for e in events[:-1]] == [1, 2] and events[-1]["id"] == 9


@pytest.mark.parametrize("why", ["no token", "no accept", "not a model loop"])
def test_without_all_three_conditions_the_answer_is_json(site, why):
    base, _ = site
    msg = _call("tick" if why == "not a model loop" else "spin", {"n": 1},
                token=None if why == "no token" else "t")
    headers = {**modern_headers(msg), "x-api-key": KEYS["a"]}
    if why == "no accept":
        headers["accept"] = "application/json"
    req_headers = {"content-type": "application/json", **headers}
    status, h, out = post(base, msg, headers=req_headers)
    assert status == 200 and h.get("Content-Type", h.get("content-type")) == "application/json", h
    assert out["result"]["isError"] is False


def test_closing_the_stream_stops_the_run(site):
    base, directory = site
    before = _ticks(directory)
    msg = _call("spin", {"n": 400, "pause": 0.03}, token="t")
    host, port = base.removeprefix("http://").split(":")
    sock = socket.create_connection((host, int(port)), timeout=30)
    body = json.dumps(msg).encode()
    head = (f"POST /_webcortex/mcp HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
            f"Accept: text/event-stream\r\nx-api-key: {KEYS['a']}\r\nContent-Length: {len(body)}\r\n")
    for k, v in modern_headers(msg).items():
        head += f"{k}: {v}\r\n"
    sock.sendall(head.encode() + b"\r\n" + body)
    got = b""
    while got.count(b"notifications/progress") < 3:
        chunk = sock.recv(65536)
        assert chunk, got
        got += chunk
    sock.close()
    time.sleep(1.0)
    stopped_at = _ticks(directory)
    time.sleep(1.5)
    assert _ticks(directory) - stopped_at <= 1, "the behaviour kept running after the client left"
    assert stopped_at - before < 400


def test_a_slow_reader_of_an_sse_stream_is_cut_off(site):
    base, _ = site
    msg = _call("big", {}, token="t")
    host, port = base.removeprefix("http://").split(":")
    sock = socket.create_connection((host, int(port)), timeout=60)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    body = json.dumps(msg).encode()
    head = (f"POST /_webcortex/mcp HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
            f"Accept: text/event-stream\r\nx-api-key: {KEYS['a']}\r\nContent-Length: {len(body)}\r\n")
    for k, v in modern_headers(msg).items():
        head += f"{k}: {v}\r\n"
    sock.sendall(head.encode() + b"\r\n" + body)
    time.sleep(8)  # header timeout is 2 s here: four times over
    total = 0
    sock.settimeout(10)
    try:
        while True:
            chunk = sock.recv(1 << 20)
            if not chunk:
                break
            total += len(chunk)
    except (ConnectionResetError, TimeoutError, socket.timeout):
        pass
    sock.close()
    assert total < 24 * 1024 * 1024, "the whole stream reached a client that was not reading"


def test_one_caller_cannot_cancel_anothers_call_but_can_cancel_its_own(site):
    base, directory = site
    results = {}

    def run():
        results["out"] = post(base, _call("spin", {"n": 300, "pause": 0.03}, rid=77, era="legacy"),
                              headers={"x-api-key": KEYS["a"]}, timeout=60)

    worker = threading.Thread(target=run)
    worker.start()
    deadline = time.time() + 20
    start = _ticks(directory)
    while _ticks(directory) - start < 3 and time.time() < deadline:
        time.sleep(0.05)
    cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 77}}
    status, _, _ = post(base, cancel, headers={"x-api-key": KEYS["b"]})
    assert status == 202
    mark = _ticks(directory)
    time.sleep(1.0)
    assert _ticks(directory) > mark + 5, "bob's cancel must not stop alice's call"
    status, _, _ = post(base, cancel, headers={"x-api-key": KEYS["a"]})
    assert status == 202
    worker.join(timeout=30)
    status, _, out = results["out"]
    assert status == 202 and out is None, "a cancelled request gets no answer"
    stopped = _ticks(directory)
    time.sleep(1.0)
    assert _ticks(directory) - stopped <= 1


def test_progress_over_stdio(tmp_path):
    (tmp_path / "api.py").write_text(SOURCE, encoding="utf-8")
    msg = _call("spin", {"n": 3}, rid=5, token=5)
    proc = subprocess.run([sys.executable, "-m", "webcortex.cli", "mcp", "serve", "api.py", "--stdio"],
                          cwd=tmp_path, input=(json.dumps(msg) + "\n").encode(), capture_output=True, timeout=60,
                          env={k: v for k, v in os.environ.items() if not k.startswith("WEBCORTEX_")})
    lines = [json.loads(line) for line in proc.stdout.decode().splitlines()]
    assert [m["params"]["progress"] for m in lines[:-1]] == [1, 2, 3]
    assert lines[-1]["id"] == 5 and lines[-1]["result"]["structuredContent"] == {"ticks": 3}


def test_progress_in_the_test_client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WEBCORTEX_FAKE_PROVIDER", "1")
    from webcortex.cli import _load_app
    from webcortex.testing import MCPTestClient

    (tmp_path / "api.py").write_text(SOURCE, encoding="utf-8")
    app = _load_app("api.py")
    with MCPTestClient(app, scopes=[]) as mcp:
        res = mcp.call("spin", n=3)
        assert [p["params"]["progress"] for p in res.progress] == [1, 2, 3]
        res = mcp.call("helper", input="tool:tick {}")
        assert res.progress and res.progress[0]["params"]["message"].startswith("step 1")
        assert mcp.call("tick").progress == [], "plain Python tools do not report progress"
