"""Dispatch of requests from the Rust runtime onto Python handlers.

The Rust side hands us ``(handler_id, request, completer)`` and expects the
completer to be called exactly once, from any thread, whenever the handler is
done. How we get there is entirely Python's business.

Three pools, chosen by handler kind:

* **async handlers** go to one of N worker threads, each running its own
  asyncio event loop. On a free-threaded interpreter those loops execute
  genuinely in parallel; on a GIL build they still overlap on I/O, so the same
  code is correct either way — just slower.
* **sync handlers** go to a thread pool, so a blocking call can never stall an
  event loop that other requests are sharing.
* **behaviours** go to a pool of their own. A behaviour blocks its thread
  while `ctx.call` runs a tool, and that tool is often a sync handler: sharing
  one pool let N behaviours hold every thread while the handlers they were
  waiting for queued behind them, forever. Behaviour runs are capped at the
  pool's size and the excess is refused (``WC215``) rather than queued, so a
  behaviour that calls another behaviour cannot wedge the pool either.

Every worker thread is a daemon: a handler stuck past the shutdown drain
deadline must not keep the process alive after SIGTERM.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import dataclasses
import datetime as _dt
import decimal
import enum
import inspect
import itertools
import json
import math
import os
import queue
import re
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Iterable, Mapping
from typing import Any, Callable, Sequence

from . import _core

__all__ = ["Dispatcher", "free_threaded", "default_worker_count"]

# Tracebacks go to the log always, and to the client only when explicitly
# enabled. A stack trace in an HTTP response hands an attacker your file layout,
# dependency versions, and code structure for free.
_EXPOSE_TRACEBACKS = os.environ.get("WEBCORTEX_DEBUG_ERRORS", "").lower() in {"1", "true", "yes"}


def _env_limit(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


# A generator (or any lazy iterable) returned by a handler, behaviour or tool
# is collected into a JSON array, because a response is sent whole. These caps
# stop an endless or enormous one from growing without bound: past them the
# call fails with WC406 and the generator is closed.
MAX_RESULT_ITEMS = _env_limit("WEBCORTEX_MAX_RESULT_ITEMS", 100_000)
MAX_RESULT_BYTES = _env_limit("WEBCORTEX_MAX_RESULT_BYTES", 64 * 1024 * 1024)

# The current call's "has the caller gone?" check, so collection deep inside
# the JSON encoder can stop pulling once nobody is waiting for the answer.
# How often (seconds) a collection asks whether its caller is still there.
_CHECK_EVERY = 0.05
_ABANDONED: contextvars.ContextVar[Callable[[], bool] | None] = contextvars.ContextVar(
    "webcortex_abandoned", default=None)


def free_threaded() -> bool:
    """True when running on a build with the GIL disabled."""
    # ``sys._is_gil_enabled`` exists only on 3.13+; its absence means a
    # conventional GIL build.
    is_enabled = getattr(sys, "_is_gil_enabled", None)
    return is_enabled is not None and not is_enabled()


def default_worker_count() -> int:
    if not free_threaded():
        # Extra event loops on a GIL build buy concurrency for I/O but cannot
        # buy parallelism, and each one costs a thread. Two is a reasonable
        # compromise that keeps a slow handler from blocking everything.
        return 2
    return max(2, min(32, (os.cpu_count() or 4)))


class _LoopWorker:
    """A thread owning one asyncio event loop."""

    def __init__(self, index: int) -> None:
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"webcortex-loop-{index}", daemon=True
        )
        self._thread.start()
        self._ready.wait()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(self._ready.set)
        self.loop.run_forever()

    def submit(self, coro_fn: Callable[[], Any], completer: Any) -> None:
        self.loop.call_soon_threadsafe(self._start, coro_fn, completer)

    def _start(self, coro_fn: Callable[[], Any], completer: Any) -> None:
        try:
            task = self.loop.create_task(_run_async(coro_fn, completer))
        except Exception:
            _fail(completer, traceback.format_exc())
            return
        task.add_done_callback(lambda t: _settle_task(t, completer))

    def shutdown(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)


class _Pool:
    """A thread pool whose threads are daemons, started as work arrives.

    ``concurrent.futures.ThreadPoolExecutor`` joins its threads when the
    interpreter exits, so one handler blocked forever kept the process alive
    after SIGTERM no matter what the drain deadline said. These threads are
    daemons: once the runtime has drained (or given up), the process exits.

    ``limit`` caps how many tasks may be admitted at once (queued or running);
    :meth:`try_submit` refuses past it instead of queueing. ``None`` queues
    without bound, as an executor does. With ``limit <= size`` every admitted
    task has a thread of its own the moment it is admitted, which is what
    lets a task wait on another task of the same pool without deadlocking.
    (The executor's idle accounting overcounts, so a task could sit queued
    behind a busy thread while the pool was below its size.)
    """

    def __init__(self, size: int, name: str, *, limit: int | None = None) -> None:
        self._size = max(1, int(size))
        self._name = name
        self._limit = limit
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        # Threads waiting for work that no admitted task has claimed yet.
        self._idle = 0
        self._threads: list[threading.Thread] = []
        self._admitted = 0
        self._closed = False

    @property
    def size(self) -> int:
        return self._size

    @property
    def admitted(self) -> int:
        """Tasks accepted and not yet finished."""
        return self._admitted

    def try_submit(self, task: Callable[[], None]) -> bool:
        """Queue ``task``; False when the pool is closed or at its limit."""
        with self._lock:
            if self._closed:
                return False
            if self._limit is not None and self._admitted >= self._limit:
                return False
            self._admitted += 1
            # Claim an idle thread for this task, or start one, up to size;
            # past size (unlimited pools only) the task waits its turn.
            if self._idle > 0:
                self._idle -= 1
            elif len(self._threads) < self._size:
                t = threading.Thread(target=self._work, daemon=True,
                                     name=f"{self._name}-{len(self._threads)}")
                self._threads.append(t)
                t.start()
            self._queue.put(task)
        return True

    def _work(self) -> None:
        while True:
            task = self._queue.get()
            if task is None:
                return
            try:
                task()
            except BaseException:  # pragma: no cover - tasks settle their own errors
                traceback.print_exc()
            finally:
                with self._lock:
                    self._admitted -= 1
                    self._idle += 1

    def shutdown(self) -> None:
        """Refuse new work and let idle threads end. Never waits: a thread
        still running a handler is a daemon and does not hold the process."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            count = len(self._threads)
        for _ in range(count):
            self._queue.put(None)


