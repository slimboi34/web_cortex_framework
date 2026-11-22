# ruff: noqa
"""ORACLE — test-only, never shipped.

Copied verbatim from WebCortex v2.9.1 (commit 5496e62):

* ``python/webcortex/_bridge.py`` — whole file;
* ``python/webcortex/app.py`` — ``_REQUEST_PARAM_NAMES``, ``_request_param``,
  ``_bind_handler``, ``_is_async_callable``, ``_make_binder``,
  ``_is_sequence_type``, ``_Missing``/``_MISSING``;
* ``python/webcortex/schema.py`` — ``coerce`` and everything it calls.

Why (PLAN §5, the equivalence strategy): 2.10.0 moves the per-request bridge
into Rust. The differential tests in ``tests/test_bridge_differential.py``
run random inputs through this frozen Python and through the current build and
require the same answers. Golden outputs alone would not cover random inputs.

Only imports were changed, so the module is self-contained: it never imports
``webcortex._bridge``, ``webcortex._core``, ``webcortex.app`` or
``webcortex.schema``. ``_deliver_exception`` imports ``error_body`` from
``webcortex.errors``; the binder calls this module's ``coerce``; and
``_bind_handler`` uses this module's ``Request`` and ``acollect``. Do not edit
the copied bodies: a fix belongs in the product, and the oracle documents
what 2.9.1 did.
"""

from __future__ import annotations

