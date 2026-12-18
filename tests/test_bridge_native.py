"""The native bridge (2.10.0): properties the differential tests cannot see.

* Runtime (tokio) threads attach to the interpreter only to start a pool
  thread; queueing a request, admitting a behaviour and every Python object a
  call needs happen without them (`_core._runtime_attaches()` counts).
* A handler whose result another thread is changing never crashes the
  encoder (it matters most on free-threaded builds).
* The encoder's fixed depth limit holds on a pool thread.
"""

import json
import threading

from webcortex import WebCortex, _core
from webcortex._bridge import Dispatcher


def _eval(app, tool, args):
    d = Dispatcher(app._handlers, 1)
    try:
        raw = _core.eval_call(app.manifest_json(), d, 1, tool, json.dumps(args), [], "live", None)
    finally:
        d.shutdown()
    return json.loads(raw)


def test_runtime_threads_attach_only_to_start_pool_threads():
    app = WebCortex("attach")

    @app.get("/sync/{n}", tool=True, tool_name="sync_tool")
    def sync_tool(n: int):
        return {"n": n}

    @app.get("/async", tool=True, tool_name="async_tool")
    async def async_tool():
        return {"ok": True}

    @app.behaviour("calls_sync", tools=["sync_tool"])
    def calls_sync(ctx, payload=None):
        return ctx.call("sync_tool", n=3)

    before = _core._runtime_attaches()
    calls = 0
    for _ in range(3):
        assert _eval(app, "sync_tool", {"n": 5})["body"] == {"n": 5}
        assert _eval(app, "async_tool", {})["body"] == {"ok": True}
        assert _eval(app, "calls_sync", {})["body"] == {"n": 3}
        calls += 4  # the behaviour's own tool call is a fourth
    after = _core._runtime_attaches()
    # No cold path was taken, and no attach for anything but a thread start.
    assert after["cold"] == before["cold"]
    # Each eval builds a fresh dispatcher whose pools start threads lazily: at
    # most one start per call, and never one per request on a warm pool.
    assert 0 < after["thread_start"] - before["thread_start"] <= calls


def test_a_result_changed_by_another_thread_while_it_is_encoded_never_crashes():
    shared = {f"k{i}": list(range(20)) for i in range(50)}
    stop = threading.Event()

    def mutate():
        n = 0
        while not stop.is_set():
            key = f"k{n % 80}"
            if n % 3:
                shared[key] = [n] * (n % 30)
            else:
                shared.pop(key, None)
            n += 1

    done = []
    lock = threading.Lock()

    class Completer:
        def complete(self, status, body, content_type="application/json", headers=None):
            json.loads(body)  # whatever it saw, it is valid JSON
            with lock:
                done.append(status)

        def fail(self, message):
            with lock:
                done.append(message)

    d = Dispatcher([lambda req: shared], workers=4)
    raw = {"method": "GET", "path": "/", "path_params": {}, "query": {}, "headers": {}, "body": b""}
    threads = [threading.Thread(target=mutate) for _ in range(2)]
    try:
        for t in threads:
            t.start()
        for _ in range(2000):
            d.submit(0, dict(raw), Completer())
        deadline = threading.Event()
        for _ in range(600):
            if len(done) >= 2000:
                break
            deadline.wait(0.05)
    finally:
        stop.set()
        for t in threads:
            t.join(5)
        d.shutdown()
    assert len(done) == 2000
    assert all(s == 200 or isinstance(s, str) for s in done)


def test_a_1000_deep_list_encodes_on_a_pool_thread_and_1001_is_refused():
    from webcortex._bridge import _Pool, _encode

    deep = []
    for _ in range(999):
        deep = [deep]
    deeper = [deep]
    out = {}

    def work():
        out["ok"] = _encode(deep)[1].count(b"[")
        try:
            _encode(deeper)
        except RecursionError as e:
            out["refused"] = str(e)

    p = _Pool(1, "deep")
    done = threading.Event()
    p.try_submit(lambda: (work(), done.set()))
    assert done.wait(30)
    p.shutdown()
    assert out["ok"] == 1000
    assert out["refused"] == "maximum recursion depth exceeded while encoding a JSON object"
    assert _core.ENCODER_MAX_DEPTH == 1000


def test_a_request_subclass_may_define_its_own_init():
    from webcortex import Request

    raw = {"method": "GET", "path": "/x", "path_params": {}, "query": {}, "headers": {}, "body": b""}

    class Tagged(Request):
        def __init__(self, raw, tag="t"):
            super().__init__(raw)
            self.tag = tag

    class Rewrapped(Request):
        def __init__(self, path):
            super().__init__({**raw, "path": path})

    r = Tagged(raw, tag="mine")
    assert (r.tag, r.method, r.path, repr(r)) == ("mine", "GET", "/x", "<Request GET /x>")
    assert Rewrapped("/y").path == "/y"
    assert isinstance(r, Request)