# The pool is native since 2.10.0: the same accounting (pinned by the tests),
# but its threads run a Rust loop that waits detached and takes queued work
# without re-attaching. The class above is the 2.9.1 definition, kept until the
# bridge clean-up; `tests/oracles/bridge_2_9_1.py` holds it for good.
_Pool = _core.Pool  # noqa: F811


def behaviour_limit(workers: int) -> int:
    """How many behaviour runs may be in progress at once.

    ``$WEBCORTEX_MAX_BEHAVIOURS`` when set to a positive int; otherwise eight
    per worker, and never fewer than 32. A behaviour's thread spends most of
    its life blocked in ``ctx.call`` or ``ctx.ask`` with the GIL released, so
    the cap is about bounding work in flight, not CPU.
    """
    return _env_limit("WEBCORTEX_MAX_BEHAVIOURS", max(32, workers * 8))


class Dispatcher:
    """Routes handler invocations onto the appropriate pool.

    Held by the Rust runtime for the life of the process. The work is native
    since 2.10.0 (`_core.NativeDispatcher`, held as ``_native``): the runtime
    queues a request without touching the interpreter, and a pool thread
    binds, calls and encodes. `submit` and `submit_behaviour` are what a caller
    in Python (tests, the evals) uses; they take the same paths.
    """

    def __init__(self, handlers: Sequence[Callable[..., Any]], workers: int = 0) -> None:
        self._handlers = list(handlers)
        self._is_async = [inspect.iscoroutinefunction(h) for h in self._handlers]
        # Compile each typed handler's coercion plans now, at boot, rather
        # than on its first request.
        for h in self._handlers:
            binder = getattr(h, "__webcortex_binder__", None)
            if binder is not None:
                binder.prepare()

        count = workers or default_worker_count()
        self._needs_loops = any(self._is_async)
        self._loops = [_LoopWorker(i) for i in range(count)] if self._needs_loops else []
        self._counter = itertools.count()

        # Sync handlers queue, as they always have: a sync handler never waits
        # on another pool task, so the queue always drains.
        self._threads = _Pool(count * 4, "webcortex-sync")
        # Behaviours get their own threads, so a sync tool a behaviour calls
        # never waits behind behaviours. Admission is capped, not queued: a
        # behaviour that calls a behaviour while every slot is taken is refused
        # at once instead of waiting for a slot its own caller holds.
        limit = behaviour_limit(count)
        self._behaviour_threads = _Pool(limit, "webcortex-behaviour", limit=limit)
        # Async calls are handed to their event loop from these threads, so the
        # runtime never attaches to the interpreter to start one.
        self._feed = _Pool(count, "webcortex-feed") if self._needs_loops else None
        self._behaviour_refusal = (
            f"WC215: {self._behaviour_threads.size} behaviour runs are already in progress, the most "
            "this process runs at once; retry shortly (WEBCORTEX_MAX_BEHAVIOURS raises the limit)")
        self._native = _core.NativeDispatcher(
            self._handlers, self._is_async, self._loops, self._threads, self._behaviour_threads,
            self._feed, self._behaviour_refusal)

    def submit(self, handler_id: int, request: Any, completer: Any, gate: Any = None) -> None:
        try:
            handler = self._handlers[handler_id]
        except IndexError:
            _no_handler(handler_id, completer, "handler")
            return
        req = request if isinstance(request, Request) else Request(request)
        if self._is_async[handler_id]:
            _start_async(self._loops[next(self._counter) % len(self._loops)], handler, req, completer, gate)
        elif not self._native.submit(handler, req, completer, gate):
            _refuse_sync(completer)

    def submit_behaviour(self, handler_id: int, ctx: Any, payload: Any, completer: Any) -> None:
        """Run a Behaviour on a behaviour worker thread.

        Behaviours always run on threads, never on an event loop: `ctx.call`
        and `ctx.ask` block while the Rust runtime does the work, and blocking
        an event loop that other requests share would stall them. They do not
        share the sync handlers' threads either (see the module docstring).

        Past :func:`behaviour_limit` runs in progress, the run is refused at
        once with ``WC215`` rather than queued.
        """
        try:
            handler = self._handlers[handler_id]
        except IndexError:
            _no_handler(handler_id, completer, "behaviour")
            return
        if not self._behaviour_threads.try_submit(lambda: _run_behaviour(handler, ctx, payload, completer)):
            _fail(completer, self._behaviour_refusal)

    def shutdown(self) -> None:
        for w in self._loops:
            w.shutdown()
        self._threads.shutdown()
        self._behaviour_threads.shutdown()
        if self._feed is not None:
            self._feed.shutdown()