# ======================================================================
# python/webcortex/_bridge.py (v2.9.1), verbatim except one import
# ======================================================================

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

    Held by the Rust runtime for the life of the process; ``submit`` is called
    from tokio worker threads.
    """

    def __init__(self, handlers: Sequence[Callable[..., Any]], workers: int = 0) -> None:
        self._handlers = list(handlers)
        self._is_async = [inspect.iscoroutinefunction(h) for h in self._handlers]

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

    # Called from Rust.
    def submit(self, handler_id: int, request: dict, completer: Any, gate: Any = None) -> None:
        try:
            handler = self._handlers[handler_id]
        except IndexError:
            _fail(completer, f"no handler registered at index {handler_id}")
            return

        req = Request(request)

        if gate is not None:
            handler = _gated(handler, gate, completer, self._is_async[handler_id])

        if self._is_async[handler_id]:
            worker = self._loops[next(self._counter) % len(self._loops)]
            worker.submit(lambda: handler(req), completer)
        elif not self._threads.try_submit(lambda: _sync_task(handler, req, completer)):
            _deliver_exception(
                HTTPError(503, "the server is shutting down; the handler was not started", code="WC215"),
                completer)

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
            _fail(completer, f"no behaviour registered at index {handler_id}")
            return

        def run() -> Any:
            result = handler(ctx, payload)
            # `async def` behaviours: run to completion on this worker thread's
            # own loop (ctx.call blocks, so it cannot share a request loop).
            if inspect.isawaitable(result) or hasattr(result, "__aiter__"):
                result = asyncio.run(_drain(result))
            return result

        pool = self._behaviour_threads
        if not pool.try_submit(lambda: _behaviour_task(run, completer)):
            _fail(completer,
                  f"WC215: {pool.size} behaviour runs are already in progress, the most this "
                  "process runs at once; retry shortly (WEBCORTEX_MAX_BEHAVIOURS raises the limit)")

    def shutdown(self) -> None:
        for w in self._loops:
            w.shutdown()
        self._threads.shutdown()
        self._behaviour_threads.shutdown()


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


def _encode(value: Any) -> tuple[int, bytes, str, list]:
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


def _deliver_exception(exc: BaseException, completer: Any) -> None:
    """Turn a handler exception into a response without leaking internals."""
    if isinstance(exc, HTTPError):
        # Deliberately raised by the application: the message is intended for
        # the caller, so it is safe to pass through.
        from webcortex.errors import error_body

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


# ======================================================================
# python/webcortex/schema.py (v2.9.1): coerce and its helpers, verbatim
# ======================================================================

import binascii  # noqa: E402
import functools  # noqa: E402
import types  # noqa: E402
import typing  # noqa: E402

def _literal_value(value: Any) -> Any:
    """A `Literal`/`Enum` value as JSON: an enum member is its value."""
    if isinstance(value, enum.Enum):
        value = value.value
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return str(value)


def _is_typeddict(annotation: Any) -> bool:
    is_td = getattr(typing, "is_typeddict", None)
    if is_td and is_td(annotation):
        return True
    # typing_extensions.TypedDict (how PEP 728's closed=/extra_items= are
    # spelled before Python 3.15) has its own metaclass. Only consulted when
    # the app already imported it.
    te = sys.modules.get("typing_extensions")
    te_is_td = getattr(te, "is_typeddict", None)
    return bool(te_is_td and te_is_td(annotation))


def _class_hints(cls: Any, *, include_extras: bool = False) -> dict:
    """`get_type_hints`, falling back per field when one forward reference
    does not resolve (so the others still do).

    ``include_extras`` keeps ``Annotated``, ``Required``, ``NotRequired`` and
    ``ReadOnly``; the per-field fallback always keeps them (it evaluates the
    annotation text as written)."""
    try:
        return typing.get_type_hints(cls, include_extras=include_extras)
    except Exception:
        pass
    module = sys.modules.get(getattr(cls, "__module__", ""), None)
    globalns = dict(vars(module)) if module else {}
    globalns.setdefault(cls.__name__, cls)
    out: dict = {}
    for klass in reversed(getattr(cls, "__mro__", [cls])):
        for name, value in getattr(klass, "__annotations__", {}).items():
            out[name] = _resolve(value, globalns)
    return out


def _resolve(value: Any, globalns: dict) -> Any:
    # A quoted annotation under `from __future__ import annotations` is a
    # string of a string ("'int'"): evaluate until it is not a string.
    for _ in range(3):
        if isinstance(value, typing.ForwardRef):
            value = value.__forward_arg__
        if not isinstance(value, str):
            return value
        try:
            value = eval(value, globalns, {})  # what get_type_hints does
        except Exception:
            return value
    return value

def typeddict_fields(cls: Any) -> dict[str, tuple[Any, bool]]:
    """``{key: (annotation, required)}`` for a ``TypedDict``, qualifiers removed.

    ``cls.__required_keys__`` is wrong under ``from __future__ import
    annotations``: the qualifiers are still strings when the class is built,
    so ``NotRequired[str]`` counts as required in a total class and
    ``Required[int]`` as optional in a ``total=False`` one. The qualifiers
    are read here from the resolved hints instead. A key with neither
    qualifier is required when the class that declared it is total, which is
    the one thing ``__required_keys__`` does get right in that case.
    """
    hints = _class_hints(cls, include_extras=True)
    declared = getattr(cls, "__required_keys__", None)
    total = bool(getattr(cls, "__total__", True))
    out: dict[str, tuple[Any, bool]] = {}
    for name, annotation in hints.items():
        inner, qualifiers = _unwrap_typeddict_field(annotation)
        if "Required" in qualifiers:
            is_required = True
        elif "NotRequired" in qualifiers:
            is_required = False
        elif declared is not None:
            is_required = name in declared
        else:
            is_required = total
        out[name] = (inner, is_required)
    return out


_QUALIFIER_NAMES = ("Required", "NotRequired", "ReadOnly")


def _qualifier(origin: Any) -> str | None:
    """``"Required"``, ``"NotRequired"`` or ``"ReadOnly"`` when ``origin`` is
    that qualifier from ``typing`` or (when loaded) ``typing_extensions``."""
    if origin is None:
        return None
    for module in (typing, sys.modules.get("typing_extensions")):
        for name in _QUALIFIER_NAMES:
            if module is not None and getattr(module, name, None) is origin:
                return name
    return None


def _unwrap_typeddict_field(annotation: Any) -> tuple[Any, set[str]]:
    """``Annotated[Required[ReadOnly[int]], …]`` → ``(int, {"Required", "ReadOnly"})``.

    Metadata on ``Annotated`` is dropped; the schema never used it."""
    qualifiers: set[str] = set()
    for _ in range(8):
        origin = typing.get_origin(annotation)
        if origin is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
        elif (name := _qualifier(origin)) is not None:
            qualifiers.add(name)
            annotation = typing.get_args(annotation)[0]
        elif isinstance(annotation, str) and annotation.endswith("]") and \
                annotation.split("[", 1)[0].rsplit(".", 1)[-1] in _QUALIFIER_NAMES:
            # An annotation that never resolved (a typo elsewhere in it): its
            # qualifier is still readable, and the rest stays a string.
            head, rest = annotation.split("[", 1)
            qualifiers.add(head.rsplit(".", 1)[-1])
            annotation = rest[:-1]
        else:
            break
    return annotation, qualifiers


def type_hints(fn: Any) -> dict:
    """A callable's resolved annotations.

    When one forward reference cannot be resolved (a name imported only under
    ``TYPE_CHECKING``, a typo), the others are still resolved one by one:
    under ``from __future__ import annotations`` every annotation is a
    string, and giving up on all of them would silently stop ``id: int``
    from being coerced. An exotic annotation must not stop an app from
    booting either, so nothing here raises.
    """
    target = fn
    while isinstance(target, functools.partial):
        target = target.func
    if not (inspect.isroutine(target) or isinstance(target, type)) and callable(target):
        target = getattr(target, "__call__", target)  # a callable object: its __call__
    try:
        return typing.get_type_hints(target)
    except Exception:
        pass
    raw = getattr(target, "__annotations__", None) or {}
    globalns = getattr(inspect.unwrap(target), "__globals__", None)
    if globalns is None:
        globalns = getattr(getattr(target, "__func__", None), "__globals__", {})
    return {name: _resolve(value, globalns) for name, value in dict(raw).items()}


_TRUTHY = {"1", "true", "yes", "on"}
_FALSEY = {"0", "false", "no", "off"}


def coerce(value: Any, annotation: Any) -> Any:
    """Coerce a raw path/query string (or JSON body value) to the annotation.

    Path and query values arrive as strings; a handler annotated ``id: int``
    should receive an int, ``day: date`` a ``date``, ``colour: Colour`` the
    enum member, and ``items: list[Item]`` a list of ``Item``. Anything we
    cannot convert is passed through unchanged so the handler can decide
    what to do with it. Conversions never lose information: ``3.7`` is not
    an ``int``, ``2**53 + 1`` is not a ``float`` (no float equals it) and a
    JSON object is not a ``str``, so all three pass through.
    """
    try:
        return _coerce(value, annotation, 0)
    except (RecursionError, ArithmeticError, ValueError, TypeError):
        # A conversion that failed in a way no branch foresaw passes the value
        # through, as promised: through 2.9.0 an int past the float range
        # (OverflowError) or past the int/str digit limit (ValueError) made
        # any client's request a 500 before the handler ran.
        return value


def _coerce(value: Any, annotation: Any, depth: int) -> Any:
    if annotation is inspect.Parameter.empty or annotation is Any or value is None or depth > 32:
        return value

    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return _coerce(value, typing.get_args(annotation)[0], depth)
    supertype = getattr(annotation, "__supertype__", None)
    if supertype is not None:
        return _coerce(value, supertype, depth)

    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return _coerce(value, args[0], depth)
        return value

    if origin is typing.Literal:
        choices = typing.get_args(annotation)
        if any(value == c and type(value) is type(c) for c in choices):
            return value
        # A query string carries `1` for `Literal[1, 2]` as "1".
        for c in choices:
            if not isinstance(c, bool) and str(_literal_value(c)) == str(value):
                return c
        return value

    if annotation is bool:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in _TRUTHY:
            return True
        if text in _FALSEY:
            return False
        return value

    if annotation is str:
        if isinstance(value, str):
            return value
        # A number sent for a string field is still that number's text; an
        # object or a list is not, and repr() of it would be a made-up value.
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return str(value)
        return value

    if annotation is int:
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value) if value.is_integer() else value
        if isinstance(value, str):
            try:
                return int(value)
            except ValueError:
                return value
        return value

    if annotation is float:
        if isinstance(value, float):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            # Only a float that equals the int: 2**53 + 1 has none (it would
            # come out as 2**53), and 10**400 is past the float range.
            try:
                number = float(value)
            except OverflowError:
                return value
            return number if number == value else value
        if isinstance(value, str):
            try:
                number = float(value)
            except ValueError:
                return value
            # "nan" and "inf" parse, but no JSON Schema number is either.
            return number if math.isfinite(number) else value
        return value

    if isinstance(annotation, type):
        if issubclass(annotation, enum.Enum):
            return _coerce_enum(value, annotation)
        if annotation is _dt.datetime or annotation is _dt.date or annotation is _dt.time:
            if isinstance(value, annotation) and (annotation is not _dt.date
                                                  or not isinstance(value, _dt.datetime)):
                return value
            if isinstance(value, str):
                try:
                    return annotation.fromisoformat(value)
                except ValueError:
                    return value
            return value
        if annotation is uuid.UUID and isinstance(value, str):
            try:
                return uuid.UUID(value)
            except ValueError:
                return value
        if annotation is decimal.Decimal and isinstance(value, (str, int, float)) \
                and not isinstance(value, bool):
            try:
                number = decimal.Decimal(str(value))
            except decimal.InvalidOperation:
                return value
            return number if number.is_finite() else value
        if annotation is bytes and isinstance(value, str):
            # The schema advertises base64 for `bytes`.
            try:
                return base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError):
                return value

    args = typing.get_args(annotation)
    if origin in (list, set, frozenset) and isinstance(value, list):
        item = args[0] if args else Any
        items = [_coerce(v, item, depth + 1) for v in value]
        if origin is list:
            return items
        try:
            return origin(items)
        except TypeError:  # unhashable items
            return value
    if origin is tuple and isinstance(value, list):
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(_coerce(v, args[0], depth + 1) for v in value)
        if args and len(args) == len(value):
            return tuple(_coerce(v, a, depth + 1) for v, a in zip(value, args))
        return tuple(value) if not args else value
    if origin is dict and isinstance(value, dict) and len(args) == 2:
        return {k: _coerce(v, args[1], depth + 1) for k, v in value.items()}

    if dataclasses.is_dataclass(annotation) and isinstance(annotation, type) and isinstance(value, dict):
        hints = _class_hints(annotation)
        names = {f.name for f in dataclasses.fields(annotation) if f.init}
        if not set(value) <= names:
            return value
        try:
            return annotation(**{k: _coerce(v, hints.get(k, Any), depth + 1) for k, v in value.items()})
        except (TypeError, ValueError):
            return value

    if _is_typeddict(annotation) and isinstance(value, dict):
        fields = typeddict_fields(annotation)
        return {k: _coerce(v, fields[k][0], depth + 1) if k in fields else v
                for k, v in value.items()}

    return value


def _coerce_enum(value: Any, annotation: type) -> Any:
    if isinstance(value, annotation):
        return value
    try:
        return annotation(value)
    except (ValueError, TypeError):
        pass
    for member in annotation:  # type: ignore[attr-defined]
        if isinstance(value, str) and (member.name == value or str(member.value) == value):
            return member
    return value


# ======================================================================
# python/webcortex/app.py (v2.9.1): handler binding, verbatim except that
# `_schema.X` is this module's `X` and `_bridge_acollect` is `acollect`
# ======================================================================

_REQUEST_PARAM_NAMES = {"req", "request"}


def _request_param(fn: Callable) -> str | None:
    """Name of the parameter that should receive the Request, if any.

    Annotations are resolved first. Under `from __future__ import annotations`
    `r: Request` is the string "Request", which an identity check misses.
    """
    hints = type_hints(fn)
    for name in inspect.signature(fn).parameters:
        if name in _REQUEST_PARAM_NAMES or hints.get(name) in (Request, "Request"):
            return name
    return None


def _bind_handler(fn: Callable, request_param: str | None) -> Callable:
    """Wrap a user handler in the ``(Request) -> Any`` shape Rust dispatches to.

    Async-ness is preserved rather than papered over, because the dispatcher
    routes coroutine handlers and blocking handlers to different pools. An
    object whose ``__call__`` is ``async def`` counts as async, and an async
    generator's items are collected into the response list (bounded: WC406).
    """
    sig = inspect.signature(fn)
    hints = type_hints(fn)

    binder = _make_binder(sig, hints, request_param)
    # Positional-only parameters (`def f(a, /)`) cannot be passed by keyword.
    positional = [
        name for name, p in sig.parameters.items() if p.kind is inspect.Parameter.POSITIONAL_ONLY
    ]

    def call(req: Request) -> Any:
        kwargs = binder(req)
        args = [kwargs.pop(name) for name in positional]
        return fn(*args, **kwargs)

    name = getattr(fn, "__name__", None) or type(fn).__name__

    if inspect.isasyncgenfunction(fn) or inspect.isasyncgenfunction(getattr(fn, "__call__", None)):

        async def async_gen_handler(req: Request) -> Any:
            # Bounded: past the result caps it fails with WC406 and is closed.
            return await acollect(call(req), f"handler {name!r}")

        async_gen_handler.__name__ = name
        return async_gen_handler

    if _is_async_callable(fn):

        async def async_handler(req: Request) -> Any:
            return await call(req)

        async_handler.__name__ = name
        return async_handler

    def sync_handler(req: Request) -> Any:
        return call(req)

    sync_handler.__name__ = name
    return sync_handler


def _is_async_callable(fn: Any) -> bool:
    while isinstance(fn, functools.partial):
        fn = fn.func
    if inspect.iscoroutinefunction(fn):
        return True
    call = getattr(fn, "__call__", None)
    return not inspect.isroutine(fn) and inspect.iscoroutinefunction(call)


def _make_binder(
    sig: inspect.Signature, hints: dict, request_param: str | None
) -> Callable[[Request], dict]:
    params = [
        (name, hints.get(name, p.annotation), p.default)
        for name, p in sig.parameters.items()
        if p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]

    sequence_params = {name for name, annotation, _ in params if _is_sequence_type(annotation)}

    def bind(req: Request) -> dict:
        kwargs: dict[str, Any] = {}
        for name, annotation, default in params:
            if name == request_param:
                kwargs[name] = req
                continue
            if name in sequence_params and name not in req.params and name in req.query:
                # `tags: list[str]` gets every `?tags=` value, not just the last.
                raw = req.query_list(name)
            else:
                raw = req.get(name, _MISSING)
            if raw is _MISSING:
                if default is inspect.Parameter.empty:
                    raise HTTPError(422, f"missing required parameter {name!r}")
                kwargs[name] = default
                continue
            kwargs[name] = coerce(raw, annotation)
        return kwargs

    return bind


def _is_sequence_type(annotation: Any) -> bool:
    """True for ``list[X]``, ``tuple[X, ...]``, ``set[X]`` and their bare and
    optional forms: the annotations a repeated query key binds to."""
    import collections.abc
    import types
    import typing as _t

    origin = _t.get_origin(annotation)
    if origin is _t.Annotated:
        return _is_sequence_type(_t.get_args(annotation)[0])
    if origin in (_t.Union, types.UnionType):
        args = [a for a in _t.get_args(annotation) if a is not type(None)]
        return len(args) == 1 and _is_sequence_type(args[0])
    target = origin or annotation
    return target in (list, tuple, set, frozenset) or target in (
        collections.abc.Sequence, collections.abc.Set, collections.abc.MutableSequence,
    )


class _Missing:
    __slots__ = ()


_MISSING = _Missing()