def _no_handler(handler_id: Any, completer: Any, what: str) -> None:
    _fail(completer, f"no {what} registered at index {handler_id}")


def _refuse_sync(completer: Any) -> None:
    """A sync call the closed pool refused: the server is shutting down."""
    _deliver_exception(
        HTTPError(503, "the server is shutting down; the handler was not started", code="WC215"),
        completer)


def _start_async(worker: "_LoopWorker", handler: Callable[..., Any], req: Any, completer: Any,
                 gate: Any) -> None:
    """Hand an async call to its event loop (the native dispatcher picks the loop)."""
    if gate is not None:
        handler = _gated(handler, gate, completer, True)
    worker.submit(lambda: handler(req), completer)


def _run_behaviour(handler: Callable[..., Any], ctx: Any, payload: Any, completer: Any) -> None:
    """One behaviour run, on the behaviour thread that admitted it."""

    def run() -> Any:
        result = handler(ctx, payload)
        # `async def` behaviours: run to completion on this worker thread's
        # own loop (ctx.call blocks, so it cannot share a request loop).
        if inspect.isawaitable(result) or hasattr(result, "__aiter__"):
            result = asyncio.run(_drain(result))
        return result

    _behaviour_task(run, completer)


def _handler_exit(exc: BaseException) -> "_HandlerExit":
    """A handler's SystemExit/KeyboardInterrupt as an ordinary exception that
    fails only its request (`_run_sync`'s rule, for the native dispatcher)."""
    try:
        raise _HandlerExit(f"handler raised {type(exc).__name__}({exc})") from exc
    except _HandlerExit as wrapped:
        return wrapped


def _awaited(result: Any) -> Any:
    """A sync callable can still hand back a coroutine — a decorator that
    forgot to be async, a callable object with `async def __call__`. Run it to
    completion here rather than serialising "<coroutine object …>"."""
    if inspect.isawaitable(result) or hasattr(result, "__aiter__"):
        return asyncio.run(_drain(result))
    return result


def _gated(handler: Callable[..., Any], gate: Any, completer: Any, is_async: bool) -> Callable[..., Any]:
    """An actuator handler that checks the emergency stop as it starts.

    The runtime checked it when the call was dispatched, but the call may
    then have queued behind other handlers; a move must not start after the
    stop was pressed, nor after its caller gave up waiting (a 504 that moves
    the arm anyway is worse than either answer)."""

    def check() -> None:
        refusal = gate.refusal()
        if refusal is not None:
            raise HTTPError(423, refusal, code="WC502")
        if completer.abandoned():
            raise HTTPError(504, "the caller stopped waiting before this actuator started; it did not run",
                            code="WC203")

    if is_async:
        async def run_async(req: Any) -> Any:
            check()
            return await handler(req)
        return run_async

    def run(req: Any) -> Any:
        check()
        return handler(req)
    return run


class Request:
    """What a handler receives.

    Intentionally small. Anything that can be declared instead of computed
    belongs in the manifest, where Rust can act on it without waking Python.
    """

    __slots__ = ("_raw", "_json")

    def __init__(self, raw: dict) -> None:
        self._raw = raw
        self._json: Any = _UNSET

    @property
    def method(self) -> str:
        return self._raw["method"]

    @property
    def path(self) -> str:
        return self._raw["path"]

    @property
    def params(self) -> dict:
        return self._raw["path_params"]

    @property
    def query(self) -> dict:
        """One value per key; a key given twice keeps its last value."""
        return self._raw["query"]

    def query_list(self, name: str) -> list[str]:
        """Every value given for a query key, in order: ``?tag=a&tag=b`` is
        ``["a", "b"]``. Empty when the key is absent."""
        pairs = self._raw.get("query_all")
        if pairs is None:
            value = self._raw["query"].get(name)
            return [] if value is None else [value]
        return [v for k, v in pairs if k == name]

    @property
    def headers(self) -> dict:
        return self._raw["headers"]

    @property
    def body(self) -> bytes:
        return self._raw["body"]

    @property
    def scopes(self) -> list:
        return self._raw["scopes"]

    @property
    def user(self) -> dict:
        """The authenticated caller: ``{id, authenticated, scopes}``."""
        return self._raw.get("user", {"id": "anonymous", "authenticated": False, "scopes": []})


    def json(self) -> Any:
        """Parsed JSON body, cached. ``None`` for an empty body.

        A body that is not JSON raises :class:`InvalidJSON`, which is both an
        ``HTTPError(400)`` (so an unhandled one answers the caller with a 400
        rather than a 500: the client sent it) and a ``ValueError`` (so code
        that catches ``json.JSONDecodeError``'s base class keeps working).
        """
        if self._json is _UNSET:
            raw = self._raw["body"]
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError as e:  # JSONDecodeError and UnicodeDecodeError
                raise InvalidJSON(f"request body is not valid JSON: {e}") from None
            except RecursionError:
                # `[[[[…]]]]` nested past the interpreter's stack: the client's
                # fault, so a 400 like any other unparseable body, not a 500.
                raise InvalidJSON("request body is not valid JSON: it is nested too deeply") from None
            if _nested_too_deeply(raw, parsed):
                # Python 3.14's json parses far deeper than 3.12/3.13 recurse, so
                # the limit is explicit: the same body gets the same answer on
                # every interpreter, and handlers never see a 10,000-level list.
                raise InvalidJSON(f"request body is not valid JSON: it is nested more than "
                                  f"{MAX_JSON_DEPTH} levels deep") from None
            self._json = parsed
        return self._json

    def get(self, name: str, default: Any = None) -> Any:
        """Look a value up across path params, query string, then JSON body.

        Mirrors the Rust-side resolution order so a handler and a declarative
        route read their inputs the same way.
        """
        if name in self.params:
            return self.params[name]
        if name in self.query:
            return self.query[name]
        body = self.json()
        if isinstance(body, dict) and name in body:
            return body[name]
        return default

    def __repr__(self) -> str:
        return f"<Request {self.method} {self.path}>"


class _Unset:
    __slots__ = ()


_UNSET = _Unset()

# `Request` is native since 2.10.0 (`_core.Request`): the runtime's request is
# turned into dicts only as a handler reads them, and `json()` parses in Rust,
# deferring anything unusual to `_parse_json_body` below. `Request(raw_dict)`
# behaves as the class above. The class above is kept until the bridge
# clean-up; `tests/oracles/bridge_2_9_1.py` holds it for good.
Request = _core.Request  # noqa: F811


class Response:
    """Return one of these from a handler for control over status and headers.

    Returning a plain dict, list, or ``None`` is the common case and does not
    require this type.

    ``headers`` is a mapping, or a list of ``(name, value)`` pairs when a
    name repeats (two ``set-cookie`` headers). A ``content-type`` header
    replaces ``content_type``. A ``str`` body for a type that is not JSON
    (HTML, XML, CSV …) is sent as written; anything else is encoded as JSON.
    ``status`` must be an int from 100 to 599.
    """

    __slots__ = ("body", "status", "headers", "content_type")

    def __init__(
        self,
        body: Any = None,
        status: int = 200,
        headers: dict | None = None,
        content_type: str = "application/json",
    ) -> None:
        self.body = body
        self.status = status
        self.headers = headers or {}
        self.content_type = content_type


class HTTPError(Exception):
    """Raise for an expected failure. Becomes a clean JSON error response.

    The body is ``{"error": {"status", "message", "code", "hint"}}``. ``code``
    defaults to the catalogued code for ``status`` (``webcortex explain
    --list``); pass your own ``code`` and ``hint`` to say more. A hint is
    what the caller should do next, written for a person or a model.
    """

    def __init__(self, status: int, message: str, *, code: str | None = None,
                 hint: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        self.hint = hint


#: The deepest nesting a request body may have (`[[1]]` is 2 levels). Below the
#: point where json.loads on Python 3.12/3.13 runs out of recursion.
MAX_JSON_DEPTH = 512


def _nested_too_deeply(raw: Any, parsed: Any, limit: int = MAX_JSON_DEPTH) -> bool:
    """Whether a parsed body nests more than ``limit`` levels.

    A body cannot nest deeper than it has opening brackets, so most bodies are
    cleared by two C-speed counts; only the rest are walked, iteratively."""
    if not raw or not isinstance(parsed, (dict, list)):
        return False
    if isinstance(raw, str):
        brackets = raw.count("[") + raw.count("{")
    else:
        brackets = bytes(raw).count(b"[") + bytes(raw).count(b"{")
    if brackets <= limit:
        return False
    stack = [(parsed, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > limit:
            return True
        children = item.values() if isinstance(item, dict) else item
        stack.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
    return False


class InvalidJSON(HTTPError, ValueError):
    """The request body is not JSON: a 400 (``WC205``), and a ``ValueError``."""

    def __init__(self, message: str) -> None:
        super().__init__(400, message, code="WC205")


def _parse_json_body(raw: Any) -> Any:
    """`Request.json()` for a body the native parser leaves to Python: a str
    body, invalid UTF-8 or another encoding, NaN/Infinity, a lone surrogate,
    a syntax error … The 2.9.1 parse, so the answer and its message are 2.9.1's."""
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError as e:  # JSONDecodeError and UnicodeDecodeError
        raise InvalidJSON(f"request body is not valid JSON: {e}") from None
    except RecursionError:
        # `[[[[…]]]]` nested past the interpreter's stack: the client's
        # fault, so a 400 like any other unparseable body, not a 500.
        raise InvalidJSON("request body is not valid JSON: it is nested too deeply") from None
    if _nested_too_deeply(raw, parsed):
        # Python 3.14's json parses far deeper than 3.12/3.13 recurse, so the
        # limit is explicit: handlers never see a 10,000-level list.
        raise InvalidJSON(f"request body is not valid JSON: it is nested more than "
                          f"{MAX_JSON_DEPTH} levels deep") from None
    return parsed


def _query_list(raw: Any, name: Any) -> list:
    """`Request.query_list` for a raw-dict request (or a name that is not a
    plain str): the 2.9.1 method."""
    pairs = raw.get("query_all")
    if pairs is None:
        value = raw["query"].get(name)
        return [] if value is None else [value]
    return [v for k, v in pairs if k == name]


class ResultTooLarge(HTTPError):
    """A returned generator went past MAX_RESULT_ITEMS or MAX_RESULT_BYTES (``WC406``)."""

    def __init__(self, message: str) -> None:
        super().__init__(500, message, code="WC406")


class _CallerGone(HTTPError):
    """The caller stopped waiting while a returned generator was being collected."""

    def __init__(self) -> None:
        super().__init__(504, "the caller stopped waiting; the handler's generator was closed",
                         code="WC203")


def _approx_size(item: Any, depth: int = 2) -> int:
    """A cheap lower bound on an item's encoded size, for the byte cap."""
    if isinstance(item, str):
        return len(item)
    if isinstance(item, (bytes, bytearray, memoryview)):
        return len(item) * 4 // 3
    if depth and isinstance(item, Mapping):
        return sum(_approx_size(k, 0) + _approx_size(v, depth - 1) for k, v in item.items()) + 2
    if depth and isinstance(item, (list, tuple)):
        return sum(_approx_size(v, depth - 1) for v in item) + 2
    return 8


class _Collector:
    """Counts what a lazy iterable has produced and decides when to stop."""

    def __init__(self, what: str) -> None:
        self.what = what
        self.items: list[Any] = []
        self.size = 0
        self.abandoned = _ABANDONED.get()
        self.checked = time.monotonic()

    def add(self, item: Any) -> None:
        self.items.append(item)
        self.size += _approx_size(item) + 1
        if len(self.items) > MAX_RESULT_ITEMS:
            raise ResultTooLarge(
                f"{self.what} produced more than {MAX_RESULT_ITEMS} items; a response is sent "
                "whole, so an endless or very large generator cannot be returned")
        if self.size > MAX_RESULT_BYTES:
            raise ResultTooLarge(
                f"{self.what} produced more than {MAX_RESULT_BYTES} bytes; a response is sent "
                "whole, so an endless or very large generator cannot be returned")
        if self.abandoned is not None:
            now = time.monotonic()
            if now - self.checked >= _CHECK_EVERY:
                self.checked = now
                if self.abandoned():
                    raise _CallerGone()


def collect(iterable: Iterable[Any], what: str = "the returned iterable") -> list[Any]:
    """``list(iterable)``, bounded by the result caps; closes a generator it gives up on."""
    if isinstance(iterable, (list, tuple, set, frozenset, dict, str, bytes)):
        return list(iterable)
    bag = _Collector(what)
    try:
        for item in iterable:
            bag.add(item)
    except BaseException:
        close = getattr(iterable, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        raise
    return bag.items


async def acollect(aiterable: Any, what: str = "the returned async generator") -> list[Any]:
    """The async form of :func:`collect`; calls ``aclose()`` on a generator it gives up on."""
    bag = _Collector(what)
    try:
        async for item in aiterable:
            bag.add(item)
    except BaseException:
        aclose = getattr(aiterable, "aclose", None)
        if callable(aclose):
            try:
                await aclose()
            except Exception:
                pass
        raise
    return bag.items


# RFC 9110 `token`: what a header name may contain.
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _check_status(status: Any) -> int:
    # bool is an int, and `Response(x, True)` is a mistake, not a 1.
    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
        raise ValueError(f"invalid HTTP status {status!r}: a response status is an int from 100 to 599")
    return int(status)


def _check_header_value(name: str, value: str) -> str:
    # CR/LF would split the header (response splitting); other control
    # characters are refused by the HTTP layer. Either way, say which header.
    if any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in value):
        raise ValueError(f"header {name!r} contains a control character (CR, LF, NUL …); refusing to send it")
    return value


def _header_pairs(headers: Any) -> list[tuple[str, str]]:
    """Normalise ``Response.headers``: a mapping, or a list of pairs (which is
    how one response carries two ``set-cookie`` headers)."""
    if not headers:
        return []
    items = headers.items() if isinstance(headers, Mapping) else headers
    out: list[tuple[str, str]] = []
    for item in items:
        try:
            name, value = item
        except (TypeError, ValueError):
            raise ValueError(f"response header {item!r} is not a (name, value) pair") from None
        if not isinstance(name, str) or not _HEADER_NAME.match(name):
            raise ValueError(f"invalid response header name {name!r}")
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise TypeError(f"response header {name!r} must be a string, not {type(value).__name__}")
        out.append((name, _check_header_value(name, str(value))))
    return out


def _is_json_type(content_type: str) -> bool:
    media = content_type.split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def _encode_py(value: Any) -> tuple[int, bytes, str, list]:
    """The 2.9.1 encoder. `_encode` is native since 2.10.0 and calls this only
    for a `Response` whose content type is not a string, so the TypeError
    that names its type is this function's own."""
    if isinstance(value, Response):
        payload = value.body
        content_type = value.content_type
        status = value.status
        headers = _header_pairs(value.headers)
    else:
        payload, content_type, status, headers = value, "application/json", 200, []

    status = _check_status(status)
    # A content type passed as a header *is* the content type; sending it as
    # well would put two different content-type headers on one response.
    for name, v in headers:
        if name.lower() == "content-type":
            content_type = v
    headers = [(k, v) for k, v in headers if k.lower() != "content-type"]
    if not isinstance(content_type, str):
        raise TypeError(f"content_type must be a string, not {type(content_type).__name__}")
    _check_header_value("content-type", content_type)

    if payload is None:
        return status if status != 200 else 204, b"", content_type, headers
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return status, bytes(payload), content_type, headers
    if isinstance(payload, str) and not _is_json_type(content_type):
        # Text for a non-JSON type (HTML, XML, CSV, SVG …) is sent as written.
        return status, payload.encode("utf-8"), content_type, headers
    return status, _dumps(payload), content_type, headers


# `_encode(value) -> (status, body, content_type, headers)`, native since
# 2.10.0: byte-identical JSON from a Rust encoder that calls `_fallback`,
# `jsonable`, `_header_pairs`, `_check_status` and `_is_json_type` (looked up
# here, per call) wherever 2.9.1's rules are not plain JSON.
_encode = _core.encode_response


def _dumps(payload: Any) -> bytes:
    """JSON that every client can parse.

    The fast path is the stdlib encoder. It is redone through
    :func:`jsonable` only when the payload holds something strict JSON has no
    spelling for — NaN or an infinity (which the stdlib would write as the
    bare, invalid token ``NaN``) or a dict key that is not a string.
    """
    try:
        return json.dumps(payload, default=_fallback, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError) as e:
        text = str(e)
        if "Out of range float" not in text and "keys must be" not in text:
            raise
    return json.dumps(jsonable(payload), allow_nan=False).encode("utf-8")


def _fallback(obj: Any) -> Any:
    """Last-resort JSON encoding for types the stdlib encoder rejects.

    The rules, in order: an object's own hook (``__webcortex_json__``,
    pydantic's ``model_dump``, ``_asdict``, numpy's ``tolist``); enum members
    as their value; dataclasses as their fields; dates and times as ISO 8601
    (what the ``date-time`` schema format promises); ``timedelta`` as seconds;
    ``Decimal`` and ``UUID`` as strings; bytes as base64 (what the ``bytes``
    schema promises); sets, generators and other iterables as arrays; any
    other mapping as an object; then an object's public attributes; then
    ``str``.
    """
    # `webcortex.Image`, and anything else that knows its own wire form.
    hook = getattr(obj, "__webcortex_json__", None)
    if callable(hook):
        return hook()
    if isinstance(obj, type) or inspect.isroutine(obj) or inspect.ismodule(obj):
        # A class has `model_dump` and `__dict__` too, unbound; neither is
        # what the caller meant, and `vars(cls)` would publish its internals.
        return getattr(obj, "__qualname__", None) or str(obj)
    if isinstance(obj, enum.Enum):
        return obj.value
    for attr in ("model_dump", "dict", "_asdict", "tolist"):
        method = getattr(obj, attr, None)
        if callable(method):
            return method()
    if dataclasses.is_dataclass(obj):
        # Field by field, so slotted dataclasses (no `__dict__`) work, and
        # nested values go back through the encoder.
        return {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)}
    if isinstance(obj, (_dt.datetime, _dt.date, _dt.time)):
        return obj.isoformat()
    if isinstance(obj, _dt.timedelta):
        return obj.total_seconds()
    if isinstance(obj, (decimal.Decimal, uuid.UUID)):
        return str(obj)
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(obj)).decode("ascii")
    if isinstance(obj, (set, frozenset)):
        try:
            return sorted(obj)
        except TypeError:
            return list(obj)
    if isinstance(obj, Mapping):
        return dict(obj)
    if isinstance(obj, Iterable) and not isinstance(obj, (str, bytes)):
        return collect(obj)
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in vars(obj).items() if not k.startswith("_")}
    return str(obj)


def jsonable(value: Any) -> Any:
    """``value`` as plain JSON data: dicts with string keys, lists, strings,
    finite numbers, booleans and ``None``.

    Applies the :func:`_fallback` rules everywhere, maps NaN and the
    infinities to ``None`` (as JavaScript's ``JSON.stringify`` does), and
    refuses a reference cycle with ``ValueError`` rather than recursing until
    the stack runs out. Behaviour results go through this before they cross
    into Rust.
    """
    return _jsonable(value, set())


def _jsonable(value: Any, active: set[int]) -> Any:
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value) if math.isfinite(value) else None
    key = id(value)
    if key in active:
        raise ValueError("circular reference detected")
    active.add(key)
    try:
        if isinstance(value, dict):
            return {_json_key(k): _jsonable(v, active) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_jsonable(v, active) for v in value]
        converted = _fallback(value)
        if converted is value:
            return str(value)
        return _jsonable(converted, active)
    finally:
        active.discard(key)


def _json_key(key: Any) -> str:
    if isinstance(key, str):
        return key
    if key is None or isinstance(key, bool):
        return json.dumps(key)
    if isinstance(key, float) and not math.isfinite(key):
        return str(key)
    if isinstance(key, (int, float)):
        return json.dumps(key)
    plain = _jsonable(key, set())
    return plain if isinstance(plain, str) else json.dumps(plain)


class _HandlerExit(Exception):
    """A handler called ``sys.exit()`` or raised ``KeyboardInterrupt``.

    Re-raised as an ordinary exception so it fails that one request. Left as
    it is, it would escape the event loop and kill the worker thread that
    every later async request on that loop is queued on.
    """


async def _drain(value: Any) -> Any:
    """Await an awaitable, and collect an async iterator into a list."""
    if inspect.isawaitable(value):
        value = await value
    if hasattr(value, "__aiter__") and hasattr(value, "__anext__"):
        value = await acollect(value)
    return value


async def _run_async(coro_fn: Callable[[], Any], completer: Any = None) -> Any:
    token = _ABANDONED.set(getattr(completer, "abandoned", None))
    try:
        return await _drain(coro_fn())
    except (SystemExit, KeyboardInterrupt) as e:
        raise _HandlerExit(f"handler raised {type(e).__name__}({e})") from e
    finally:
        _ABANDONED.reset(token)


def _run_sync(handler: Callable[[Any], Any], req: Any, completer: Any = None) -> Any:
    # Reset afterwards: worker threads are reused, and a check left behind
    # would report the *next* call's caller as gone once this one finished.
    token = _ABANDONED.set(getattr(completer, "abandoned", None))
    try:
        try:
            result = handler(req)
        except (SystemExit, KeyboardInterrupt) as e:
            raise _HandlerExit(f"handler raised {type(e).__name__}({e})") from e
        # A sync callable can still hand back a coroutine — a decorator that
        # forgot to be async, a callable object with `async def __call__`. Run it
        # to completion here rather than serialising "<coroutine object …>".
        if inspect.isawaitable(result) or hasattr(result, "__aiter__"):
            result = asyncio.run(_drain(result))
        return result
    finally:
        _ABANDONED.reset(token)


def _settle_task(task: asyncio.Task, completer: Any) -> None:
    if task.cancelled():
        _fail(completer, "handler task was cancelled")
        return
    exc = task.exception()
    if exc is not None:
        _deliver_exception(exc, completer)
        return
    _deliver(task.result(), completer)


def _settle_future(future: Any, completer: Any) -> None:
    exc = future.exception()
    if exc is not None:
        _deliver_exception(exc, completer)
        return
    _deliver(future.result(), completer)


def _sync_task(handler: Callable[[Any], Any], req: Any, completer: Any) -> None:
    """One sync handler call on a pool thread, settled on that thread."""
    try:
        result = _run_sync(handler, req, completer)
    except BaseException as exc:  # what an executor's future would have held
        _deliver_exception(exc, completer)
        return
    _deliver(result, completer)


def _behaviour_task(run: Callable[[], Any], completer: Any) -> None:
    """One behaviour run on a behaviour thread, settled on that thread."""
    try:
        result = run()
    except BaseException as exc:
        _behaviour_failed(exc, completer)
        return
    _behaviour_result(result, completer)


def _encode_for(value: Any, completer: Any) -> tuple[int, bytes, str, list]:
    token = _ABANDONED.set(getattr(completer, "abandoned", None))
    try:
        return _encode(value)
    finally:
        _ABANDONED.reset(token)


def _deliver(value: Any, completer: Any) -> None:
    try:
        status, body, content_type, headers = _encode_for(value, completer)
    except HTTPError as e:
        # A generator past the result caps, or one whose caller went away.
        _deliver_exception(e, completer)
        return
    except Exception as e:
        # Logged in full; the client sees the traceback only when tracebacks
        # are explicitly exposed, as for an exception the handler raised.
        detail = traceback.format_exc()
        print(f"[webcortex] handler returned a value that cannot be sent:\n{detail}",
              file=sys.stderr, flush=True)
        _fail(completer, f"handler returned an unserialisable value:\n{detail}" if _EXPOSE_TRACEBACKS
              else f"handler returned a value that cannot be sent ({type(e).__name__})")
        return
    try:
        completer.complete(status, body, content_type, headers)
    except Exception:
        # The runtime refused the response (it re-checks status and headers).
        # Fail the request with the reason instead of leaving it to time out.
        detail = traceback.format_exc()
        print(f"[webcortex] response refused:\n{detail}", file=sys.stderr, flush=True)
        _fail(completer, detail if _EXPOSE_TRACEBACKS else "handler returned a response the server could not send")


# `_deliver(value, completer)`, native since 2.10.0: `_encode` under the
# completer's caller check, then `completer.complete(...)` (straight into the
# runtime for its own completer). Every failure is one of the functions below.
_deliver = _core.deliver  # noqa: F811


def _unsendable(exc: Exception, completer: Any) -> None:
    """`_deliver`: the handler's value could not be encoded."""
    # Logged in full; the client sees the traceback only when tracebacks are
    # explicitly exposed, as for an exception the handler raised.
    detail = "".join(traceback.format_exception(exc))
    print(f"[webcortex] handler returned a value that cannot be sent:\n{detail}",
          file=sys.stderr, flush=True)
    _fail(completer, f"handler returned an unserialisable value:\n{detail}" if _EXPOSE_TRACEBACKS
          else f"handler returned a value that cannot be sent ({type(exc).__name__})")


def _refused(exc: Exception, completer: Any) -> None:
    """`_deliver`: the runtime refused the response (it re-checks status and
    headers). Fail the request with the reason instead of leaving it to time out."""
    detail = "".join(traceback.format_exception(exc))
    print(f"[webcortex] response refused:\n{detail}", file=sys.stderr, flush=True)
    _fail(completer, detail if _EXPOSE_TRACEBACKS else "handler returned a response the server could not send")


def _deliver_exception(exc: BaseException, completer: Any) -> None:
    """Turn a handler exception into a response without leaking internals."""
    if isinstance(exc, HTTPError):
        # Deliberately raised by the application: the message is intended for
        # the caller, so it is safe to pass through.
        from .errors import error_body

        try:
            status = _check_status(exc.status if not isinstance(exc.status, str) else int(exc.status))
        except (TypeError, ValueError):
            print(f"[webcortex] HTTPError with invalid status {exc.status!r}; answering 500",
                  file=sys.stderr, flush=True)
            status = 500
        message = exc.message if isinstance(exc.message, str) else str(exc.message)
        body = error_body(status, message, exc.code, exc.hint)
        _deliver(Response(body, status, headers={"x-webcortex-error": body["error"]["code"]}),
                 completer)
        return

    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    # Always logged in full, so nothing is lost by not returning it.
    print(f"[webcortex] unhandled handler exception:\n{detail}", file=sys.stderr, flush=True)
    _fail(completer, detail if _EXPOSE_TRACEBACKS else "internal error")


def _settle_behaviour(future: Any, completer: Any) -> None:
    """Deliver a behaviour's return value, or its failure, from a future."""
    exc = future.exception()
    if exc is not None:
        _behaviour_failed(exc, completer)
        return
    _behaviour_result(future.result(), completer)


def _behaviour_failed(exc: BaseException, completer: Any) -> None:
    # A halt is the runtime stopping the behaviour on purpose (budget
    # exhausted, approval required). It is reported as a structured result
    # rather than a crash, because the caller usually wants to act on it.
    if type(exc).__name__ == "BehaviourHalted":
        try:
            completer.complete({"halted": True, "reason": str(exc)})
            return
        except Exception:
            traceback.print_exc()
            return
    if isinstance(exc, ResultTooLarge):
        _fail(completer, f"{exc.code}: {exc.message}")
        return
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    print(f"[webcortex] behaviour failed:\n{detail}", file=sys.stderr, flush=True)
    _fail(completer, detail if _EXPOSE_TRACEBACKS else "behaviour failed")


def _behaviour_result(value: Any, completer: Any) -> None:
    token = _ABANDONED.set(getattr(completer, "abandoned", None))
    try:
        completer.complete(jsonable(value))
    except (ResultTooLarge, _CallerGone) as e:
        _fail(completer, f"{e.code}: {e.message}")
    except Exception:
        detail = traceback.format_exc()
        print(f"[webcortex] behaviour returned an unconvertible value:\n{detail}",
              file=sys.stderr, flush=True)
        _fail(completer, detail if _EXPOSE_TRACEBACKS else
              "behaviour returned a value that could not be serialised")
    finally:
        _ABANDONED.reset(token)


def _fail(completer: Any, message: str) -> None:
    try:
        completer.fail(message)
    except Exception:  # pragma: no cover
        traceback.print_exc()
