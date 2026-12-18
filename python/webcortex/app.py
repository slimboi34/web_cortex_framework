"""The WebCortex application object.

A WebCortex app is a *description*, not a server. Importing your `api.py` builds a
manifest; the Rust runtime then executes it. That separation is what lets whole
categories of route — queries, proxies, static responses — run without the
interpreter being involved in the request path at all.

The design rule throughout: if something can be declared, declare it, because
declared things are things Rust can execute and agents can read.
"""

from __future__ import annotations

import copy
import difflib
import functools
import inspect
import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from . import _core
from . import guard as _guard
from . import schema as _schema
from ._bridge import Dispatcher, HTTPError, Request, Response, default_worker_count, jsonable
from ._bridge import acollect as _bridge_acollect
from .contextpack import _derive_tool_name

__all__ = ["WebCortex", "Request", "Response", "HTTPError", "Resource"]

_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")

# Parameter names that mean "give me the whole request" rather than "bind this
# by name". Annotating the parameter `Request` works too.
_REQUEST_PARAM_NAMES = {"req", "request"}


@dataclass
class Resource:
    """A table exposed as a set of CRUD endpoints, executed entirely in Rust."""

    name: str
    table: str
    fields: dict[str, type]
    primary_key: str = "id"
    tools: bool = False
    route_ids: list[int] = field(default_factory=list)


REASONING_LEVELS = ("none", "low", "medium", "high")


DEFAULT_MAX_TOOL_CALLS = 2_000


def _loopback_url(url: str) -> bool:
    """True when ``url``'s host is this machine (localhost, 127.0.0.0/8, ::1), as the
    Rust registry decides it: only there may a key travel over plain http."""
    import ipaddress
    import urllib.parse

    try:
        host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").lower()
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return ip.is_loopback or bool(mapped and mapped.is_loopback)


def _tree_limits(max_tool_calls: Any, max_seconds: Any, who: str) -> dict:
    """``max_tool_calls`` / ``max_seconds`` checked, as the manifest takes them.

    Both bound a whole request tree and are set by its root, like
    ``token_budget``: every flow step, agent tool call, handoff and behaviour
    ``ctx.call`` counts against one allowance (WC407), and nothing new starts
    once the tree's seconds are up (WC408)."""
    if max_tool_calls is not None and (isinstance(max_tool_calls, bool) or not isinstance(max_tool_calls, int)
                                       or not 1 <= max_tool_calls <= 1_000_000):
        raise ValueError(f"{who}: max_tool_calls must be an integer from 1 to 1000000, or None, "
                         f"got {max_tool_calls!r}")
    if max_seconds is not None and (isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float))
                                    or not math.isfinite(max_seconds) or max_seconds <= 0):
        raise ValueError(f"{who}: max_seconds must be a positive number of seconds, or None, got {max_seconds!r}")
    out: dict = {"max_tool_calls": max_tool_calls}
    if max_seconds is not None:
        out["max_seconds"] = float(max_seconds)
    return out


def _reasoning(value: str | None, who: str) -> str | None:
    """`reasoning=` on an agent or behaviour: how hard the model may think before it answers.

    Sent as `reasoning_effort` to OpenAI-compatible providers (Ollama, vLLM, LM Studio,
    OpenAI); the Anthropic provider ignores it. `"none"` is the setting that makes a local
    thinking model (Qwen 3.5, Gemma 4, MiniCPM) answer in a second instead of a minute.
    """
    if value is None:
        return None
    if value not in REASONING_LEVELS:
        raise ValueError(f"{who}: reasoning must be one of {', '.join(REASONING_LEVELS)}, not {value!r}")
    return value


# Request-body fields the runtime owns; `options=` may not set or remove them.
RESERVED_OPTIONS = ("model", "messages", "tools", "tool_choice", "system", "stream")

# An Anthropic beta token: it becomes part of the `anthropic-beta` header, so
# nothing that could end the header (or start another one) is accepted.
_BETA = re.compile(r"[a-z0-9-]{1,64}")
# An `anthropic-version`: a date.
_API_VERSION = re.compile(r"\d{4}-\d{2}-\d{2}")


def _betas(value: Sequence[str] | None, who: str) -> list[str]:
    """Validate `betas=` and return a list: each token `[a-z0-9-]`, 1 to 64 characters."""
    if value is None:
        return []
    if isinstance(value, str):
        raise ValueError(f"{who}: betas must be a list of beta names, e.g. ['server-side-fallback-2026-07-01']")
    out = list(value)
    for token in out:
        if not isinstance(token, str) or not _BETA.fullmatch(token):
            raise ValueError(
                f"{who}: beta {token!r} may contain only a-z, 0-9 and '-' (1 to 64 characters), "
                f"e.g. 'server-side-fallback-2026-07-01'"
            )
    return out

# The tool an agent declared with `output=` answers through.
FINAL_TOOL = "final_answer"

# The most rows one page of a resource's list route returns.
MAX_PAGE_SIZE = 1000


def _options(value: dict | None, who: str) -> dict:
    """Validate `options=` on an agent, behaviour or provider and return a copy.

    Options are extra top-level fields for the provider's request body; a value of
    ``None`` removes a field the runtime would otherwise send. The fields the tool
    loop depends on (:data:`RESERVED_OPTIONS`) are refused here, at declaration.
    """
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(k, str) and k for k in value):
        raise ValueError(f"{who}: options must be a dict with string keys, e.g. {{'seed': 7}}")
    reserved = sorted(k for k in value if k in RESERVED_OPTIONS)
    if reserved:
        raise ValueError(
            f"{who}: option {reserved[0]!r} is managed by the runtime and cannot be set through "
            f"options (reserved: {', '.join(RESERVED_OPTIONS)})"
        )
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError) as e:
        raise ValueError(f"{who}: options must be JSON-serialisable ({e})") from None


def _output_schema(output: Any, who: str) -> dict | None:
    """`output=` on an agent: a JSON Schema dict, or a type to derive one from.

    The answer is delivered as a tool call, and a tool's arguments are an object on
    both wire formats, so the schema's top-level type must be ``"object"``: a
    dataclass, a ``TypedDict``, or a dict schema with ``"type": "object"``.

    A type is converted with :func:`webcortex.schema.output_schema_for`: its
    objects refuse undeclared keys, and a recursive type is described under
    ``$defs`` so every level of it is checked. A dict schema is used as given.
    """
    if output is None:
        return None
    schema = dict(output) if isinstance(output, dict) else _schema.output_schema_for(output)
    if schema.get("type") != "object":
        raise ValueError(
            f"{who}: output must describe a JSON object (a dataclass, a TypedDict, or a schema "
            f"with \"type\": \"object\"), got {output!r}; wrap a list or scalar in an object field"
        )
    return schema


def _inline_local_refs(schema: Any) -> Any:
    """``schema`` without ``$defs``, each local ``$ref`` a loose object.

    For a typed agent's route envelope, which embeds the answer's schema
    under ``data``. The envelope is advertisement (OpenAPI, the TypeScript
    client), and inside those documents ``#/$defs/...`` would point at their
    own root, where nothing is defined. The validated schema keeps its refs.
    """
    if isinstance(schema, list):
        return [_inline_local_refs(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return {"type": "object", "title": ref.rsplit("/", 1)[-1]}
    out: dict = {}
    for key, value in schema.items():
        if key == "$defs":
            continue
        if key in ("enum", "const", "default", "examples"):
            out[key] = value  # data, not schemas
        elif key in ("properties", "patternProperties") and isinstance(value, dict):
            out[key] = {name: _inline_local_refs(s) for name, s in value.items()}
        else:
            out[key] = _inline_local_refs(value)
    return out


def _typed_handoff_conflicts(agents: Sequence[dict]) -> list[str]:
    """Agents reachable by handoff from a typed agent that list a ``final_answer`` tool.

    After a handoff the specialist is offered the typed agent's ``final_answer``
    tool too, so a route of that name in its ``tools=`` would be a second tool
    with the same name: providers refuse the request, and the route could never
    run (the runtime takes every ``final_answer`` call as the answer).
    """
    by_name = {a["name"]: a for a in agents}
    problems: list[str] = []
    for root in agents:
        if root.get("output_schema") is None:
            continue
        seen = {root["name"]}
        chain = {root["name"]: [root["name"]]}
        pending = [root["name"]]
        while pending:
            current = pending.pop(0)
            for target in by_name.get(current, {}).get("handoffs", []):
                if target in seen or target not in by_name:
                    continue  # an undeclared target is the runtime's boot error
                seen.add(target)
                chain[target] = [*chain[current], target]
                pending.append(target)
                if FINAL_TOOL in by_name[target].get("tools", []):
                    problems.append(
                        f"agent {target!r} lists the tool {FINAL_TOOL!r}, but it is reached by handoff "
                        f"({' -> '.join(chain[target])}) from agent {root['name']!r}, which declares "
                        f"output=, so {FINAL_TOOL!r} is taken by the typed answer; give the route "
                        f"another tool_name"
                    )
    return problems


class WebCortex:
    def __init__(
        self,
        name: str,
        *,
        description: str = "",
        version: str = "0.1.0",
        database: str | None = None,
        host: str = "127.0.0.1",
        port: int = 8000,
        workers: int | None = None,
        control_prefix: str = "/_webcortex",
        templates: str | None = None,
        request_timeout: int = 30,
        agent_timeout: int = 600,
        shutdown_timeout: int = 25,
        start_halted: bool = False,
        max_connections: int = 10_000,
        api_key_header: str = "x-api-key",
        allowed_hosts: Sequence[str] | None = None,
        tool_max_output: int = 1_048_576,
        tool_max_concurrent: int = 8,
        audit: str | None = None,
    ) -> None:
        """Describe an application.

        ``api_key_header`` names the request header an API key is read from
        (``x-api-key`` by default). It must be a valid header name and is
        matched case-insensitively; ``authorization``, ``cookie`` and other
        headers that clients, browsers or proxies already use for something
        else are refused with ``ValueError``.

        ``allowed_hosts`` turns on the Host check for a loopback bind: a
        request whose ``Host`` is not ``localhost``, ``127.0.0.1``, ``[::1]``
        or one of these names is refused (WC731), which is what stops a page
        that rebinds its own name to 127.0.0.1. A ``ToolServer`` always checks.

        ``tool_max_output`` (bytes of a tool's encoded result, 1 MiB) and
        ``tool_max_concurrent`` (tool calls at once, 8) bound every tool on the
        agent surfaces (MCP and the agent CLI); a tool may set its own
        ``max_output``. ``audit`` is a JSONL audit-log path (``"-"`` for stderr).
        """
        self.name = name
        self.description = description
        self.version = version
        self.database = database
        self.host = host
        self.port = port
        self.workers = _check_workers(workers)
        self.control_prefix = control_prefix
        self.templates_dir = templates
        self.request_timeout = request_timeout
        self.agent_timeout = agent_timeout
        self.shutdown_timeout = shutdown_timeout
        # Open connections (WebSockets included) past which new ones get a 503.
        # 0 removes the cap.
        self.max_connections = _positive_int("WebCortex", "max_connections", max_connections, allow_zero=True)
        # Boot with the emergency stop engaged: a machine that moves should
        # wait for an operator after a restart, not resume on its own.
        self.start_halted = bool(start_halted)

        # Security posture. Every one of these defaults to the safe setting;
        # relaxing it is what costs a line of code, not tightening it.
        self._auth: dict = {
            "api_keys": {},
            "api_key_header": _api_key_header(api_key_header),
            "jwt": None,
            "anonymous_scopes": [],
        }
        self._cors: dict | None = None
        self._rate_limit: dict | None = None
        self._security_headers: dict = {"enabled": True}

        self._routes: list[dict] = []
        self._handlers: list[Callable] = []
        self._upstreams: dict[str, dict] = {}
        self._agents: list[dict] = []
        self._behaviours: list[dict] = []
        self._flows: list[dict] = []
        self._swarms: list[dict] = []
        self._contexts: list[dict] = []
        self._memories: list[dict] = []
        self._devices: list[dict] = []
        self._watchers: list[dict] = []
        self._models: dict = {"aliases": {}, "providers": {}, "pricing": {}, "options": {}}
        self._tracing: dict = {"enabled": True}
        self._evals: list = []
        self._resources: list[Resource] = []
        self._mcp: dict = {}
        self._mcp_resources: list[dict] = []
        self._mcp_prompts: list[dict] = []
        self._schema_sql: list[str] = []
        self._next_id = 0

        # Tool servers (2.11): what tool code may reach, through the guard
        # helpers, and the limits on every tool call. A plain app enforces
        # through the helpers only; a ToolServer is strict.
        self._policy = _guard.Policy(enforce="helpers")
        self._capabilities_called = False
        self._tools_only = False
        self._package: dict | None = None
        self._upstream_handles: dict[str, Any] = {}
        self._guard_notes: list[dict] = []
        # The functions behind tools, resources and prompts: what `check` lints.
        self._surface_functions: list[Callable] = []
        self._allowed_hosts = _allowed_hosts(allowed_hosts)
        self._tool_max_output = _positive_int("WebCortex", "tool_max_output", tool_max_output)
        self._tool_max_concurrent = _positive_int("WebCortex", "tool_max_concurrent", tool_max_concurrent)
        if audit is not None and (not isinstance(audit, str) or not audit):
            raise ValueError("WebCortex: audit= is a file path, or '-' for stderr")
        self._audit_path = audit
        # The module that declared the app: what `mcp install` launches.
        import sys as _sys

        self._module = _sys._getframe(1).f_globals.get("__name__")

        # A default root route is added at manifest time *only* if the app did
        # not define its own. Registering it here instead would make `/` the one
        # path a user could never claim.

    # ------------------------------------------------------------------
    # Route registration
    # ------------------------------------------------------------------

    def _alloc_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    def _add_route(
        self,
        method: str,
        path: str,
        op: dict,
        *,
        summary: str = "",
        description: str = "",
        input_schema: dict | None = None,
        output_schema: dict | None = None,
        tool: bool = False,
        tool_name: str | None = None,
        read_only: bool | None = None,
        idempotent: bool | None = None,
        scopes: Sequence[str] = (),
        approval: str = "never",
        actuator: bool = False,
        title: str | None = None,
        destructive: bool | None = None,
        open_world: bool | None = None,
        examples: Sequence[dict] | None = None,
        resource: str | None = None,
        timeout: float | None = None,
        max_output: int | None = None,
        on_overflow: str = "error",
        untrusted: bool | str | None = None,
        audit_args: str = "digest",
    ) -> int:
        method = method.upper()
        if method not in _HTTP_METHODS:
            raise ValueError(f"unsupported HTTP method {method!r}")
        if not path.startswith("/"):
            raise ValueError(f"route path must start with '/': {path!r}")

        if read_only is None:
            read_only = method in ("GET", "HEAD", "OPTIONS")
        if idempotent is None:
            idempotent = method in ("GET", "HEAD", "OPTIONS", "PUT", "DELETE")

        rid = self._alloc_id()
        self._routes.append(
            {
                "id": rid,
                "method": method,
                "path": path,
                "op": op,
                "summary": summary,
                "description": description,
                "input_schema": input_schema,
                "output_schema": output_schema or None,
                "tool": {
                    "expose": bool(tool),
                    "name": tool_name,
                    "read_only": read_only,
                    "idempotent": idempotent,
                    "scopes": [],
                    **_tool_extras(f"{method} {path}", title, destructive, open_world, examples),
                },
                "scopes": list(scopes),
                "approval": approval,
                "actuator": bool(actuator),
                **_call_limits(f"{method} {path}", timeout, max_output, on_overflow, untrusted, audit_args),
            }
        )
        if resource is not None:
            if method != "GET":
                raise ValueError(f"route {method} {path}: resource= needs a GET route (a resource is read)")
            self._mcp_resources.append({
                "uri": _resource_uri(resource, f"route {method} {path}"),
                "name": tool_name or _derive_tool_name(method, path),
                "title": title or summary,
                "description": description,
                "mime_type": "application/json",
                "route_id": rid,
            })
        return rid

    def route(
        self,
        method: str,
        path: str,
        *,
        tool: bool = False,
        tool_name: str | None = None,
        read_only: bool | None = None,
        idempotent: bool | None = None,
        scopes: Sequence[str] = (),
        approval: str = "never",
        actuator: bool = False,
        summary: str = "",
        description: str = "",
        title: str | None = None,
        destructive: bool | None = None,
        open_world: bool | None = None,
        examples: Sequence[dict] | None = None,
        resource: str | None = None,
        timeout: float | None = None,
        max_output: int | None = None,
        on_overflow: str = "error",
        untrusted: bool | str | None = None,
        audit_args: str = "digest",
    ) -> Callable:
        """Register a Python handler.

        The handler may take a `Request`, or it may declare its inputs as typed
        parameters and let the framework bind them by name:

            @app.get("/books/{id}")
            def get_book(id: int) -> Book: ...

        The second form is preferred, because the signature then doubles as the
        tool schema an agent sees.

        `actuator=True` marks a handler that acts on the physical world — a
        motor, a valve, a relay. It refuses to run while the emergency stop is
        engaged (`POST /_webcortex/halt`, or `webcortex halt`), whoever calls
        it and however: HTTP, an agent, a behaviour, a flow or MCP. Pair it
        with `approval="required"` when a human should see each move first.

        Agent surfaces (MCP and the agent CLI) read four more, all optional:
        `title` (a human name), `destructive` (whether a call may destroy
        something; undeclared, a tool that is not read-only counts as
        destructive and the CLI asks for ``--yes``), `open_world` (MCP
        ``openWorldHint``) and `examples` (argument objects shown in CLI help
        and AGENTS.md). `resource="notes://{id}"` also offers a GET route as
        an MCP resource at that URI or level-1 template, whose variables are
        the route's path parameters. `description` replaces the docstring.

        Limits on a tool call (MCP and the agent CLI): `timeout` (seconds;
        default the app's `request_timeout`), `max_output` (bytes of the
        encoded result; default `tool_max_output`, 1 MiB) and `on_overflow`
        (`"error"`, WC716, or `"truncate"`, which cuts a string or a list and
        marks the result truncated). `untrusted` marks results as content
        from outside the server's control (`True`, or `"wrap"` to fence the
        text block; default: `open_world`). `audit_args="redacted"` writes the
        argument values, redacted, to the audit log (default: their digest).
        """

        def decorator(fn: Callable) -> Callable:
            path_params = _path_params(path)
            wants_request = _request_param(fn)
            skip = {wants_request} if wants_request else set()
            input_schema, output_schema = _schema.schema_from_signature(fn, path_params, skip)

            handler_index = len(self._handlers)
            # A tool's (or resource's) handler runs inside the guard's call
            # context: the deadline and output cap its helpers obey, and the
            # strict-mode scope. functools.wraps keeps the signature the
            # binder reads; the native dispatcher calls the wrapper.
            target = _in_call_context(self, fn, timeout, max_output) if tool or resource is not None else fn
            if tool or resource is not None:
                self._surface_functions.append(fn)
            self._handlers.append(_bind_handler(target, wants_request))

            doc = description or inspect.getdoc(fn) or ""
            self._add_route(
                method,
                path,
                {"kind": "python", "handler": handler_index},
                summary=summary or doc.split("\n", 1)[0],
                description=doc,
                input_schema=input_schema,
                output_schema=output_schema,
                tool=tool,
                tool_name=tool_name,
                read_only=read_only,
                idempotent=idempotent,
                scopes=scopes,
                approval=approval,
                actuator=actuator,
                title=title,
                destructive=destructive,
                open_world=open_world,
                examples=examples,
                resource=resource,
                timeout=timeout,
                max_output=max_output,
                on_overflow=on_overflow,
                untrusted=untrusted,
                audit_args=audit_args,
            )
            return fn

        return decorator

    def get(self, path: str, **kw: Any) -> Callable:
        return self.route("GET", path, **kw)

    def post(self, path: str, **kw: Any) -> Callable:
        return self.route("POST", path, **kw)

    def put(self, path: str, **kw: Any) -> Callable:
        return self.route("PUT", path, **kw)

    def patch(self, path: str, **kw: Any) -> Callable:
        return self.route("PATCH", path, **kw)

    def delete(self, path: str, **kw: Any) -> Callable:
        return self.route("DELETE", path, **kw)

    # ------------------------------------------------------------------
    # Agent surfaces: MCP tools, resources, prompts, and the agent CLI
    # ------------------------------------------------------------------

    def tool(
        self,
        name: str | Callable | None = None,
        *,
        description: str = "",
        title: str | None = None,
        read_only: bool | None = None,
        idempotent: bool | None = None,
        destructive: bool | None = None,
        open_world: bool | None = None,
        scopes: Sequence[str] = (),
        approval: str = "never",
        actuator: bool = False,
        examples: Sequence[dict] | None = None,
        expose_at: str | None = None,
        timeout: float | None = None,
        max_output: int | None = None,
        on_overflow: str = "error",
        untrusted: bool | str | None = None,
        audit_args: str = "digest",
    ) -> Callable:
        """Declare a function as a tool: an MCP tool, an agent CLI command and
        an HTTP endpoint (``POST /tools/<name>``, or ``expose_at``).

        Exactly ``@app.post(path, tool=True, tool_name=name, ...)``; the name
        defaults to the function's. A POST tool that does not say otherwise
        counts as destructive, so the CLI asks for ``--yes``: declare
        ``destructive=False`` for one that only adds, or ``read_only=True``.

        Example::

            @app.tool("search_notes", read_only=True, examples=[{"query": "invoice"}])
            def search_notes(query: str, limit: int = 10) -> list[Note]:
                \"\"\"Search note titles and bodies.\"\"\"
        """

        def decorator(fn: Callable) -> Callable:
            tool_name = name if isinstance(name, str) else fn.__name__
            path = expose_at or f"/tools/{tool_name}"
            return self.route(
                "POST", path, tool=True, tool_name=tool_name, description=description, title=title,
                read_only=read_only, idempotent=idempotent, destructive=destructive, open_world=open_world,
                scopes=scopes, approval=approval, actuator=actuator, examples=examples, timeout=timeout,
                max_output=max_output, on_overflow=on_overflow, untrusted=untrusted, audit_args=audit_args,
            )(fn)

        if callable(name):
            return decorator(name)
        return decorator

    def mcp_resource(
        self,
        uri: str,
        *,
        name: str | None = None,
        title: str = "",
        description: str = "",
        mime_type: str = "application/json",
        scopes: Sequence[str] = (),
        expose_at: str | None = None,
        untrusted: bool | str = True,
        max_output: int | None = None,
        timeout: float | None = None,
    ) -> Callable:
        """Offer a function's result as an MCP resource.

        ``uri`` is a fixed URI (``notes://recent``) or an RFC 6570 level-1
        template (``notes://{id}``) whose variables are the function's
        parameters. It is served by an ordinary GET route,
        ``/resources/<name>[/{param}...]`` (or ``expose_at``), held to
        ``scopes`` like any route. Returning ``str`` gives text, ``bytes`` a
        blob, anything else JSON. The ``webcortex://`` scheme is reserved.
        A resource's contents are marked untrusted unless ``untrusted=False``.

        Example::

            @app.mcp_resource("notes://recent", title="Recent notes", scopes=["notes:read"])
            def recent() -> list[Note]:
                \"\"\"The ten most recently edited notes.\"\"\"
        """
        checked_uri = _resource_uri(uri, f"mcp_resource({uri!r})")
        variables = re.findall(r"\{([^{}]*)\}", checked_uri)

        def decorator(fn: Callable) -> Callable:
            self._surface_functions.append(fn)
            res_name = name or fn.__name__
            if not re.fullmatch(r"[A-Za-z0-9_-]+", res_name or ""):
                raise ValueError(f"mcp_resource({uri!r}): name {res_name!r} may contain only letters, "
                                 "digits, '_' and '-'")
            request_param = _request_param(fn)
            params = [p for p in inspect.signature(fn).parameters if p != request_param]
            if sorted(params) != sorted(variables):
                raise ValueError(
                    f"mcp_resource({uri!r}): the template's variables {sorted(variables)} must be exactly "
                    f"the parameters of {fn.__name__}() {sorted(params)}")
            path = expose_at or (f"/resources/{res_name.replace('_', '-')}"
                                 + "".join(f"/{{{v}}}" for v in variables))
            self.route("GET", path, scopes=scopes, description=description, title=title or None,
                       read_only=True, untrusted=untrusted, max_output=max_output,
                       timeout=timeout)(_resource_handler(_in_call_context(self, fn, timeout, max_output),
                                                          mime_type))
            route = self._routes[-1]
            self._mcp_resources.append({
                "uri": checked_uri,
                "name": res_name,
                "title": title,
                "description": route["description"],
                "mime_type": mime_type,
                "route_id": route["id"],
            })
            return fn

        return decorator

    def mcp_prompt(
        self,
        name: str | Callable | None = None,
        *,
        title: str = "",
        description: str = "",
        scopes: Sequence[str] = (),
        expose_at: str | None = None,
    ) -> Callable:
        """Offer a function as an MCP prompt template.

        Every parameter must be a ``str`` (MCP prompt arguments are strings).
        Return a ``str`` (one user message) or a list of
        ``{"role": "user" | "assistant", "content": str}``. Served by
        ``POST /prompts/<name>`` (or ``expose_at``), held to ``scopes``.

        Example::

            @app.mcp_prompt("summarise_note", title="Summarise a note")
            def summarise_note(id: str, style: str = "short") -> str:
                return f"Read notes://{id} and summarise it in a {style} paragraph."
        """

        def decorator(fn: Callable) -> Callable:
            self._surface_functions.append(fn)
            prompt_name = name if isinstance(name, str) else fn.__name__
            if not re.fullmatch(r"[A-Za-z0-9_-]+", prompt_name or ""):
                raise ValueError(f"mcp_prompt: name {prompt_name!r} may contain only letters, digits, '_' and '-'")
            hints = _schema.type_hints(fn)
            arguments = []
            for pname, p in inspect.signature(fn).parameters.items():
                annotation = hints.get(pname, p.annotation)
                if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) \
                        or not _is_str_annotation(annotation):
                    raise ValueError(
                        f"mcp_prompt {prompt_name!r}: parameter {pname!r} must be annotated str "
                        "(MCP prompt arguments are strings)")
                arguments.append({"name": pname, "description": "",
                                  "required": p.default is inspect.Parameter.empty})
            path = expose_at or f"/prompts/{prompt_name.replace('_', '-')}"
            self.route("POST", path, scopes=scopes, description=description, title=title or None,
                       read_only=True)(_in_call_context(self, fn, None, None))
            route = self._routes[-1]
            self._mcp_prompts.append({
                "name": prompt_name,
                "title": title,
                "description": route["description"],
                "arguments": arguments,
                "route_id": route["id"],
            })
            return fn

        if callable(name):
            return decorator(name)
        return decorator

    def mcp(
        self,
        *,
        instructions: str | None = None,
        page_size: int = 200,
        builtins: bool = True,
        output_schemas: bool = True,
        mount: str | None = None,
    ) -> None:
        """Server-level MCP settings.

        ``instructions`` is what the server tells a client about itself
        (default: the app's description). ``page_size`` bounds each page of
        the list methods. ``builtins=False`` hides the ``webcortex_*`` tools.
        ``output_schemas=False`` stops advertising and enforcing each tool's
        ``outputSchema`` (a result that does not match is otherwise WC326).
        ``mount="/mcp"`` serves the same endpoint at a second path.
        """
        self._mcp = {
            "instructions": instructions or "",
            "page_size": _positive_int("mcp", "page_size", page_size),
            "builtins": bool(builtins),
            "output_schemas": bool(output_schemas),
            "mount": mount,
        }

    def _mcp_settings(self) -> dict:
        return {"instructions": "", "page_size": 200, "builtins": True, "output_schemas": True,
                "mount": None, **self._mcp}

    def cli(self, argv: Sequence[str] | None = None, *, prog: str | None = None) -> int:
        """Run this app's own agent CLI and return the exit status.

        Give it a console script (``[project.scripts] notes = "api:main"``)
        whose ``main`` is ``raise SystemExit(app.cli())``. Every tool becomes
        a command with flags from its schema; output is one JSON document off
        a TTY; exit codes are stable. See ``docs/agent-cli.md``.
        """
        from . import agentcli

        return agentcli.main(self, list(argv) if argv is not None else None, prog=prog)

    # ------------------------------------------------------------------
    # Declarative routes — these never enter the interpreter at request time
    # ------------------------------------------------------------------

    def agent_tools(self, **kw: Any) -> "Any":
        """The app's tools for a model loop you run yourself (2.11): your Anthropic or
        OpenAI SDK client, your key, this app's checks.

            with app.agent_tools(scopes=["read"], read_only=True) as tools:
                reply = client.messages.create(..., tools=tools.tool_schemas("anthropic"))
                results = tools.execute_tool_calls(reply.content)

        Keyword arguments are :class:`webcortex.agenttools.AgentTools`'s: ``scopes`` (or
        ``key`` / ``token``), ``allow``, ``read_only``, ``confirm``, ``max_tool_calls``.
        Use it as a context manager: it holds the app built in this process."""
        from .agenttools import AgentTools

        return AgentTools(self, **kw)

    def _default_tools(self, kw: dict) -> "Any":
        key = json.dumps({k: (sorted(v) if isinstance(v, (list, tuple, set, frozenset)) else
                              (id(v) if callable(v) else v)) for k, v in sorted(kw.items())}, default=str)
        cache = self.__dict__.setdefault("_agent_tools_cache", {})
        if key not in cache:
            import atexit

            tools = self.agent_tools(**kw)
            atexit.register(tools.close)
            cache[key] = tools
        return cache[key]

    def tool_schemas(self, format: str = "anthropic", **kw: Any) -> list[dict]:
        """The tools a model may call, as ``format`` (``"anthropic"``, ``"openai"`` or
        ``"mcp"``) wants them; see :meth:`agent_tools` for the keywords. Approval-gated
        tools are never offered, and nothing a caller's scopes do not reach."""
        return self._default_tools(kw).tool_schemas(format)

    def execute_tool_call(self, call: Any, *, format: str | None = None, **kw: Any) -> dict:
        """Run a tool call a model returned (an Anthropic ``tool_use`` block, an OpenAI
        tool call, or ``{"name", "arguments"}``) through this app's checks, and return the
        result block to send back. Pass the same keywords as to :meth:`tool_schemas`."""
        return self._default_tools(kw).execute_tool_call(call, format=format)

    def static(self, method: str, path: str, body: Any, *, status: int = 200, **kw: Any) -> int:
        """A constant response, serialised once at boot.

        `body` is encoded by the same rules as a handler's return value (a
        dataclass, a set, a datetime …), at declaration, so a body JSON
        cannot carry fails here rather than when the manifest is built.
        """
        return self._add_route(
            method, path, {"kind": "static", "status": status, "body": jsonable(body)}, **kw
        )

    def query(
        self,
        method: str,
        path: str,
        sql: str,
        *,
        params: Sequence[str] = (),
        returns: str = "many",
        **kw: Any,
    ) -> int:
        """Bind a route directly to SQL.

        `params` names the values bound to each `?` in order; each is resolved
        from the path, then the query string, then the JSON body. The request
        never reaches Python, so this is the fastest kind of route WebCortex has.

        Without an explicit `input_schema=`, one is derived from `params`, so
        the tool an agent sees names its arguments: one property per distinct
        name (``@principal`` and other ``@`` names are bound by the runtime and
        left out), required when it is a ``{name}`` in the path. A name that
        is a field of a resource whose table the SQL names gets that field's
        type; otherwise a path or query-string value is a string, and a body
        value of a POST, PUT or PATCH may be any JSON value. `description`
        defaults to `summary`, else the first line of the SQL.
        """
        if returns not in ("many", "one", "affected"):
            raise ValueError("returns must be 'many', 'one', or 'affected'")
        if not self.database:
            raise ValueError(
                f"query route {method} {path} needs a database; "
                "pass database=... to WebCortex()"
            )
        if kw.get("input_schema") is None:
            kw["input_schema"] = self._query_input_schema(method, path, sql, params)
        if not kw.get("description"):
            first_line = next((line.strip() for line in sql.strip().splitlines() if line.strip()), "")
            kw["description"] = kw.get("summary") or first_line
        return self._add_route(
            method,
            path,
            {"kind": "query", "sql": sql, "params": list(params), "returns": returns},
            **kw,
        )

    def _query_input_schema(self, method: str, path: str, sql: str, params: Sequence[str]) -> dict:
        """The tool schema a query route advertises when it was given none."""
        in_path = set(_path_params(path))
        has_body = method.upper() in ("POST", "PUT", "PATCH")
        # Field types of the resources this SQL reads or writes, where every
        # such resource agrees on a name's type.
        known: dict[str, dict] = {}
        clashes: set[str] = set()
        for res in self._resources:
            if not re.search(rf"(?<![\w.]){re.escape(res.table)}(?!\w)", sql, re.IGNORECASE):
                continue
            for field_name, typ in res.fields.items():
                schema = _schema.json_schema_for(typ)
                if field_name in known and known[field_name] != schema:
                    clashes.add(field_name)
                known.setdefault(field_name, schema)
        props: dict[str, dict] = {}
        for name in params:
            if not isinstance(name, str) or name.startswith("@") or name in props:
                continue
            if name in known and name not in clashes and known[name]:
                props[name] = dict(known[name])
            elif name in in_path or not has_body:
                props[name] = {"type": "string"}
            else:
                props[name] = {}  # a JSON body value of any type binds
        schema: dict = {"type": "object", "properties": props}
        required = [n for n in props if n in in_path]
        if required:
            schema["required"] = required
        return schema

    # ------------------------------------------------------------------
    # Tool servers: capabilities, through the guard helpers
    # ------------------------------------------------------------------

    def _declaring(self, who: str) -> None:
        """Capabilities are declared at module level, never from inside a tool call."""
        if _guard._core._SCOPE.get() is not None:
            raise _guard.GuardError("policy", "declared_in_call", f"{who} was called inside a tool call; declare "
                                                                  "capabilities at module level, next to the app")

    def capabilities(self, *, strict: bool | None = None) -> None:
        """How declared capabilities are enforced.

        ``strict=True`` adds the strict-mode tripwire (a Python audit hook) to
        the guard helpers: during a tool call, a connection, a program or a
        file write the app does not declare is refused (WC719) even when the
        code bypasses the helpers. It is a tripwire, not a sandbox: ctypes, a C
        extension or a child process can step around it. ``False`` leaves
        enforcement to the helpers. The default is strict on a ``ToolServer``
        and helpers-only on a plain app. Environment variables cannot loosen
        it. Called at most once.
        """
        self._declaring("app.capabilities()")
        if self._capabilities_called:
            raise ValueError("app.capabilities() is called once, at module level")
        self._capabilities_called = True
        if strict is not None:
            if not isinstance(strict, bool):
                raise ValueError("app.capabilities(strict=...) takes True or False")
            self._policy.enforce = "strict" if strict else "helpers"

    def secret(self, name: str, *, required: bool = True, min_length: int = 8) -> _guard.Secret:
        """A secret the server needs, by name: read from the environment
        variable ``name`` (or the file named by ``name_FILE``) and never
        printed. Its value is scrubbed from every result, error and log line,
        and the name (never the value) is listed in the manifest, in install
        entries and by ``doctor``. Pass it to ``app.upstream(..., bearer=)``.
        A required secret that is missing fails the call that needs it with
        WC106 (exit 8 from the CLI).
        """
        self._declaring("app.secret()")
        existing = self._policy.secrets.get(name)
        if existing is not None:
            if (existing.required, existing.min_length) != (bool(required), int(min_length)):
                raise ValueError(f"app.secret({name!r}) is already declared with other options")
            return existing
        try:
            secret = _guard.AppSecret(name, required=required, min_length=min_length)
        except _guard.GuardError as e:
            raise ValueError(f"app.secret: {e.message}") from None
        self._policy.secrets[name] = secret
        return secret

    def files(self, name: str, path: Any, *, write: bool = False, max_bytes: int = 1_048_576,
              symlinks: bool = False, create: bool = False, hardlinks: bool = False) -> _guard.Root:
        """A directory tools may use, by name: ``data = app.files("data",
        "~/acme-data")``, then ``data.read_text("notes/today.md")``.

        Names are relative (no ``..``, no absolute paths) and opened one
        component at a time without following links, regular files only, up to
        ``max_bytes`` (open streams too, and a file that grows while read).
        Read-only unless ``write=True``. ``symlinks=True`` follows links whose
        every hop stays inside. A file with other hard links is refused unless
        ``hardlinks=True`` (it may be a file outside the root). ``create=True``
        makes the directory (0700) if it is missing.
        """
        self._declaring("app.files()")
        if name in self._policy.roots:
            raise ValueError(f"app.files({name!r}) is declared twice")
        try:
            root = _guard.Root(name, path, write=write, max_bytes=_positive_int("files", "max_bytes", max_bytes),
                               symlinks=symlinks, create=create, hardlinks=hardlinks)
        except _guard.GuardError as e:
            raise ValueError(f"app.files: {e.message}") from None
        self._policy.roots[name] = root
        return root

    def program(self, name: str, path: str | None = None) -> _guard.Program:
        """A program tools may run: ``git = app.program("git")``, then
        ``git.run("log", "--oneline", "-n", "5")``. The executable is found
        once (on PATH, or at the absolute ``path``) and pinned; it runs from a
        list of arguments, never a shell, with a rebuilt environment, a
        timeout that kills its process group, and capped output.
        """
        self._declaring("app.program()")
        if name in self._policy.programs:
            raise ValueError(f"app.program({name!r}) is declared twice")
        try:
            return _guard.Program(self._policy, name, path)
        except _guard.GuardError as e:
            raise ValueError(f"app.program: {e.message}") from None

    def upstream(
        self,
        name: str,
        base_url: str,
        *,
        headers: dict[str, Any] | None = None,
        bearer_env: str | None = None,
        timeout_ms: int = 30_000,
        max_response_bytes: int = 64 * 1024 * 1024,
        bearer: _guard.Secret | None = None,
        redirects: int = 0,
        allow_private: bool = False,
        allow_http: bool = False,
        ca_file: str | None = None,
    ) -> _guard.Upstream:
        """Declare an external API this app may call or proxy to, and return
        a handle tool code calls it through.

        A proxy route buffers the upstream's answer; one larger than
        `max_response_bytes` is refused with a 502 (`WC217`).

        Credentials are named, not embedded: `bearer=app.secret("NAME")` (or
        the older `bearer_env="NAME"`) is resolved from the environment, so the
        manifest stays safe to log, diff, and hand to an agent. A header value
        may be a Secret too.

        The handle (`acme.get("/issues/{id}", id=7).json()`) reaches this
        origin only, connects to the address it vetted (no private, loopback
        or metadata address unless `allow_private=True`), follows no redirect
        unless `redirects=N`, never sends a credential to another origin, and
        reads at most the smaller of `max_response_bytes` and the calling
        tool's `max_output`. Plain `http://` needs `allow_http=True`. On a
        plain app an upstream that needs those flags still proxies as before
        and `webcortex check` lists it; its handle refuses every call. A
        ToolServer refuses it at declaration.
        """
        self._declaring("app.upstream()")
        if bearer is not None:
            if not isinstance(bearer, _guard.Secret):
                raise ValueError(f"app.upstream({name!r}): bearer= takes app.secret(\"NAME\")")
            if bearer_env and bearer_env != bearer.name:
                raise ValueError(f"app.upstream({name!r}): give bearer= or bearer_env=, not both")
            self._policy.secrets.setdefault(bearer.name, bearer)
            bearer_env = bearer.name
        elif bearer_env and re.fullmatch(r"[A-Z][A-Z0-9_]*", bearer_env):
            # The older spelling: the same variable, registered so its value is
            # scrubbed, but not required (a gateway app boots without it).
            bearer = self._policy.secrets.get(bearer_env) or _guard.AppSecret(bearer_env, required=False)
            self._policy.secrets.setdefault(bearer_env, bearer)
        plain: dict[str, str] = {}
        secret_headers: dict[str, str] = {}
        for key, value in (headers or {}).items():
            if isinstance(value, _guard.Secret):
                self._policy.secrets.setdefault(value.name, value)
                secret_headers[str(key)] = value.name
            elif isinstance(value, str):
                plain[str(key)] = value
            else:
                raise ValueError(f"app.upstream({name!r}): header values are str or app.secret(...)")
        self._upstreams[name] = {
            "base_url": base_url,
            "headers": plain,
            "bearer_env": bearer_env,
            "timeout_ms": timeout_ms,
            "max_response_bytes": _positive_int("upstream", "max_response_bytes", max_response_bytes),
            **({"secret_headers": secret_headers} if secret_headers else {}),
            **({"allow_private": True} if allow_private else {}),
            **({"allow_http": True} if allow_http else {}),
        }
        options = dict(bearer=bearer, headers={**plain, **{k: self._policy.secrets[v]
                                                          for k, v in secret_headers.items()}},
                       timeout=timeout_ms / 1000, max_response_bytes=max_response_bytes,
                       redirects=int(redirects), allow_private=bool(allow_private), allow_http=bool(allow_http),
                       ca_file=ca_file)
        try:
            handle = _guard.AppUpstream(self._policy, name, base_url, **options)
        except _guard.GuardError as e:
            if self._tools_only:
                raise ValueError(f"app.upstream: {e.message}") from None
            # A plain app keeps booting (its proxy routes predate the guard);
            # `check` lists the upstream and the handle refuses every call.
            self._guard_notes.append({"upstream": name, "code": _guard.code_for(e), "message": e.message})
            handle = _guard.RefusingUpstream(name, e)
        self._upstream_handles[name] = handle
        return handle

    def proxy(self, method: str, path: str, *, upstream: str, rewrite: str | None = None, **kw: Any) -> int:
        """Forward a route to a declared upstream. The gateway primitive.

        As a tool (``tool=True``), each ``{name}`` in the path is a required
        string argument (``get_issue --id 7``), sent to the upstream as one
        percent-encoded segment: ``../admin`` or ``@evil.example`` cannot
        change the upstream path or host, and ``.``/``..`` are refused. Any
        other argument is refused (WC206): pass ``input_schema=`` to declare
        query parameters (or ``"additionalProperties": true`` to forward any).
        """
        if kw.get("input_schema") is None:
            params = [p.lstrip("*") for p in _path_params(path)]
            if params:
                kw["input_schema"] = {
                    "type": "object",
                    "properties": {p: {"type": "string", "description": f"the {{{p}}} path segment"} for p in params},
                    "required": params,
                    # Anything else is refused (WC206), never forwarded as a query parameter.
                    "additionalProperties": False,
                }
        return self._add_route(
            method, path, {"kind": "proxy", "upstream": upstream, "rewrite": rewrite}, **kw
        )

    def resource(
        self,
        name: str,
        *,
        table: str | None = None,
        fields: dict[str, type],
        primary_key: str = "id",
        tools: bool = False,
        scopes: Sequence[str] = (),
        read_scopes: Sequence[str] | None = None,
        write_scopes: Sequence[str] | None = None,
        create_table: bool = True,
    ) -> Resource:
        """Generate a full CRUD surface for a table.

        This is the Django-admin-scale shortcut, except the resulting endpoints
        are executed by Rust rather than by an ORM. Five routes, zero
        interpreter involvement, and — with `tools=True` — five agent tools.

        Authorization is split, because reads and writes almost never warrant
        the same scope: `read_scopes` guards list/get, `write_scopes` guards
        create/update/delete. `scopes` sets both at once. Leaving all three
        unset makes the resource fully public, which `webcortex security` reports.
        """
        table = table or name
        if not self.database:
            raise ValueError(f"resource {name!r} needs a database; pass database=... to WebCortex()")
        if primary_key not in fields:
            raise ValueError(f"primary key {primary_key!r} is not among fields for {name!r}")
        # The table and field names are spliced into SQL and the name into
        # paths and tool names; refuse what would only fail later, at boot or
        # on the first request.
        if not _SQL_IDENT.match(table):
            hint = "" if table != name else "; pass table=... to name the table separately"
            raise ValueError(f"resource {name!r}: table name {table!r} is not a SQL identifier{hint}")
        if not _RESOURCE_NAME.match(name):
            raise ValueError(f"resource name {name!r} must be letters, digits, '_' or '-' (it is a path segment)")
        if not fields:
            raise ValueError(f"resource {name!r} declares no fields")
        for f in fields:
            if not isinstance(f, str) or not _SQL_IDENT.match(f):
                raise ValueError(f"resource {name!r}: field name {f!r} is not a SQL identifier")

        res = Resource(name=name, table=table, fields=dict(fields), primary_key=primary_key, tools=tools)
        writable = [f for f in fields if f != primary_key]
        # Only an INTEGER key is generated by SQLite. Any other key (a slug, a
        # UUID string) has to be sent on create, or every row is inserted with
        # a NULL key that nothing can fetch, update or delete.
        generated_key = _sql_type(fields[primary_key]) == "INTEGER"
        insertable = writable if generated_key else [primary_key, *writable]
        cols = ", ".join(insertable)
        placeholders = ", ".join("?" for _ in insertable)
        assignments = ", ".join(f"{c} = ?" for c in writable)
        props = {f: _schema.json_schema_for(t) for f, t in fields.items()}

        def body_schema(include_pk: bool, required: Iterable[str]) -> dict:
            selected = {k: v for k, v in props.items() if include_pk or k != primary_key}
            return {
                "type": "object",
                "properties": selected,
                "required": list(required),
                "additionalProperties": False,
            }

        list_schema = {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": MAX_PAGE_SIZE},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
            },
            "additionalProperties": False,
        }
        # Newest first. An INTEGER key is SQLite's rowid, so it is insertion
        # order; a table this resource creates has a rowid whatever its key;
        # a table it did not create may not (WITHOUT ROWID, a view), so that
        # one is ordered by its key.
        if generated_key:
            order, newest = primary_key, "newest first"
        elif create_table:
            order, newest = "rowid", "newest first"
        else:
            order, newest = primary_key, f"by {primary_key}, descending"
        # The page size is clamped in SQL, not trusted: SQLite reads a
        # negative LIMIT as "no limit". CAST so a non-numeric value cannot
        # compare above every integer (SQLite orders TEXT after INTEGER).
        list_sql = (
            f"SELECT * FROM {table} ORDER BY {order} DESC "
            f"LIMIT MIN(MAX(COALESCE(CAST(? AS INTEGER), 50), 1), {MAX_PAGE_SIZE}) "
            f"OFFSET MAX(COALESCE(CAST(? AS INTEGER), 0), 0)"
        )
        pk_schema = {
            "type": "object",
            "properties": {primary_key: props[primary_key]},
            "required": [primary_key],
            "additionalProperties": False,
        }

        reads = list(read_scopes if read_scopes is not None else scopes)
        writes = list(write_scopes if write_scopes is not None else scopes)
        common = {"tool": tools}

        res.route_ids.append(
            self.query(
                "GET", f"/{name}",
                list_sql,
                params=["limit", "offset"], returns="many",
                summary=f"List {name}",
                description=(
                    f"Return a page of {name} rows, {newest}: `limit` rows (default 50, at most "
                    f"{MAX_PAGE_SIZE}) after skipping `offset`."
                ),
                input_schema=list_schema,
                output_schema={"type": "array", "items": body_schema(True, [])},
                tool_name=f"list_{name}", scopes=reads, **common,
            )
        )
        res.route_ids.append(
            self.query(
                "GET", f"/{name}/{{{primary_key}}}",
                f"SELECT * FROM {table} WHERE {primary_key} = ?",
                params=[primary_key], returns="one",
                summary=f"Get one {name} row by {primary_key}",
                description=f"Fetch a single {name} row. Responds 404 when no row matches.",
                input_schema=pk_schema,
                output_schema=body_schema(True, []),
                tool_name=f"get_{name}", scopes=reads, **common,
            )
        )
        res.route_ids.append(
            self.query(
                "POST", f"/{name}",
                f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) RETURNING *",
                params=insertable, returns="one",
                summary=f"Create a {name} row",
                description=(
                    f"Insert a new {name} row and return it, including its generated {primary_key}."
                    if generated_key else f"Insert a new {name} row, keyed by {primary_key}, and return it."
                ),
                input_schema=body_schema(not generated_key, insertable),
                output_schema=body_schema(True, []),
                destructive=False, tool_name=f"create_{name}", scopes=writes, **common,
            )
        )
        res.route_ids.append(
            self.query(
                "PUT", f"/{name}/{{{primary_key}}}",
                f"UPDATE {table} SET {assignments} WHERE {primary_key} = ? RETURNING *",
                params=[*writable, primary_key], returns="one",
                summary=f"Replace a {name} row",
                description=f"Overwrite every writable field of a {name} row. Responds 404 when no row matches.",
                input_schema=body_schema(True, [primary_key, *writable]),
                output_schema=body_schema(True, []),
                destructive=True, tool_name=f"update_{name}", scopes=writes, **common,
            )
        )
        res.route_ids.append(
            self.query(
                "DELETE", f"/{name}/{{{primary_key}}}",
                f"DELETE FROM {table} WHERE {primary_key} = ?",
                params=[primary_key], returns="affected",
                summary=f"Delete a {name} row",
                description=f"Delete a {name} row by {primary_key}. Reports how many rows were removed.",
                input_schema=pk_schema,
                output_schema={"type": "object", "properties": {"affected": {"type": "integer"}}},
                tool_name=f"delete_{name}", scopes=writes, **common,
            )
        )

        if create_table:
            self._schema_sql.append(_create_table_sql(table, fields, primary_key))

        self._resources.append(res)
        return res

    # ------------------------------------------------------------------
    # Security
    # ------------------------------------------------------------------

    def api_key(self, env_var: str, *, id: str, scopes: Sequence[str] = ()) -> None:
        """Accept an API key read from `env_var`, granting `scopes`.

        The key itself never appears in your source or in the manifest — only
        the name of the variable holding it. The runtime stores a SHA-256 of the
        secret and compares in constant time.
        """
        self._auth["api_keys"][env_var] = {"id": id, "scopes": list(scopes)}

    def jwt(
        self,
        *,
        secret_env: str,
        algorithm: str = "HS256",
        audience: str | None = None,
        issuer: str | None = None,
        leeway_secs: int = 30,
    ) -> None:
        """Accept bearer JWTs verified with the secret in `secret_env`.

        Scopes are read from the standard `scope` (space-delimited) or `scopes`
        (array) claims. `exp` is required and always validated.

        `leeway_secs` is the clock skew tolerated on `exp`/`nbf`. It is stated
        here rather than inherited because the underlying library defaults to
        60 seconds, and an expired token staying valid for a further minute
        should be a decision, not a surprise.

        `algorithm` is one of :data:`JWT_ALGORITHMS` (``HS256``/``384``/``512``,
        ``RS256``/``384``/``512``, ``ES256``, ``ES384``, ``EdDSA``), spelled
        exactly so; anything else raises ``ValueError`` here rather than
        failing at boot. For the asymmetric ones `secret_env` holds the
        public key in PEM.
        """
        if algorithm not in JWT_ALGORITHMS:
            near = next((a for a in JWT_ALGORITHMS
                         if isinstance(algorithm, str) and a.lower() == algorithm.lower()), None)
            hint = f"; did you mean {near!r}?" if near else ""
            raise ValueError(
                f"jwt(): algorithm {algorithm!r} is not supported; use one of "
                f"{', '.join(JWT_ALGORITHMS)}{hint}"
            )
        self._auth["jwt"] = {
            "secret_env": secret_env,
            "algorithm": algorithm,
            "audience": audience,
            "issuer": issuer,
            "leeway_secs": leeway_secs,
        }

    def anonymous_scopes(self, *scopes: str) -> None:
        """Grant scopes to callers presenting no credential.

        Empty by default. Use sparingly: this is how a route you believed was
        protected becomes public.
        """
        self._auth["anonymous_scopes"] = list(scopes)

    def cors(
        self,
        *origins: str,
        credentials: bool = False,
        methods: Sequence[str] | None = None,
        headers: Sequence[str] | None = None,
        expose: Sequence[str] = (),
        max_age: int = 600,
    ) -> None:
        """Enable CORS for explicit origins.

        `credentials=True` together with a `"*"` origin is rejected at boot: the
        combination is forbidden by the CORS spec, and browsers fail it in ways
        that are maddening to debug.
        """
        self._cors = {
            "enabled": True,
            "allow_origins": list(origins),
            "allow_credentials": credentials,
            "expose_headers": list(expose),
            "max_age_secs": max_age,
        }
        if methods:
            self._cors["allow_methods"] = list(methods)
        if headers:
            self._cors["allow_headers"] = list(headers)

    def rate_limit(self, per_second: float = 50.0, *, burst: int = 100) -> None:
        """Token-bucket rate limiting, keyed per principal (IP when anonymous)."""
        self._rate_limit = {
            "enabled": True,
            "per_second": per_second,
            "burst": burst,
            "idle_eviction_secs": 300,
        }

    def security_headers(
        self,
        *,
        enabled: bool = True,
        frame_options: str = "DENY",
        referrer_policy: str = "strict-origin-when-cross-origin",
        content_security_policy: str | None = None,
        hsts_max_age: int = 31_536_000,
    ) -> None:
        """Tune the always-on security headers. Sensible without calling this."""
        self._security_headers = {
            "enabled": enabled,
            "frame_options": frame_options,
            "referrer_policy": referrer_policy,
            "content_security_policy": content_security_policy,
            "hsts_max_age_secs": hsts_max_age,
        }

    # ------------------------------------------------------------------
    # Server-rendered pages and static assets
    # ------------------------------------------------------------------

    def page(
        self,
        path: str,
        template: str,
        *,
        sql: str | None = None,
        params: Sequence[str] = (),
        returns: str = "many",
        bind: str = "data",
        data: Any = None,
        status: int = 200,
        scopes: Sequence[str] = (),
        method: str = "GET",
    ) -> int:
        """Render a server-side template.

        Data comes from exactly one declared source and is resolved *before*
        rendering: `sql=` for a query, `data=` for a constant, or neither. The
        template itself can never fetch anything — it has no handle to the
        database and no way to call Python — which is the constraint that keeps
        this layer from turning into a second, worse view layer.

        For a template whose data needs real logic, use `@app.page_handler`.
        """
        if sql and data is not None:
            raise ValueError("page(): pass either sql= or data=, not both")

        if sql:
            if not self.database:
                raise ValueError(f"page {path!r} uses sql= but no database is configured")
            page_data: dict = {
                "kind": "query", "sql": sql, "params": list(params),
                "returns": returns, "bind": bind,
            }
        elif data is not None:
            page_data = {"kind": "static", "value": jsonable(data)}
        else:
            page_data = {"kind": "none"}

        return self._add_route(
            method, path,
            {"kind": "page", "template": template, "data": page_data, "status": status},
            summary=f"Page {path}",
            scopes=scopes,
        )

    def page_handler(
        self, path: str, template: str, *, status: int = 200, scopes: Sequence[str] = ()
    ) -> Callable:
        """A page whose context comes from a Python function returning a dict."""

        def decorator(fn: Callable) -> Callable:
            wants_request = _request_param(fn)
            handler_index = len(self._handlers)
            self._handlers.append(_bind_handler(fn, wants_request))
            self._add_route(
                "GET", path,
                {
                    "kind": "page", "template": template,
                    "data": {"kind": "python", "handler": handler_index},
                    "status": status,
                },
                summary=(inspect.getdoc(fn) or "").split("\n", 1)[0] or f"Page {path}",
                description=inspect.getdoc(fn) or "",
                scopes=scopes,
            )
            return fn

        return decorator

    def static_files(
        self, path: str, directory: str, *, index: str | None = None, cache_secs: int = 3600
    ) -> int:
        """Serve a directory. `path` must end in a wildcard segment.

        Traversal, symlink escapes, and dotfiles are refused by the runtime.
        """
        if not path.endswith("}"):
            path = path.rstrip("/") + "/{*file}"
        if not os.path.isdir(directory):
            raise ValueError(f"static_files(): {directory!r} is not a directory")
        return self._add_route(
            "GET",
            path,
            {"kind": "files", "dir": directory, "index": index, "cache_secs": cache_secs},
            summary=f"Static files from {directory}",
        )

    # ------------------------------------------------------------------
    # Models: tiers, providers, prices
    # ------------------------------------------------------------------

    def models(self, **aliases: str) -> None:
        """Name model tiers once, and change them in one place.

            app.models(
                default="claude-opus-5-5",
                fast="claude-haiku-5-5",
                local="ollama/qwen3.5:9b",
            )

        Anywhere a model is named — `app.agent(model=...)`, `@app.behaviour`,
        `ctx.ask(model=...)`, a flow's classifier — an alias resolves here. The
        token-economy habit this enables is simple: classification and
        extraction leaves use `"fast"`, judgement uses `"default"`, and moving
        a workload to a cheaper or local model is one edit.

        A model name selects its provider by prefix: `ollama/…` for a local
        Ollama server, `openai/…`, `anthropic/…`, or the name of a provider
        declared with `app.provider(...)`. A bare `claude-*` name is Anthropic.
        `default` and `fast` have built-in values.
        """
        for alias, target in aliases.items():
            if not isinstance(target, str) or not target:
                raise ValueError(f"models(): alias {alias!r} must name a model")
            self._models["aliases"][alias] = target

    def models_from_env(self, *, environ: Any = None) -> dict:
        """Point the ``default`` and ``fast`` tiers at whichever model API the
        environment has a key for, in one line (2.11)::

            app.models_from_env()

        In order: ``ANTHROPIC_API_KEY`` (Claude: ``claude-opus-5-5`` and
        ``claude-haiku-5-5``); ``OPENAI_API_KEY`` (OpenAI, or any
        OpenAI-compatible API at ``OPENAI_BASE_URL``); ``OPENROUTER_API_KEY``
        (OpenRouter); ``OLLAMA_HOST`` (a local Ollama, no key). ``WEBCORTEX_MODEL``
        and ``WEBCORTEX_FAST_MODEL`` name the models and override the Claude
        defaults; WebCortex keeps no list of other providers' model names, so
        for OpenAI, OpenRouter and Ollama ``WEBCORTEX_MODEL`` is required.

        Keys stay in the environment: they are read by the runtime when a call
        is made, never stored in the manifest, logged or returned. A base URL
        must be ``https://`` (``http://`` only to this machine) when a key goes
        to it (WC111).

        Returns:
            What was chosen: ``{"provider", "default", "fast", "key_env"}``.

        Raises:
            ValueError: no key or host is set (WC106), a model name is missing,
                or a base URL is refused (WC111).
        """
        env = os.environ if environ is None else environ
        model = (env.get("WEBCORTEX_MODEL") or "").strip() or None
        fast = (env.get("WEBCORTEX_FAST_MODEL") or "").strip() or None

        def need_model(provider: str) -> str:
            if not model:
                raise ValueError(f"models_from_env(): {provider} needs WEBCORTEX_MODEL (and optionally "
                                 f"WEBCORTEX_FAST_MODEL) to name its models")
            return model

        def prefixed(prefix: str, name: str) -> str:
            return name if "/" in name and name.split("/", 1)[0] == prefix else f"{prefix}/{name}"

        if env.get("ANTHROPIC_API_KEY"):
            base = env.get("ANTHROPIC_BASE_URL") or ""
            if base and base.startswith("http://") and not _loopback_url(base):
                raise ValueError("models_from_env(): ANTHROPIC_BASE_URL is plain http to another host; the key "
                                 "would travel in plaintext (WC111). Use https://")
            chosen = {"provider": "anthropic", "default": model or "claude-opus-5-5",
                      "fast": fast or "claude-haiku-5-5", "key_env": "ANTHROPIC_API_KEY"}
        elif env.get("OPENAI_API_KEY"):
            base = env.get("OPENAI_BASE_URL") or ""
            if base and base.startswith("http://") and not _loopback_url(base):
                raise ValueError("models_from_env(): OPENAI_BASE_URL is plain http to another host; the key "
                                 "would travel in plaintext (WC111). Use https://")
            m = prefixed("openai", need_model("OPENAI_API_KEY"))
            chosen = {"provider": "openai", "default": m, "fast": prefixed("openai", fast) if fast else m,
                      "key_env": "OPENAI_API_KEY"}
        elif env.get("OPENROUTER_API_KEY"):
            self.provider("openrouter", base_url="https://openrouter.ai/api/v1", api_key_env="OPENROUTER_API_KEY")
            m = prefixed("openrouter", need_model("OPENROUTER_API_KEY"))
            chosen = {"provider": "openrouter", "default": m, "fast": prefixed("openrouter", fast) if fast else m,
                      "key_env": "OPENROUTER_API_KEY"}
        elif env.get("OLLAMA_HOST") or (model or "").startswith("ollama/"):
            m = prefixed("ollama", need_model("Ollama"))
            chosen = {"provider": "ollama", "default": m, "fast": prefixed("ollama", fast) if fast else m,
                      "key_env": None}
        else:
            raise ValueError(
                "models_from_env(): no model API is configured (WC106); set ANTHROPIC_API_KEY, OPENAI_API_KEY "
                "(with OPENAI_BASE_URL for another OpenAI-compatible API), OPENROUTER_API_KEY, or OLLAMA_HOST "
                "with WEBCORTEX_MODEL=ollama/<model>"
            )
        self.models(default=chosen["default"], fast=chosen["fast"])
        return chosen

    def provider(
        self,
        name: str,
        *,
        base_url: str,
        kind: str = "openai",
        api_key_env: str | None = None,
        options: dict | None = None,
        api_version: str | None = None,
        allow_insecure: bool = False,
    ) -> None:
        """Declare a model endpoint reachable as `<name>/<model>`.

        `kind="openai"` is any Chat-Completions-compatible server — vLLM,
        LM Studio, Groq, OpenRouter, a second Ollama host. `kind="anthropic"`
        is a Messages-API gateway. As everywhere else, the credential is named
        by environment variable, never embedded.

        Args:
            name: The prefix models of this provider are named with.
            base_url: Where requests go; must start with ``http://`` or ``https://``.
            kind: ``"openai"`` or ``"anthropic"``, the wire format.
            api_key_env: The environment variable holding the key, if one is needed.
            options: Extra request-body fields sent with every call to this
                provider, beneath any agent's own ``options`` (see
                :meth:`request_options`).
            api_version: For ``kind="anthropic"`` only: the ``anthropic-version``
                header, ``YYYY-MM-DD``. Unset, ``WEBCORTEX_ANTHROPIC_VERSION`` or
                ``2023-06-01``. ``2026-10-21`` refuses ``temperature``, ``top_p``
                and ``top_k`` on every model.
            allow_insecure: Send the key over plain ``http://`` to a host that is
                not this machine. Off: such a provider is refused (WC111);
                ``http://`` to localhost, 127.0.0.1 or ::1 is always fine.

        Example::

            app.provider("vllm", base_url="http://gpu-box:8000/v1",
                         options={"chat_template_kwargs": {"enable_thinking": False}})
        """
        if kind not in ("openai", "anthropic"):
            raise ValueError("provider(): kind must be 'openai' or 'anthropic'")
        if not base_url.startswith(("http://", "https://")):
            raise ValueError(f"provider {name!r}: base_url must start with http:// or https://")
        if api_key_env and not allow_insecure and base_url.startswith("http://") and not _loopback_url(base_url):
            raise ValueError(
                f"provider {name!r}: refusing to send {api_key_env} over plain http to a host that is not "
                f"this machine (WC111); use https://, or pass allow_insecure=True for a network you trust"
            )
        if api_version is not None:
            if kind != "anthropic":
                raise ValueError(f"provider {name!r}: api_version is the anthropic-version header; "
                                 f"only kind='anthropic' takes it")
            if not isinstance(api_version, str) or not _API_VERSION.fullmatch(api_version):
                raise ValueError(f"provider {name!r}: api_version must be YYYY-MM-DD (e.g. '2026-10-21'), "
                                 f"not {api_version!r}")
        self._models["providers"][name] = {
            "kind": kind,
            "base_url": base_url,
            "api_key_env": api_key_env,
            **({"api_version": api_version} if api_version is not None else {}),
            **({"allow_insecure": True} if allow_insecure else {}),
        }
        if options is not None:
            self.request_options(name, **options)

    def request_options(self, provider: str, /, **options: Any) -> None:
        """Send extra request-body fields with every call to one provider.

        The pass-through for whatever a provider supports that WebCortex has no
        keyword for. Each option becomes a top-level field of the request body;
        ``None`` removes a field the runtime would otherwise send. An agent's or
        behaviour's own ``options=`` override these key by key.

        Args:
            provider: A declared provider's name, or a built-in one:
                ``"anthropic"`` (bare ``claude-*`` names and ``anthropic/…``),
                ``"openai"`` (``gpt-*``, ``o1``/``o3``/``o4`` and ``openai/…``) or
                ``"ollama"``. Positional-only, so an option may itself be
                called ``provider`` (OpenRouter's routing preferences are).
            **options: The fields. ``model``, ``messages``, ``tools``,
                ``tool_choice``, ``system`` and ``stream`` belong to the runtime
                and raise ``ValueError``.

        Returns:
            None. Calling it again for the same provider merges the new options
            over the earlier ones.

        Example::

            app.request_options("ollama", keep_alive="30m")
            # newer OpenAI models take max_completion_tokens instead of max_tokens
            app.request_options("openai", max_tokens=None, max_completion_tokens=8000)
        """
        if not isinstance(provider, str) or not provider:
            raise ValueError("request_options(): provider must be a provider name")
        merged = {**self._models["options"].get(provider, {}),
                  **_options(options, f"request_options({provider!r})")}
        self._models["options"][provider] = merged

    def tracing(
        self,
        *,
        enabled: bool = True,
        keep: int = 200,
        max_spans: int = 500,
        otlp_endpoint: str | None = None,
        otlp_headers_env: str | None = None,
        service_name: str | None = None,
    ) -> None:
        """Configure run traces: how many are kept, and where spans are exported.

        Tracing is on without calling this. Every agent, flow and behaviour run
        records a span tree (the run, each model call with its tokens, each tool
        call, each handoff, nested runs under the call that started them), served
        by ``GET /_webcortex/traces`` and ``webcortex trace``. Spans hold names,
        timings, token counts and error codes: never a prompt, an argument or a
        result.

        Args:
            enabled: ``False`` turns tracing off; run results then carry no
                ``trace_id``.
            keep: How many recent traces are kept in memory.
            max_spans: Spans kept per trace; further ones are counted as dropped.
            otlp_endpoint: An OTLP/HTTP collector, e.g. ``"http://localhost:4318"``
                (``/v1/traces`` is appended). Finished spans are posted there as
                JSON, in batches. When unset, the standard
                ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`` and
                ``OTEL_EXPORTER_OTLP_ENDPOINT`` environment variables are read.
            otlp_headers_env: The *name* of an environment variable holding export
                headers as ``k=v,k2=v2`` (default ``OTEL_EXPORTER_OTLP_HEADERS``).
                Named, never embedded, like every other credential.
            service_name: ``service.name`` on exported spans; defaults to the
                app's name.

        Returns:
            None.

        Example::

            app.tracing(otlp_endpoint="https://otlp.example.com",
                        otlp_headers_env="OTLP_HEADERS", keep=500)
        """
        if otlp_endpoint is not None and not otlp_endpoint.startswith(("http://", "https://")):
            raise ValueError("tracing(): otlp_endpoint must start with http:// or https://")
        self._tracing = {
            "enabled": bool(enabled),
            "keep": _positive_int("tracing", "keep", keep),
            "max_spans": _positive_int("tracing", "max_spans", max_spans),
            "otlp_endpoint": otlp_endpoint,
            "otlp_headers_env": otlp_headers_env,
            "service_name": service_name,
        }

    def pricing(
        self,
        model: str,
        *,
        input_per_mtok: float,
        output_per_mtok: float,
        cache_read_per_mtok: float = 0.0,
        cache_write_per_mtok: float = 0.0,
    ) -> None:
        """Declare what a model costs, in USD per million tokens.

        Nothing is built in: prices change, and a stale number is worse than
        none. With prices declared, `GET /_webcortex/usage` reports an
        estimated cost alongside the token counts it always reports.
        """
        rates = {"input_per_mtok": input_per_mtok, "output_per_mtok": output_per_mtok,
                 "cache_read_per_mtok": cache_read_per_mtok, "cache_write_per_mtok": cache_write_per_mtok}
        for field, rate in rates.items():
            # NaN broke the manifest at boot; a negative price reported spend as savings.
            if not math.isfinite(float(rate)) or float(rate) < 0:
                raise ValueError(f"pricing({model!r}): {field} must be a finite number >= 0, got {rate!r}")
        self._models["pricing"][model] = {
            "input_per_mtok": float(input_per_mtok),
            "output_per_mtok": float(output_per_mtok),
            "cache_read_per_mtok": float(cache_read_per_mtok),
            "cache_write_per_mtok": float(cache_write_per_mtok),
        }

    # ------------------------------------------------------------------
    # Context providers
    # ------------------------------------------------------------------

    def context(
        self,
        name: str,
        *,
        sql: str | None = None,
        params: Sequence[str] = (),
        returns: str = "many",
        data: Any = None,
        description: str = "",
        max_chars: int = 4000,
    ) -> Any:
        """Declare a named source of context for agents and behaviours.

        A run is only as good as what it knows at step one. A context provider
        is resolved when a run starts and handed to the model as a delimited
        block in the system prompt — declared once, reused by anything that
        names it, and bounded in size because it is re-sent on every step.

        Three sources, mirroring `app.page`:

            app.context("catalogue", sql="SELECT title, author FROM books LIMIT 50")
            app.context("policy", data={"refund_days": 30, "max_auto_refund": 500})

            @app.context("account")
            def account(req) -> dict:
                return lookup(req.user["id"])

        A SQL provider may bind `@principal`, the identity of whoever started
        the run, and any key of the run's input. Agents name providers with
        `context=[...]`; behaviours declare them the same way and read them on
        demand with `ctx.context(name)`.
        """
        if sql is not None and data is not None:
            raise ValueError("context(): pass either sql= or data=, not both")
        if max_chars <= 0:
            raise ValueError("context(): max_chars must be positive")

        if sql is not None:
            if not self.database:
                raise ValueError(f"context {name!r} uses sql= but no database is configured")
            if returns not in ("many", "one", "affected"):
                raise ValueError("returns must be 'many', 'one', or 'affected'")
            self._contexts.append({
                "name": name, "description": description, "max_chars": max_chars,
                "source": {"kind": "query", "sql": sql, "params": list(params), "returns": returns},
            })
            return None

        if data is not None:
            self._contexts.append({
                "name": name, "description": description, "max_chars": max_chars,
                "source": {"kind": "static", "value": jsonable(data)},
            })
            return None

        def decorator(fn: Callable) -> Callable:
            wants_request = _request_param(fn)
            handler_index = len(self._handlers)
            self._handlers.append(_bind_handler(fn, wants_request))
            self._contexts.append({
                "name": name,
                "description": description or (inspect.getdoc(fn) or ""),
                "max_chars": max_chars,
                "source": {"kind": "python", "handler": handler_index},
            })
            return fn

        return decorator

    # ------------------------------------------------------------------
    # Memory
    # ------------------------------------------------------------------

    def memory(
        self,
        name: str = "memory",
        *,
        scopes: Sequence[str] = (),
        read_scopes: Sequence[str] | None = None,
        write_scopes: Sequence[str] | None = None,
        max_results: int = 10,
    ) -> list[str]:
        """Give agents a persistent, per-user memory — four tools, zero Python.

            notes = app.memory("notes", scopes=["read"])
            app.agent("assistant", memory="notes", ...)

        Creates a table and four routes, all executed in Rust and all exposed
        as tools: `notes_remember(key, value)`, `notes_recall(key)`,
        `notes_search(query, limit)` and `notes_forget(key)`. Every row is
        keyed by the *root* principal — the human or service behind however
        many agents deep the call is — so an agent writing on someone's behalf
        writes to that someone's memory and can never read another's.

        Search is substring match, on purpose. Semantic retrieval belongs in a
        Python handler over the embedding store you already run; this is the
        durable scratchpad that most assistants need and few frameworks ship.

        Returns the tool names, so they can be given to agents that do not
        use the `memory=` shorthand.
        """
        if not self.database:
            raise ValueError(f"memory {name!r} needs a database; pass database=... to WebCortex()")
        if not name.isidentifier():
            raise ValueError(f"memory name {name!r} must be a valid identifier")
        if any(m["name"] == name for m in self._memories):
            raise ValueError(f"memory {name!r} is already declared")

        table = f"wcx_{name}"
        reads = list(read_scopes if read_scopes is not None else scopes)
        writes = list(write_scopes if write_scopes is not None else scopes)
        row = {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
                "updated_at": {"type": "string"},
            },
        }
        tools = [f"{name}_remember", f"{name}_recall", f"{name}_search", f"{name}_forget"]

        self.query(
            "POST", f"/{name}/remember",
            f"INSERT INTO {table} (principal, key, value, updated_at) "
            f"VALUES (?, ?, ?, datetime('now')) "
            f"ON CONFLICT(principal, key) DO UPDATE SET value = excluded.value, "
            f"updated_at = excluded.updated_at RETURNING key, value, updated_at",
            params=["@principal", "key", "value"], returns="one",
            summary=f"Remember something under a key in the {name} memory",
            description=(f"Store or overwrite a fact in the caller's {name} memory. "
                         "Use a short, stable key so it can be recalled later."),
            input_schema={"type": "object",
                          "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
                          "required": ["key", "value"], "additionalProperties": False},
            output_schema=row, tool=True, tool_name=tools[0], scopes=writes,
            read_only=False, idempotent=True,
        )
        self.query(
            "GET", f"/{name}/recall/{{key}}",
            f"SELECT key, value, updated_at FROM {table} WHERE principal = ? AND key = ?",
            params=["@principal", "key"], returns="one",
            summary=f"Recall one fact from the {name} memory by key",
            description=f"Fetch the value stored under a key in the caller's {name} memory. 404 when nothing is stored.",
            input_schema={"type": "object", "properties": {"key": {"type": "string"}},
                          "required": ["key"], "additionalProperties": False},
            output_schema=row, tool=True, tool_name=tools[1], scopes=reads,
        )
        self.query(
            "GET", f"/{name}/search",
            f"SELECT key, value, updated_at FROM {table} WHERE principal = ? "
            f"AND (key LIKE '%' || ? || '%' OR value LIKE '%' || ? || '%') "
            f"ORDER BY updated_at DESC LIMIT COALESCE(?, {int(max_results)})",
            params=["@principal", "query", "query", "limit"], returns="many",
            summary=f"Search the {name} memory",
            description=f"Find facts in the caller's {name} memory whose key or value contains the query, newest first.",
            input_schema={"type": "object",
                          "properties": {"query": {"type": "string"},
                                         "limit": {"type": "integer", "default": int(max_results)}},
                          "required": ["query"], "additionalProperties": False},
            output_schema={"type": "array", "items": row}, tool=True, tool_name=tools[2], scopes=reads,
        )
        self.query(
            "DELETE", f"/{name}/forget/{{key}}",
            f"DELETE FROM {table} WHERE principal = ? AND key = ?",
            params=["@principal", "key"], returns="affected",
            summary=f"Forget one fact in the {name} memory",
            description=f"Delete the value stored under a key in the caller's {name} memory.",
            input_schema={"type": "object", "properties": {"key": {"type": "string"}},
                          "required": ["key"], "additionalProperties": False},
            output_schema={"type": "object", "properties": {"affected": {"type": "integer"}}},
            tool=True, tool_name=tools[3], scopes=writes,
        )

        self._schema_sql.append(
            f"CREATE TABLE IF NOT EXISTS {table} (\n"
            f"  principal TEXT NOT NULL,\n"
            f"  key TEXT NOT NULL,\n"
            f"  value TEXT NOT NULL,\n"
            f"  updated_at TEXT NOT NULL,\n"
            f"  PRIMARY KEY (principal, key)\n"
            f");"
        )
        self._memories.append({"name": name, "table": table, "tools": tools})
        return tools

    # ------------------------------------------------------------------
    # Flows
    # ------------------------------------------------------------------

    def flow(
        self,
        name: str,
        *,
        pipeline: Sequence[Any] | None = None,
        parallel: Sequence[Any] | None = None,
        merge: str = "collect",
        route: dict[str, Any] | None = None,
        default: Any = None,
        classify_with: str | None = None,
        classify_prompt: str | None = None,
        map: Any = None,
        over: str | None = None,
        plan: Any = None,
        reduce: Any = None,
        concurrency: int = 4,
        max_items: int = 50,
        on_error: str = "fail",
        vote: Sequence[Any] | None = None,
        judge: Any = None,
        refine: Any = None,
        critic: Any = None,
        max_rounds: int = 3,
        description: str = "",
        scopes: Sequence[str] = (),
        expose_scopes: Sequence[str] | None = None,
        token_budget: int | None = None,
        max_tool_calls: int | None = DEFAULT_MAX_TOOL_CALLS,
        max_seconds: float | None = None,
        expose_at: str | None = None,
        tool: bool = True,
        input_schema: dict | None = None,
        title: str | None = None,
        destructive: bool | None = None,
        open_world: bool | None = None,
        examples: Sequence[dict] | None = None,
    ) -> None:
        """Declare an orchestration as data, executed in Rust.

        Six shapes cover most multi-agent arrangements. Three for a fixed
        arrangement:

            # each step receives the previous step's output
            app.flow("report", pipeline=["researcher", "writer"], token_budget=200_000)

            # every branch receives the same input, concurrently
            app.flow("audit", parallel=["security_review", "style_review"], merge="collect")

            # a cheap model picks a branch
            app.flow("front_desk",
                     route={"billing": "billing_agent", "technical": "tech_agent"},
                     default="general_agent", classify_with="fast")

        and three for a swarm (2.10), where the work is divided, repeated or
        checked:

            # fan-out: one worker run per item of a list, 8 at a time, then one reducer
            app.flow("survey", plan="planner", map="researcher", over="$.topics",
                     reduce="writer", concurrency=8, token_budget=400_000)

            # ensemble: every voter answers; the judge (or the plurality) decides
            app.flow("answer", vote=["solver", "solver", "solver"], judge="referee")

            # evaluator and optimizer: draft, review, revise until the critic passes it
            app.flow("polish", refine="writer", critic="editor", max_rounds=3)

        `map=` takes its list from `over=` (`"$.a.b"` in the plan's output, or
        in the flow's input when there is no plan; `"$input.a.b"` always the
        flow's input); without `over=` the value itself must be a list, or
        hold one under `"items"`. A list longer than `max_items` is refused
        before any worker runs. `on_error="skip"` leaves a failed item's
        result `null` and lists it under `failed` instead of failing the flow.
        `critic=` must answer `{"passed": bool, "feedback": str}`: give a
        critic agent an `output=` type with those fields.

        A step is a tool name — an agent, a behaviour, another flow, or any
        route marked `tool=True` — or a dict `{"tool": name, "input": {...}}`
        whose `input` maps arguments: `"$"` is the incoming value, `"$.a.b"` a
        path into it, `"$input"` the flow's original input. Without a mapping,
        an agent step receives `{"input": <previous output>}` and any other
        step receives the previous output as its arguments.

        Every step runs under the flow's delegated principal, one nesting level
        deeper, against one shared `token_budget` — so a pipeline of three
        agents costs at most what you said, not three times what each said.
        A flow is itself a tool, so flows nest and agents can invoke them.
        """
        shapes = (("pipeline", pipeline), ("parallel", parallel), ("route", route),
                  ("map", map), ("vote", vote), ("refine", refine))
        given = [k for k, v in shapes if v is not None]
        if len(given) != 1:
            raise ValueError(
                "flow(): pass exactly one of pipeline=, parallel=, route=, map=, vote= or refine="
            )
        # An option that belongs to another shape is a mistake worth a boot
        # error: `reduce=` on a pipeline would otherwise be dropped in silence.
        belongs = {
            "map": (("over", over is not None), ("plan", plan is not None), ("reduce", reduce is not None),
                    ("concurrency", concurrency != 4), ("max_items", max_items != 50),
                    ("on_error", on_error != "fail")),
            "vote": (("judge", judge is not None),),
            "refine": (("critic", critic is not None), ("max_rounds", max_rounds != 3)),
            "route": (("default", default is not None), ("classify_with", classify_with is not None),
                      ("classify_prompt", classify_prompt is not None)),
            "parallel": (("merge", merge != "collect"),),
        }
        for shape, options in belongs.items():
            if shape != given[0]:
                for option, was_set in options:
                    if was_set:
                        raise ValueError(
                            f"flow {name!r}: {option}= belongs to {shape}=, and this flow is a {given[0]}"
                        )
        if any(f["name"] == name for f in self._flows):
            raise ValueError(f"flow {name!r} is already declared")

        def step(s: Any) -> dict:
            if isinstance(s, str):
                return {"tool": s, "input": None}
            if isinstance(s, dict) and isinstance(s.get("tool"), str):
                return {"tool": s["tool"], "input": s.get("input")}
            raise ValueError(
                f"flow {name!r}: each step must be a tool name or a dict with a 'tool' key, got {s!r}"
            )

        if pipeline is not None:
            steps = [step(s) for s in pipeline]
            if not steps:
                raise ValueError(f"flow {name!r}: a pipeline needs at least one step")
            kind: dict = {"kind": "pipeline", "steps": steps}
        elif parallel is not None:
            if merge not in ("collect", "merge"):
                raise ValueError("flow(): merge must be 'collect' or 'merge'")
            branches = [step(s) for s in parallel]
            if not branches:
                raise ValueError(f"flow {name!r}: a parallel needs at least one branch")
            kind = {"kind": "parallel", "branches": branches, "merge": merge}
        elif route is not None:
            if not route:
                raise ValueError(f"flow {name!r}: a router needs at least one route")
            kind = {
                "kind": "route",
                "routes": {str(label): step(s) for label, s in route.items()},
                "default": step(default) if default is not None else None,
                "classify_with": classify_with,
                "classify_prompt": classify_prompt,
            }
        elif map is not None:
            if on_error not in ("fail", "skip"):
                raise ValueError("flow(): on_error must be 'fail' or 'skip'")
            if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 32:
                raise ValueError(f"flow {name!r}: concurrency must be an integer from 1 to 32, got {concurrency!r}")
            if isinstance(max_items, bool) or not isinstance(max_items, int) or not 1 <= max_items <= 1000:
                raise ValueError(f"flow {name!r}: max_items must be an integer from 1 to 1000, got {max_items!r}")
            if over is not None and not (
                isinstance(over, str) and (over in ("$", "$input") or over.startswith(("$.", "$input.")))
            ):
                raise ValueError(
                    f"flow {name!r}: over={over!r} is not a path; write \"$\", \"$.a.b\", "
                    f"\"$input\" or \"$input.a.b\""
                )
            kind = {
                "kind": "map",
                "worker": step(map),
                "over": over,
                "plan": step(plan) if plan is not None else None,
                "reduce": step(reduce) if reduce is not None else None,
                "concurrency": concurrency,
                "max_items": max_items,
                "on_error": on_error,
            }
        elif vote is not None:
            if isinstance(vote, (str, dict)):
                raise ValueError(
                    f"flow {name!r}: vote= takes a list of voters; repeat a name to ask one agent several times"
                )
            voters = [step(s) for s in vote]
            if not voters:
                raise ValueError(f"flow {name!r}: a vote needs at least one voter")
            if len(voters) > 16:
                raise ValueError(f"flow {name!r}: a vote takes at most 16 voters, got {len(voters)}")
            kind = {"kind": "vote", "voters": voters, "judge": step(judge) if judge is not None else None}
        else:
            assert refine is not None
            if critic is None:
                raise ValueError(f"flow {name!r}: refine= needs critic=, the step that reviews each draft")
            if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or not 1 <= max_rounds <= 10:
                raise ValueError(f"flow {name!r}: max_rounds must be an integer from 1 to 10, got {max_rounds!r}")
            kind = {"kind": "refine", "worker": step(refine), "critic": step(critic), "max_rounds": max_rounds}

        schema = input_schema or {
            "type": "object",
            "properties": {"input": {"type": "string", "description": "The flow's input."}},
            "additionalProperties": True,
        }
        self._flows.append({
            "name": name,
            "description": description,
            "kind": kind,
            "scopes": list(scopes),
            "token_budget": token_budget,
            **_tree_limits(max_tool_calls, max_seconds, f"flow {name!r}"),
            "input_schema": schema,
        })

        path = expose_at or f"/flows/{name.replace('_', '-')}"
        guard = list(expose_scopes if expose_scopes is not None else scopes)
        self._add_route(
            "POST", path,
            {"kind": "flow", "flow": name},
            summary=description.split("\n", 1)[0] or f"Run the {name} flow",
            description=description,
            input_schema=schema,
            tool=tool, tool_name=name,
            read_only=False, idempotent=False,
            scopes=guard,
            title=title, destructive=destructive, open_world=open_world, examples=examples,
        )

    def swarm(
        self,
        name: str,
        *,
        agents: Sequence[str],
        entry: str | None = None,
        description: str = "",
        expose_at: str | None = None,
        expose_scopes: Sequence[str] | None = None,
        tool: bool = True,
    ) -> None:
        """Declare a group of peer agents that pass one conversation between them (2.10).

            app.agent("triage",    description="Finds out what is needed.", system="...")
            app.agent("billing",   description="Invoices and refunds.", tools=[...], scopes=["billing"])
            app.agent("technical", description="Bugs and outages.",     tools=[...], scopes=["support"])
            app.swarm("support", agents=["triage", "billing", "technical"], entry="triage")

        Every member gains a handoff to every other member, so any of them can
        pass the conversation on (`transfer_to_<name>`) and take it back; the
        handoffs a member already declares are kept. The swarm is a route
        (`/swarms/<name-with-hyphens>`, or `expose_at`) and a tool named
        `name`, and a run started there starts at `entry` (the first member by
        default).

        It is the handoff mechanism and nothing more, so its rules are the
        handoff rules: the run's `max_steps` and `token_budget` are the entry
        agent's and travel with the conversation, which is what stops two
        members passing it back and forth for ever, and authority only shrinks
        along the chain. Who may start a run is `expose_scopes`, by default
        whatever guards the entry agent's own route. Declare the members
        first; a member that is not a declared agent is an error here.
        """
        members = list(agents)
        if len(members) < 2:
            raise ValueError(f"swarm {name!r}: a swarm needs at least two agents")
        if len(set(members)) != len(members):
            raise ValueError(f"swarm {name!r}: an agent is listed twice")
        if any(sw["name"] == name for sw in self._swarms):
            raise ValueError(f"swarm {name!r} is already declared")
        declared = {a["name"]: a for a in self._agents}
        for member in members:
            if member not in declared:
                close = difflib.get_close_matches(member, list(declared), n=1)
                hint = f" Did you mean {close[0]!r}?" if close else ""
                raise ValueError(
                    f"swarm {name!r} lists agent {member!r}, which is not declared; "
                    f"declare its members with app.agent(...) first.{hint}"
                )
        entry = entry if entry is not None else members[0]
        if entry not in members:
            raise ValueError(f"swarm {name!r}: entry={entry!r} is not one of its agents")
        # The entry agent's limits are the run's: with no step limit and no
        # token budget, peers that keep handing the conversation back and
        # forth would be stopped only by max_tool_calls and the route timeout.
        first = declared[entry]
        if first.get("max_steps") is None and first.get("token_budget") is None:
            raise ValueError(
                f"swarm {name!r}: its entry agent {entry!r} has max_steps=None and no token_budget, so "
                f"nothing bounds a run; give {entry!r} max_steps or token_budget"
            )

        for member in members:
            handoffs = declared[member]["handoffs"]
            for other in members:
                if other != member and other not in handoffs:
                    handoffs.append(other)

        entry_route = next(
            r for r in self._routes if r["op"].get("kind") == "agent" and r["op"].get("agent") == entry
        )
        guard = list(expose_scopes if expose_scopes is not None else entry_route["scopes"])
        text = description or f"Ask the {name} swarm ({', '.join(members)}); {entry} answers first."
        self._add_route(
            "POST", expose_at or f"/swarms/{name.replace('_', '-')}",
            {"kind": "agent", "agent": entry},
            summary=text.split("\n", 1)[0],
            description=text,
            input_schema=copy.deepcopy(entry_route["input_schema"]),
            tool=tool, tool_name=name,
            read_only=False, idempotent=False,
            scopes=guard,
        )
        self._swarms.append({"name": name, "agents": members, "entry": entry, "scopes": guard})

    # ------------------------------------------------------------------
    # Behaviours
    # ------------------------------------------------------------------

    def behaviour(
        self,
        name: str | None = None,
        *,
        description: str = "",
        tools: Sequence[str] = (),
        context: Sequence[str] = (),
        scopes: Sequence[str] = (),
        max_steps: int = 50,
        token_budget: int | None = None,
        max_tool_calls: int | None = DEFAULT_MAX_TOOL_CALLS,
        max_seconds: float | None = None,
        model: str = "default",
        max_tokens: int = 16_000,
        temperature: float | None = None,
        reasoning: str | None = None,
        expose_at: str | None = None,
        expose_scopes: Sequence[str] | None = None,
        tool: bool = True,
        options: dict | None = None,
        title: str | None = None,
        destructive: bool | None = None,
        open_world: bool | None = None,
        examples: Sequence[dict] | None = None,
    ) -> Callable:
        """Declare a Behaviour: a procedure whose control flow is real Python.

        A "skill" written as a prompt is a suggestion — the model reads it and
        may ignore it, and "if X then Y" fails silently when it does. A Behaviour
        inverts that. The loops and branches are code that always runs; only the
        leaves are probabilistic:

            @app.behaviour("triage", tools=["list_tickets", "update_tickets"])
            def triage(ctx, input):
                tickets = ctx.call("list_tickets", status="open")

                urgent = 0
                for ticket in tickets:                      # a real loop
                    verdict = ctx.ask(                      # a model call
                        f"Classify this ticket: {ticket['body']}",
                        schema={
                            "type": "object",
                            "properties": {
                                "category": {"enum": ["bug", "billing", "other"]},
                                "urgency": {"type": "integer"},
                            },
                            "required": ["category", "urgency"],
                        },
                    )
                    if verdict["urgency"] > 7:              # a real branch
                        urgent += 1
                        ctx.call("page_oncall", ticket=ticket["id"])
                    ctx.call("update_tickets", id=ticket["id"],
                             category=verdict["category"])

                return {"triaged": len(tickets), "urgent": urgent}

        The handler takes `(ctx, input)`. `input` is the JSON payload the caller
        sent; `ctx` is how the behaviour reaches the outside world:

        - `ctx.call(tool, **kwargs)` — invoke one of the app's tools, in-process,
          under this behaviour's delegated principal
        - `ctx.gather((tool, kwargs), ...)` — several tool calls at once, run
          concurrently on the Rust runtime
        - `ctx.ask(prompt, schema=..., model="fast")` — a model call; with a
          schema the model is *forced* into that shape, so branches switch on
          real values; `model` may be an alias from `app.models(...)`
        - `ctx.ask_many([prompts], schema=...)` — the classification loop
          collapsed into one concurrent wait
        - `ctx.context(name)` — resolve a declared context provider
        - `ctx.log(msg)`, `ctx.halt(reason)`, `ctx.usage`, `ctx.trace`, `ctx.user`

        A behaviour is exposed as a tool by default, so agents can invoke
        behaviours and behaviours can compose with each other. `max_steps` caps
        total leaf operations and `token_budget` caps spend — both enforced by
        the runtime, so a runaway loop costs a bounded amount.

        `options` are extra request-body fields for this behaviour's `ctx.ask`
        calls (`{"seed": 7}`), merged over the provider's own; see
        :meth:`request_options`.
        """
        behaviour_options = _options(options, "behaviour()")

        def decorator(fn: Callable) -> Callable:
            behaviour_name = name or fn.__name__
            doc = inspect.getdoc(fn) or ""
            handler_index = len(self._handlers)
            self._handlers.append(fn)

            input_schema = _behaviour_input_schema(fn)

            self._behaviours.append(
                {
                    "name": behaviour_name,
                    "description": description or doc,
                    "handler": handler_index,
                    "tools": list(tools),
                    "scopes": list(scopes),
                    "max_steps": max_steps,
                    "token_budget": token_budget,
                    **_tree_limits(max_tool_calls, max_seconds, f"behaviour {behaviour_name!r}"),
                    "model": model,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                    "reasoning": _reasoning(reasoning, f"behaviour {behaviour_name!r}"),
                    "input_schema": input_schema,
                    "context": list(context),
                    "options": behaviour_options,
                }
            )

            # A behaviour becomes a route, which is what makes it a tool, an
            # OpenAPI operation, and an MCP entry — with no separate plumbing.
            path = expose_at or f"/behaviours/{behaviour_name.replace('_', '-')}"
            guard = list(expose_scopes if expose_scopes is not None else scopes)
            self._add_route(
                "POST",
                path,
                {"kind": "behaviour", "behaviour": behaviour_name},
                summary=(description or doc).split("\n", 1)[0] or f"Run the {behaviour_name} behaviour",
                description=description or doc,
                input_schema=input_schema,
                tool=tool,
                tool_name=behaviour_name,
                read_only=False,
                idempotent=False,
                scopes=guard,
                title=title, destructive=destructive, open_world=open_world, examples=examples,
            )
            return fn

        # Allow both @app.behaviour and @app.behaviour("name").
        if callable(name):
            fn, name = name, None
            return decorator(fn)
        return decorator

    # ------------------------------------------------------------------
    # Agents
    # ------------------------------------------------------------------

    def agent(
        self,
        name: str,
        *,
        model: str = "default",
        system: str = "",
        tools: Sequence[str] = (),
        handoffs: Sequence[str] = (),
        context: Sequence[str] = (),
        memory: str | None = None,
        description: str = "",
        max_steps: int | None = 12,
        token_budget: int | None = None,
        max_tool_calls: int | None = DEFAULT_MAX_TOOL_CALLS,
        max_seconds: float | None = None,
        expose_at: str | None = None,
        scopes: Sequence[str] = (),
        expose_scopes: Sequence[str] | None = None,
        temperature: float | None = None,
        reasoning: str | None = None,
        max_tokens: int = 16_000,
        cache: bool = True,
        context_window: int | None = None,
        tool_result_limit: int = 16_384,
        compact_with: str | None = None,
        keep_recent: int = 6,
        max_images: int = 4,
        tool: bool = True,
        output: Any = None,
        options: dict | None = None,
        title: str | None = None,
        destructive: bool | None = None,
        open_world: bool | None = None,
        examples: Sequence[dict] | None = None,
        betas: Sequence[str] | None = None,
    ) -> None:
        """Declare an agent that lives inside the application.

        `tools` names routes exposed with `tool=True` — including other
        agents, behaviours and flows, which is all a supervisor needs. Because
        the agent calls them through the same dispatcher the HTTP server uses,
        a tool call is an in-process function call, not a loopback request,
        and it inherits the route's declared scopes.

        **Every agent is a tool.** It is mounted at `expose_at` (default
        `/agents/<name-with-hyphens>`) and exposed under its own name, so another agent can
        list it in `tools=[...]`. The endpoint takes `{"input": "...",
        "session_id": "..."}`; a `session_id` continues a conversation.

        `handoffs` names agents this one may transfer the conversation to.
        Each becomes a `transfer_to_<name>` tool; calling it swaps the agent in
        control while the conversation, the budget and the caller's authority
        carry over — and authority can only shrink along the chain.

        `context` names providers declared with `app.context(...)`, resolved
        at run start into the system prompt. `memory` names a store declared
        with `app.memory(...)` and adds its four tools plus a hint on how to
        use them.

        **Token economy.** `cache=True` asks the provider to cache the system
        prompt and tool definitions across steps. `tool_result_limit` caps
        what the model sees of any one tool result. `context_window` sets the
        measured input size beyond which older turns are summarised with
        `compact_with` (default: the `fast` alias), keeping the last
        `keep_recent` messages intact. `token_budget` caps the whole run,
        including every nested agent, behaviour and flow it calls.
        `max_images` is how many images stay in the conversation as pixels;
        older ones become a line of text, so a camera tool called in a loop
        does not resend every frame on every step.

        **Vision.** The endpoint also takes `"images": [...]` — each
        `{"media_type": "image/png", "data": "<base64>"}` or `{"url": "..."}` —
        and any tool that returns a `webcortex.Image` shows the model the
        picture itself.

        `scopes` is what the agent may *use*; `expose_scopes` is who may *start*
        a run. They default to the same set, because an endpoint that spends
        tokens and exercises tools should not be less guarded than the tools
        themselves. Passing `expose_scopes=[]` makes the endpoint public — which
        `webcortex security` will report.

        **Structured output.** `output` is the shape the answer must have: a
        dataclass, a `TypedDict`, or a JSON Schema dict whose top-level type is
        `"object"`. The agent then finishes by calling a `final_answer` tool,
        and the *runtime* checks what it sent against the schema, because a
        provider only asks the model to follow one. A mismatch is sent back to
        the model with the list of problems, up to twice; after that the run
        fails with `WC318`. The result carries the validated value as `data`
        (and as JSON text in `output`), and a flow passes it to the next step
        as an object::

            @dataclass
            class Triage:
                category: Literal["bug", "billing", "other"]
                urgency: int

            app.agent("triage", system="Classify the ticket.", output=Triage)
            # POST /agents/triage {"input": "..."} -> {"status": "completed",
            #   "data": {"category": "billing", "urgency": 3}, ...}

        **Request options.** `options` are extra top-level fields for the
        provider's request body, for whatever the provider supports that has no
        keyword here: `{"seed": 7}`, `{"top_p": 0.9}`, Ollama's
        `{"keep_alive": "30m"}`, Anthropic's `{"thinking": {...}}`. `None`
        removes a field the runtime would send
        (`{"max_tokens": None, "max_completion_tokens": 8000}`). They are merged
        over the provider's own (:meth:`request_options`); `model`, `messages`,
        `tools`, `tool_choice`, `system` and `stream` are the runtime's and
        raise `ValueError`.

        **Anthropic betas.** `betas` names beta features to send as the
        `anthropic-beta` header, for a model the Anthropic provider serves (a
        boot error otherwise); the body fields a beta needs go in `options`.
        Server-side refusal fallback, for example::

            app.agent("desk", model="claude-opus-5-5",
                      betas=["server-side-fallback-2026-07-01"],
                      options={"fallbacks": "default"})

        A typo in `tools`, `handoffs` or `context` is a boot error, not a
        runtime surprise.
        """
        agent_options = _options(options, f"agent {name!r}")
        agent_betas = _betas(betas, f"agent {name!r}")
        output_schema = _output_schema(output, f"agent {name!r}")
        if output_schema is not None and FINAL_TOOL in tools:
            raise ValueError(
                f"agent {name!r} declares output=, so the tool name {FINAL_TOOL!r} is taken by its "
                f"answer; give the route another tool_name"
            )
        if max_images < 1:
            raise ValueError("agent(): max_images must be at least 1")
        if keep_recent < 1:

            raise ValueError("agent(): keep_recent must be at least 1")
        if context_window is not None and context_window < 1:
            # 0 compacted — and paid for a summary — on every single step.
            raise ValueError("agent(): context_window must be at least 1 token (or None for no compaction)")

        tool_list = list(tools)
        system_text = system
        if memory is not None:
            mem = next((m for m in self._memories if m["name"] == memory), None)
            if mem is None:
                raise ValueError(
                    f"agent {name!r} names memory {memory!r}, which is not declared; "
                    f"call app.memory({memory!r}) first"
                )
            for t in mem["tools"]:
                if t not in tool_list:
                    tool_list.append(t)
            hint = (
                f"You have a persistent memory. Use {memory}_remember to store facts worth "
                f"keeping across conversations, {memory}_recall or {memory}_search to "
                f"retrieve them, and {memory}_forget to drop ones that are no longer true."
            )
            system_text = f"{system_text}\n\n{hint}".strip()

        self._agents.append(
            {
                "name": name,
                "description": description,
                "model": model,
                "system": system_text,
                "tools": tool_list,
                "handoffs": list(handoffs),
                "context": list(context),
                "max_steps": max_steps,
                "token_budget": token_budget,
                **_tree_limits(max_tool_calls, max_seconds, f"agent {name!r}"),
                "scopes": list(scopes),
                "temperature": temperature,
                "reasoning": _reasoning(reasoning, f"agent {name!r}"),
                "max_tokens": max_tokens,
                "cache": bool(cache),
                "policy": {
                    "max_tool_result_bytes": int(tool_result_limit),
                    "max_context_tokens": context_window,
                    "compact_with": compact_with,
                    "keep_recent": int(keep_recent),
                    "max_images": int(max_images),
                },
                "options": agent_options,
                **({"output_schema": output_schema} if output_schema is not None else {}),
                **({"betas": agent_betas} if agent_betas else {}),
            }
        )

        path = expose_at or f"/agents/{name.replace('_', '-')}"
        guard = list(expose_scopes if expose_scopes is not None else scopes)
        self._add_route(
            "POST", path,
            {"kind": "agent", "agent": name},
            summary=description.split("\n", 1)[0] or f"Ask the {name} agent",
            description=description or f"Ask the {name} agent.",
            input_schema={
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "What to ask the agent."},
                    "session_id": {
                        "type": "string",
                        "description": "Continue an earlier conversation with this id.",
                    },
                    "reset": {
                        "type": "boolean",
                        "description": "Discard the session's history before this turn.",
                    },
                    "images": {
                        "type": "array",
                        "maxItems": 16,
                        "description": "Images for the agent to look at.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "media_type": {"type": "string",
                                               "enum": ["image/png", "image/jpeg", "image/gif", "image/webp"]},
                                "data": {"type": "string", "contentEncoding": "base64"},
                                "url": {"type": "string", "format": "uri"},
                            },
                        },
                    },
                },
                "required": ["input"],
                "additionalProperties": False,
            },
            # The envelope a caller reads; `data` is typed when the agent is.
            output_schema=(
                {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string"},
                        "status": {"type": "string"},
                        "output": {"type": "string"},
                        "data": _inline_local_refs(output_schema),
                        "trace_id": {"type": "string"},
                    },
                    "required": ["run_id", "status", "output"],
                }
                if output_schema is not None
                else None
            ),
            tool=tool, tool_name=name,
            read_only=False, idempotent=False,
            scopes=guard,
            title=title, destructive=destructive, open_world=open_world, examples=examples,
        )

    # ------------------------------------------------------------------
    # Devices: cameras, sensors, and the agents that watch them
    # ------------------------------------------------------------------

    def camera(
        self,
        name: str,
        *,
        description: str = "",
        source: str | None = None,
        headers: dict[str, str] | None = None,
        bearer_env: str | None = None,
        keep: int = 8,
        max_fps: float = 30.0,
        max_frame_bytes: int = 5 * 1024 * 1024,
        ingest_scopes: Sequence[str] = ("devices:ingest",),
        read_scopes: Sequence[str] = ("devices:read",),
        tool: bool = True,
        prefix: str = "/devices",
    ) -> None:
        """Declare a camera. Its frames live in the Rust device hub; no Python
        runs per frame.

        A camera is connected in one of three ways:

        * **pushed** — the device sends frames: WebSocket binary messages to
          `{prefix}/{name}/ws`, or an HTTP POST of the encoded image to
          `{prefix}/{name}/frames`. A phone or laptop can push from its browser
          by opening `{prefix}/{name}/connect`.
        * **pulled** — `source="http://camera/snapshot.jpg"`: most IP cameras
          expose a snapshot URL, fetched whenever a frame is asked for.
        * **from Python** — a driver of your own POSTs to the frames route.

        Agents get `{name}_snapshot` (the newest frame, as an image the model
        sees, plus telemetry), `{name}_telemetry` and `{name}_insights` as
        tools. Subscribers — dashboards, other services — connect to
        `{prefix}/{name}/stream` and receive frames, telemetry and insights as
        they happen; `{prefix}/{name}/view` is a ready-made monitor.

        `ingest_scopes` guard the routes that send data in; `read_scopes`
        guard everything that reads. Frames faster than `max_fps` are dropped.
        """
        self._device(name, "camera", description=description, source=source, headers=headers,
                     bearer_env=bearer_env, keep=keep, max_fps=max_fps,
                     max_frame_bytes=max_frame_bytes, ingest_scopes=ingest_scopes,
                     read_scopes=read_scopes, tool=tool, prefix=prefix)

    def sensor(
        self,
        name: str,
        *,
        description: str = "",
        max_fps: float = 30.0,
        ingest_scopes: Sequence[str] = ("devices:ingest",),
        read_scopes: Sequence[str] = ("devices:read",),
        tool: bool = True,
        prefix: str = "/devices",
    ) -> None:
        """Declare a telemetry-only device: a thermometer, an IMU, a PLC's
        registers. It sends JSON (WebSocket text messages to `{prefix}/{name}/ws`,
        or a POST to `{prefix}/{name}/telemetry`); agents read the newest
        reading with `{name}_telemetry`, and subscribers get every one."""
        self._device(name, "sensor", description=description, source=None, headers=None,
                     bearer_env=None, keep=1, max_fps=max_fps, max_frame_bytes=1,
                     ingest_scopes=ingest_scopes, read_scopes=read_scopes, tool=tool, prefix=prefix)

    def _device(self, name: str, kind: str, *, description: str, source: str | None,
                headers: dict | None, bearer_env: str | None, keep: int, max_fps: float,
                max_frame_bytes: int, ingest_scopes: Sequence[str], read_scopes: Sequence[str],
                tool: bool, prefix: str) -> None:
        if not name.isidentifier():
            raise ValueError(f"device name {name!r} must be an identifier (it names tools)")
        if any(d["name"] == name for d in self._devices):
            raise ValueError(f"device {name!r} is declared twice")
        if source is not None and not source.startswith(("http://", "https://")):
            raise ValueError(f"camera {name!r}: source must be an http(s) snapshot URL")
        # `not (x > 0)` also refuses NaN, which every comparison lets through.
        if not (0 < max_fps < float("inf")) or keep < 1 or max_frame_bytes < 1:
            raise ValueError(f"device {name!r}: max_fps, keep and max_frame_bytes must be positive")
        self._devices.append({
            "name": name,
            "description": description,
            "kind": kind,
            "source": None if source is None else {
                "url": source, "headers": dict(headers or {}), "bearer_env": bearer_env,
            },
            "keep": int(keep),
            "max_fps": float(max_fps),
            "max_frame_bytes": int(max_frame_bytes),
        })
        base = f"{prefix.rstrip('/')}/{name}"
        ingest, read = list(ingest_scopes), list(read_scopes)
        what = description or f"the {name} {kind}"

        def op(action: str) -> dict:
            return {"kind": "device", "device": name, "action": action}

        if kind == "camera":
            self._add_route("POST", f"{base}/frames", op("ingest_frame"), scopes=ingest,
                            summary=f"Push a frame from {name}",
                            description="The body is one encoded PNG, JPEG, GIF or WebP image.")
            self._add_route("GET", f"{base}/snapshot", op("snapshot"), scopes=read,
                            summary=f"Look through {name}",
                            description=f"The newest frame from {what}, returned to you as an image "
                                        "you can see, with its age and the latest telemetry.",
                            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                            tool=tool, tool_name=f"{name}_snapshot", read_only=True, idempotent=True)
            self._add_route("GET", f"{base}/latest", op("image"), scopes=read,
                            summary=f"The newest frame from {name}, as an image file")
            self._add_route("GET", f"{base}/connect", op("connect_page"),
                            summary=f"Turn this browser's camera into {name}")
        self._add_route("POST", f"{base}/telemetry", op("ingest_telemetry"), scopes=ingest,
                        summary=f"Push telemetry from {name}")
        self._add_route("GET", f"{base}/telemetry", op("telemetry"), scopes=read,
                        summary=f"Latest telemetry from {name}",
                        description=f"The newest telemetry reading from {what}, and its age.",
                        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                        tool=tool, tool_name=f"{name}_telemetry", read_only=True, idempotent=True)
        self._add_route("GET", f"{base}/insights", op("insights"), scopes=read,
                        summary=f"What agents watching {name} have said",
                        description=f"Recent insights that watcher agents published about {what}, newest last.",
                        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                        tool=tool, tool_name=f"{name}_insights", read_only=True, idempotent=True)
        self._add_route("GET", f"{base}/ws", op("socket_ingest"), scopes=ingest,
                        summary=f"WebSocket: {name} streams in (binary = frames, text = telemetry)")
        self._add_route("GET", f"{base}/stream", op("socket_stream"), scopes=read,
                        summary=f"WebSocket: frames, telemetry and insights from {name} as they happen")
        self._add_route("GET", f"{base}/view", op("view_page"),
                        summary=f"A live monitor for {name}")

    def watch(
        self,
        name: str,
        *,
        device: str,
        agent: str,
        input: str,
        every: float = 10.0,
        only_on_change: bool = True,
        scopes: Sequence[str] = (),
        max_runs_per_hour: int = 60,
        webhook: str | None = None,
        webhook_bearer_env: str | None = None,
    ) -> None:
        """Hand a device's newest frame (and telemetry) to an agent every
        `every` seconds, and publish what it says.

        The answer — an *insight* — goes to everyone subscribed to the device's
        stream, is readable as `{device}_insights`, and is POSTed as JSON to
        `webhook` if one is given. That is the hub's point: a camera's output
        reaches other systems already interpreted.

        A tick with nothing new is skipped (`only_on_change`), and
        `max_runs_per_hour` is a hard ceiling — a timer is a loop nobody is
        watching, and every run spends tokens. The agent runs with exactly
        `scopes`, intersected with its own, since a watcher has no caller.
        """
        if not any(d["name"] == device for d in self._devices):
            raise ValueError(f"watcher {name!r} watches {device!r}, which is not declared; "
                             f"call app.camera({device!r}) or app.sensor({device!r}) first")
        if not (1 <= every < float("inf")):
            raise ValueError("watch(): every must be at least 1 second (and finite)")
        if max_runs_per_hour < 1:
            raise ValueError("watch(): max_runs_per_hour must be at least 1")
        if webhook is not None and not webhook.startswith(("http://", "https://")):
            raise ValueError("watch(): webhook must be an http(s) URL")
        self._watchers.append({
            "name": name,
            "device": device,
            "agent": agent,
            "input": input,
            "every_secs": float(every),
            "only_on_change": bool(only_on_change),
            "scopes": list(scopes),
            "max_runs_per_hour": int(max_runs_per_hour),
            "webhook": None if webhook is None else {"url": webhook, "bearer_env": webhook_bearer_env},
        })

    # ------------------------------------------------------------------
    # Manifest + run
    # ------------------------------------------------------------------

    def _routes_with_default_root(self) -> list[dict]:
        """Routes, plus a discovery route at `/` when the app leaves it free."""
        if any(r["path"] == "/" and r["method"] == "GET" for r in self._routes):
            return self._routes
        # A static directory mounted at `/` with an index serves `/` itself.
        if any(
            r["method"] == "GET" and r["op"].get("kind") == "files" and r["op"].get("index")
            and r["path"].startswith("/{*")
            for r in self._routes
        ):
            return self._routes
        default = {
            "id": self._next_id,
            "method": "GET",
            "path": "/",
            "op": {
                "kind": "static",
                "status": 200,
                "body": {
                    "app": self.name,
                    "version": self.version,
                    "docs": f"{self.control_prefix}/openapi.json",
                },
            },
            "summary": "Service discovery",
            "description": "Identifies the application and points at its OpenAPI document.",
            "input_schema": None,
            "output_schema": None,
            "tool": {"expose": False, "name": None, "read_only": True,
                     "idempotent": True, "scopes": []},
            "scopes": [],
            "approval": "never",
            "actuator": False,
        }
        return [*self._routes, default]

    def manifest(self) -> dict:
        # Checks that need the whole app: a handoff target may be declared
        # after the agent that names it.
        conflicts = _typed_handoff_conflicts(self._agents)
        if conflicts:
            raise ValueError(f"invalid application: {conflicts[0]}")
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "server": {
                "host": os.environ.get("WEBCORTEX_HOST", self.host),
                "port": resolve_port(self.port),
                "control_prefix": self.control_prefix,
                "request_timeout_secs": self.request_timeout,
                "agent_timeout_secs": self.agent_timeout,
                "shutdown_timeout_secs": self.shutdown_timeout,
                "start_halted": self.start_halted,
                "max_connections": self.max_connections,
                "tools_only": self._tools_only,
                "allowed_hosts": list(self._allowed_hosts),
                "max_output_bytes": self._tool_max_output,
                "max_concurrent": self._tool_max_concurrent,
                "stuck_grace_secs": getattr(self, "_stuck_grace", None),
                "max_connections_per_peer": getattr(self, "_max_connections_per_peer", None),
                "max_connections_per_loopback_peer": getattr(self, "_max_connections_per_loopback_peer", None),
            },
            "auth": self._auth,
            "cors": self._cors or {"enabled": False},
            "rate_limit": self._rate_limit or {"enabled": False},
            "security_headers": self._security_headers,
            "templates": (
                {"dir": self.templates_dir, "autoescape": True}
                if self.templates_dir
                else None
            ),
            "database": (
                {
                    "url": os.environ.get("WEBCORTEX_DATABASE_URL", self.database),
                    "max_connections": 16,
                    # Applied by the runtime through its own pool, so an
                    # in-memory database gets its tables too.
                    "schema": self.schema_sql,
                }
                if self.database
                else None
            ),
            "routes": self._routes_with_default_root(),
            "upstreams": self._upstreams,
            "agents": self._agents,
            "behaviours": self._behaviours,
            "flows": self._flows,
            "contexts": self._contexts,
            "devices": self._devices,
            "watchers": self._watchers,
            "models": self._models,
            "tracing": self._tracing,
            "mcp": self._mcp_settings(),
            "mcp_resources": self._mcp_resources,
            "mcp_prompts": self._mcp_prompts,
            # Tool servers (2.11): names only, never a secret value.
            "capabilities": self._policy.describe(),
            "secrets": [{"name": sec.name, "required": sec.required, "min_length": sec.min_length}
                        for sec in self._policy.secrets.values()],
            "audit": {"path": self._audit_path},
            **({"package": dict(self._package)} if self._package else {}),
        }

    def manifest_json(self) -> str:
        return json.dumps(self.manifest())

    @property
    def schema_sql(self) -> str:
        """DDL for every `create_table=True` resource."""
        return "\n".join(self._schema_sql)

    def check(self) -> dict:
        """Validate the app through the Rust runtime without binding a port."""
        from . import _core

        return json.loads(_core.inspect_manifest(self.manifest_json()))

    def openapi(self) -> dict:
        from . import _core

        return json.loads(_core.openapi_for(self.manifest_json()))

    def typescript_client(self) -> str:
        """Generate a dependency-free typed TypeScript client."""
        from . import _core

        return _core.typescript_client(self.manifest_json())

    def context_pack(self) -> str:
        """A compact description of this app for an AI coding tool.

        Everything a model needs to extend the app correctly — routes, tools
        and their schemas, agents, behaviours, flows, context providers,
        memory, model aliases, security posture — in a few thousand tokens
        instead of the whole codebase. `webcortex context` prints it.
        """
        from . import contextpack

        return contextpack.build(self)


    def security_report(self) -> dict:
        """What is reachable without a credential, and what is gated.

        Printed by `webcortex check` so the public attack surface is something you
        read on every run rather than something you audit once.
        """
        auth_on = bool(self._auth["api_keys"]) or self._auth["jwt"] is not None
        public = [
            f"{r['method']} {r['path']}"
            for r in self._routes_with_default_root()
            if self._anonymous_may_call(r)
        ]
        return {
            "auth_configured": auth_on,
            "anonymous_scopes": self._auth["anonymous_scopes"],
            "cors_enabled": bool(self._cors),
            "cors_origins": (self._cors or {}).get("allow_origins", []),
            "rate_limited": bool(self._rate_limit),
            "security_headers": self._security_headers.get("enabled", True),
            "public_routes": public,
            "gated_tools": [
                r["tool"]["name"] or _derive_tool_name(r["method"], r["path"])
                for r in self._routes_with_default_root()
                if r.get("approval") == "required"
            ],
            "agents": [
                {
                    "name": a["name"],
                    "tools": a["tools"],
                    "handoffs": a.get("handoffs", []),
                    "scopes": a.get("scopes", []),
                    "token_budget": a.get("token_budget"),
                }
                for a in self._agents
            ],
            "flows": [
                {
                    "name": f["name"],
                    "kind": f["kind"]["kind"],
                    "scopes": f["scopes"],
                    "token_budget": f.get("token_budget"),
                }
                for f in self._flows
            ],
            "swarms": [dict(sw) for sw in self._swarms],
            "memories": [m["name"] for m in self._memories],
            "actuators": [
                {
                    "name": r["tool"]["name"] or _derive_tool_name(r["method"], r["path"]),
                    "route": f"{r['method']} {r['path']}",
                    "approval": r.get("approval", "never"),
                    "scopes": [*r["scopes"], *r["tool"]["scopes"]],
                }
                for r in self._routes
                if r.get("actuator")
            ],
            "actuator_warnings": self._actuator_warnings(auth_on),
            "devices": [
                {"name": d["name"], "kind": d["kind"], "pulled": d["source"] is not None,
                 "max_fps": d["max_fps"]}
                for d in self._devices
            ],
            "watchers": [
                {"name": w["name"], "device": w["device"], "agent": w["agent"],
                 "every_secs": w["every_secs"], "max_runs_per_hour": w["max_runs_per_hour"],
                 "webhook": (w["webhook"] or {}).get("url")}
                for w in self._watchers
            ],
            "start_halted": self.start_halted,
            "behaviours": [
                {
                    "name": b["name"],
                    "tools": b["tools"],
                    "scopes": b.get("scopes", []),
                    "max_steps": b["max_steps"],
                    "token_budget": b.get("token_budget"),
                }
                for b in self._behaviours
            ],
        }

    def _anonymous_may_call(self, route: dict) -> bool:
        """Whether a caller with no credential passes this route's scope check.

        The runtime gives such a caller exactly ``anonymous_scopes`` (``"*"``
        meaning every scope) and checks the route's scopes plus its tool
        scopes; an agent's, behaviour's or flow's route carries its
        ``expose_scopes`` as its scopes. A route whose every required scope is
        granted anonymously is as public as one that requires none, so
        ``anonymous_scopes("write")`` puts the write routes in
        ``public_routes``. With no authentication configured, a route that
        requires a scope anonymous callers lack answers 401 to everyone: it
        is unreachable, not public.
        """
        granted = set(self._auth["anonymous_scopes"])
        if "*" in granted:
            return True
        required = {*route["scopes"], *route["tool"]["scopes"]}
        return required <= granted

    def _actuator_warnings(self, auth_on: bool) -> list[str]:
        """Ways the physical surface is easier to reach than it should be."""
        out = []
        actuators = [r for r in self._routes if r.get("actuator")]
        if actuators and not auth_on:
            out.append(
                "actuators exist but no authentication is configured: anyone who can reach "
                "the port can move hardware, and can release the emergency stop"
            )
        for r in actuators:
            label = f"{r['method']} {r['path']}"
            if not r["scopes"] and not r["tool"]["scopes"]:
                out.append(f"actuator {label} requires no scope")
            if r["tool"]["expose"] and r.get("approval") != "required":
                out.append(
                    f"actuator {label} is an agent tool without approval='required': "
                    "a model can move it unattended"
                )
        return out

    def doctor(self, *, online: bool = False, url: str | None = None, key: str | None = None) -> dict:
        """Check this app is ready to run: `webcortex doctor`.

        Returns ``{"ok", "summary", "checks": [{id, status, message, hint, code?}]}``
        with ``status`` in ``ok | warn | fail``. Key values are never read
        into the report, only whether they are set. ``online=True`` also
        probes each model provider's endpoint with a short timeout.
        """
        from .diagnostics import doctor

        return doctor(self, online=online, url=url, key=key)

    def status(self, *, url: str | None = None, key: str | None = None) -> dict:
        """The running app's live view, from ``GET {control_prefix}/status``.

        Uses ``key`` or ``$WEBCORTEX_API_KEY`` (admin scope once auth is on).
        """
        from .diagnostics import fetch_status

        return fetch_status(self, url=url, key=key)

    def traces(self, *, url: str | None = None, key: str | None = None) -> dict:
        """The running app's recent traces, from ``GET {control_prefix}/traces``.

        Args:
            url: The running app's base URL (default: ``WEBCORTEX_HOST``/``PORT``
                or the app's own host and port).
            key: An admin API key or JWT (default: ``$WEBCORTEX_API_KEY``, then
                ``$WEBCORTEX_TOKEN``).

        Returns:
            ``{"enabled", "kept", "capacity", "traces": [...], "export": {...}}``,
            newest trace first. Each entry has ``trace_id``, ``name``, ``status``,
            ``duration_ms``, ``spans``, ``model_calls``, ``tool_calls``,
            ``input_tokens``, ``output_tokens`` and ``errors``.

        Example::

            for t in app.traces()["traces"][:5]:
                print(t["name"], t["duration_ms"], t["input_tokens"] + t["output_tokens"])
        """
        from .diagnostics import fetch_control

        return fetch_control(self, "/traces", url=url, key=key)

    def trace(self, trace_id: str = "latest", *, url: str | None = None, key: str | None = None) -> dict:
        """One trace of the running app, with every span.

        Args:
            trace_id: The id from a run result's ``trace_id``, the
                ``x-webcortex-trace`` response header, or ``"latest"``.
            url: The running app's base URL, as for :meth:`traces`.
            key: An admin credential, as for :meth:`traces`.

        Returns:
            The trace summary plus ``"spans"``: each with ``span_id``,
            ``parent_span_id``, ``kind`` (``agent | model | tool | flow |
            behaviour | handoff | output``), ``name``, ``start_ms``,
            ``duration_ms``, ``status``, ``code`` when it failed, and
            ``attributes``. Raises :class:`webcortex.diagnostics.StatusError`
            (``WC219``) when the trace is not held.

        Example::

            run = httpx.post(url + "/agents/desk", json={"input": "hi"}).json()
            for span in app.trace(run["trace_id"])["spans"]:
                print(span["name"], span["duration_ms"])
        """
        from .diagnostics import fetch_control

        return fetch_control(self, f"/traces/{trace_id}", url=url, key=key)

    # ------------------------------------------------------------------
    # Evals
    # ------------------------------------------------------------------

    def eval(
        self,
        name: str,
        *,
        target: str,
        input: Any,
        expect: dict | None = None,
        check: Callable[[dict], Any] | None = None,
        scopes: Sequence[str] = (),
        description: str = "",
    ) -> None:
        """Declare an eval: one call to a tool, and what must be true of the result.

        ``webcortex eval`` runs every declared eval in-process (no port is
        bound) and exits 1 if any fails. With a recorded cassette the model's
        responses are replayed, so the eval costs no tokens, needs no key and
        gives the same answer every time, while the tools, scopes, handoffs,
        budgets and flows around the model run for real. See
        :func:`webcortex.evals.run_evals` for the modes.

        Args:
            name: Unique; also the cassette's file name (``evals/<name>.json``).
            target: The tool to call: an agent, flow, behaviour or route exposed
                with ``tool=True``.
            input: The arguments, as a dict. A string is shorthand for
                ``{"input": <string>}``, which is what an agent takes.
            expect: Deterministic checks on the result, all optional:
                ``status`` (default ``"completed"`` for a run), ``code``,
                ``output_contains`` / ``output_not_contains`` (a string or a
                list), ``output_matches`` (a regular expression), ``data`` (a
                subset the structured answer must contain), ``tools_called`` (an
                ordered subsequence of the tools called), ``tools_not_called``,
                ``path`` (the agents a run passed through), ``max_steps``,
                ``max_tokens`` (a ceiling on the request tree's tokens),
                ``max_model_calls``.
            check: A function called with the result; raising, or returning
                ``False`` or a string, fails the eval (the string is the reason).
            scopes: The scopes the eval's caller (principal ``eval``) holds.
            description: One line for the report.

        Returns:
            None.

        Example::

            app.eval("refund_goes_to_billing", target="front_desk",
                     input="I was charged twice",
                     expect={"path": ["front_desk", "billing"],
                             "tools_called": ["lookup_invoice"],
                             "max_tokens": 6000})
        """
        from .evals import declare

        self._evals.append(declare(self, name, target=target, input=input, expect=expect,
                                   check=check, scopes=scopes, description=description))

    def run_evals(self, *, mode: str = "auto", directory: str = "evals",
                  only: Sequence[str] | None = None) -> dict:
        """Run the declared evals and return the report ``webcortex eval`` prints.

        Args:
            mode: ``"auto"`` (replay when a cassette exists, else live),
                ``"replay"`` (a missing cassette fails the eval), ``"live"``
                (always ask the providers) or ``"record"`` (ask the providers and
                write each cassette).
            directory: Where cassettes are read from and written to.
            only: Run just these evals, by name.

        Returns:
            ``{"ok", "passed", "failed", "total", "tokens", "results": [...]}``;
            each result has ``name``, ``target``, ``mode``, ``ok``, ``failures``,
            ``status``, ``tokens``, ``duration_ms`` and ``trace_id``.

        Example::

            report = app.run_evals(mode="replay")
            assert report["ok"], report["results"]
        """
        from .evals import run_evals

        return run_evals(self, mode=mode, directory=directory, only=only)

    def run(self) -> None:
        """Boot the runtime and serve. Blocks."""
        from . import _core

        workers = _check_workers(self.workers) or default_worker_count()
        dispatcher = Dispatcher(self._handlers, workers)
        try:
            _core.serve(self.manifest_json(), dispatcher, workers)
        except KeyboardInterrupt:
            pass
        finally:
            dispatcher.shutdown()


# ----------------------------------------------------------------------
# Server settings
# ----------------------------------------------------------------------


def resolve_port(default: Any) -> int:
    """The port to bind: ``$WEBCORTEX_PORT`` when set, else ``default``.

    Refused with a message that names the setting, rather than surfacing as
    ``int()``'s "invalid literal" or the core's "expected u16".
    """
    raw = os.environ.get("WEBCORTEX_PORT")
    source = "WEBCORTEX_PORT" if raw is not None else "port"
    value = raw if raw is not None else default
    try:
        if isinstance(value, bool):
            raise ValueError
        port = int(str(value).strip())
    except (TypeError, ValueError):
        port = -1
    if not 0 <= port <= 65535:
        raise ValueError(f"invalid application: {source}={value!r} is not a port number (0-65535)")
    return port


# RFC 9110 (formerly RFC 7230) `token`: what a header name may contain.
_HEADER_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

# Headers with a meaning of their own to clients, browsers, proxies or this
# runtime. Reading a key from one would either never see it (a proxy strips
# or rewrites it), leak it (a browser sends cookies everywhere), or shadow the
# runtime's own use of it (`authorization` carries bearer tokens).
_RESERVED_KEY_HEADERS = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie", "host",
    "content-type", "content-length", "content-encoding", "transfer-encoding",
    "connection", "keep-alive", "upgrade", "te", "trailer", "expect",
    "origin", "referer", "user-agent", "accept", "accept-encoding",
    "if-none-match", "traceparent", "tracestate", "forwarded",
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
})
# Set by browsers (`sec-fetch-site`, `sec-websocket-key`) or meant for proxies.
_RESERVED_KEY_HEADER_PREFIXES = ("sec-", "proxy-")


def _api_key_header(value: Any) -> str:
    """Validate ``WebCortex(api_key_header=...)`` and return it lower-cased."""
    if not isinstance(value, str) or not _HEADER_TOKEN.fullmatch(value):
        raise ValueError(
            f"WebCortex: api_key_header={value!r} is not a valid HTTP header name "
            "(letters, digits and !#$%&'*+-.^_`|~ only, e.g. 'x-api-key')"
        )
    header = value.lower()
    if header in _RESERVED_KEY_HEADERS or header.startswith(_RESERVED_KEY_HEADER_PREFIXES):
        raise ValueError(
            f"WebCortex: api_key_header={value!r} is a header clients, browsers or proxies already "
            "use for something else; pick a name of your own, e.g. 'x-api-key' or 'x-service-key'"
        )
    return header


# The algorithms `app.jwt()` accepts: HMAC, RSA PKCS#1, ECDSA P-256/P-384, Ed25519.
JWT_ALGORITHMS = ("HS256", "HS384", "HS512", "RS256", "RS384", "RS512", "ES256", "ES384", "EdDSA")


def _positive_int(who: str, name: str, value: Any, *, allow_zero: bool = False) -> int:
    floor = 0 if allow_zero else 1
    if isinstance(value, bool) or not isinstance(value, int) or value < floor:
        raise ValueError(f"{who}: {name}={value!r} must be an int of at least {floor}")
    return value


def _check_workers(workers: Any) -> int | None:
    if workers is None:
        return None
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 0:
        raise ValueError(
            f"invalid application: workers={workers!r} must be a positive int (or None/0 to derive it)"
        )
    return workers


# ----------------------------------------------------------------------
# Handler binding
# ----------------------------------------------------------------------


def _behaviour_input_schema(fn: Callable) -> dict:
    """Derive the payload schema from the handler's `input` annotation.

    A behaviour signature is `(ctx, input)`. Annotating `input` with a dataclass
    gives agents a precise tool schema for free; leaving it bare accepts any
    object.
    """
    hints = _schema.type_hints(fn)

    params = [p for p in inspect.signature(fn).parameters]
    if len(params) < 2:
        return {"type": "object", "properties": {}}

    annotation = hints.get(params[1], inspect.Parameter.empty)
    schema = _schema.json_schema_for(annotation)
    if schema.get("type") == "object" and "properties" in schema:
        return schema
    return {"type": "object", "properties": {}, "additionalProperties": True}


def _tool_extras(who: str, title: Any, destructive: Any, open_world: Any, examples: Any) -> dict:
    """The agent-surface fields of a route's ``tool`` entry, checked."""
    out: dict = {}
    if title is not None:
        if not isinstance(title, str):
            raise ValueError(f"{who}: title must be a string")
        if title:
            out["title"] = title
    for key, value in (("destructive", destructive), ("open_world", open_world)):
        if value is not None:
            if not isinstance(value, bool):
                raise ValueError(f"{who}: {key} must be True, False or None")
            out[key] = value
    if examples is not None:
        if isinstance(examples, (str, bytes, dict)) or not isinstance(examples, Iterable):
            raise ValueError(f"{who}: examples must be a list of argument dicts")
        items = []
        for i, ex in enumerate(examples):
            if not isinstance(ex, dict):
                raise ValueError(f"{who}: examples[{i}] must be a dict of arguments")
            items.append(jsonable(ex))
        if items:
            out["examples"] = items
    return out


def _allowed_hosts(hosts: Any) -> list[str]:
    """``allowed_hosts=`` checked: host names (no scheme, port or path), lower-cased."""
    if hosts is None:
        return []
    if isinstance(hosts, (str, bytes)) or not isinstance(hosts, Iterable):
        raise ValueError("WebCortex: allowed_hosts= is a list of host names, e.g. ['tools.internal']")
    out = []
    for h in hosts:
        if not isinstance(h, str) or not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
                                                       r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\]", h):
            raise ValueError(f"WebCortex: allowed_hosts entry {h!r} is not a host name (no scheme, port or path)")
        out.append(h.lower())
    return out


def _call_limits(who: str, timeout: Any, max_output: Any, on_overflow: Any, untrusted: Any,
                 audit_args: Any) -> dict:
    """A route's per-call limits as manifest keys; only what was declared."""
    out: dict = {}
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 86_400 \
                or timeout != timeout:
            raise ValueError(f"{who}: timeout is a number of seconds above 0")
        out["timeout_secs"] = timeout
    if max_output is not None:
        out["max_output_bytes"] = _positive_int(who, "max_output", max_output)
    if on_overflow not in ("error", "truncate"):
        raise ValueError(f"{who}: on_overflow is 'error' or 'truncate'")
    if on_overflow != "error":
        out["on_overflow"] = on_overflow
    if untrusted is not None:
        if untrusted not in (True, False, "wrap") or isinstance(untrusted, int) and not isinstance(untrusted, bool):
            raise ValueError(f"{who}: untrusted is True, False or 'wrap'")
        out["untrusted"] = untrusted
    if audit_args not in ("digest", "redacted"):
        raise ValueError(f"{who}: audit_args is 'digest' or 'redacted'")
    if audit_args != "digest":
        out["audit_args"] = audit_args
    return out


def _resource_uri(uri: Any, who: str) -> str:
    """``uri`` when it is a usable MCP resource URI or level-1 template."""
    if not isinstance(uri, str) or not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:.", uri or ""):
        raise ValueError(f"{who}: {uri!r} is not a resource URI (e.g. notes://recent or notes://{{id}})")
    if uri.split(":", 1)[0].lower() == "webcortex":
        raise ValueError(f"{who}: the webcortex:// scheme is reserved for the framework's own resources")
    for var in re.findall(r"\{([^{}]*)\}", uri):
        if not re.fullmatch(r"[A-Za-z0-9_]+", var):
            raise ValueError(f"{who}: {{{var}}} is not a level-1 template variable (a plain name)")
    return uri


def _resource_handler(fn: Callable, mime_type: str) -> Callable:
    """``fn`` with a ``str`` result sent as text and ``bytes`` as a blob, under
    ``mime_type`` (plain text / octet-stream when that is a JSON type)."""
    json_type = mime_type.split(";")[0].strip().lower() in ("application/json", "") \
        or mime_type.split(";")[0].strip().lower().endswith("+json")

    def shape(value: Any) -> Any:
        if isinstance(value, str):
            return Response(value, content_type="text/plain; charset=utf-8" if json_type else mime_type)
        if isinstance(value, (bytes, bytearray, memoryview)):
            return Response(bytes(value), content_type="application/octet-stream" if json_type else mime_type)
        return value

    if _is_async_callable(fn):
        @functools.wraps(fn)
        async def async_resource(*args: Any, **kwargs: Any) -> Any:
            return shape(await fn(*args, **kwargs))

        return async_resource

    @functools.wraps(fn)
    def resource(*args: Any, **kwargs: Any) -> Any:
        return shape(fn(*args, **kwargs))

    return resource


def _is_str_annotation(annotation: Any) -> bool:
    """``str``, ``Optional[str]`` or ``str | None``."""
    import typing

    if annotation is str:
        return True
    args = typing.get_args(annotation)
    return bool(args) and str in args and all(a in (str, type(None)) for a in args)


def _path_params(path: str) -> list[str]:
    # `{*rest}` is a wildcard; the router binds it under the name `rest`.
    return [
        seg[1:-1].lstrip("*") for seg in path.split("/") if seg.startswith("{") and seg.endswith("}")
    ]


def _request_param(fn: Callable) -> str | None:
    """Name of the parameter that should receive the Request, if any.

    Annotations are resolved first. Under `from __future__ import annotations`
    `r: Request` is the string "Request", which an identity check misses.
    """
    hints = _schema.type_hints(fn)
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
    hints = _schema.type_hints(fn)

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
            return await _bridge_acollect(call(req), f"handler {name!r}")

        async_gen_handler.__name__ = name
        async_gen_handler.__webcortex_binder__ = binder
        return async_gen_handler

    if _is_async_callable(fn):

        async def async_handler(req: Request) -> Any:
            return await call(req)

        async_handler.__name__ = name
        async_handler.__webcortex_binder__ = binder
        return async_handler

    def sync_handler(req: Request) -> Any:
        return call(req)

    sync_handler.__name__ = name
    sync_handler.__webcortex_binder__ = binder
    # What the native dispatcher calls instead of this wrapper: it binds with
    # `binder` and calls `fn` itself, positional-only parameters first.
    sync_handler.__webcortex_native__ = (fn, binder, tuple(positional))
    return sync_handler


class _CallContext:
    """What a tool call runs inside (2.11): the guard's deadline (the tool's
    timeout, so an upstream or a program stops with the call), the tool's
    output cap for upstream reads, and, when the app is strict, the
    tripwire's scope. A tripwire refusal the tool caught and swallowed still
    fails the call."""

    __slots__ = ("app", "timeout", "max_output", "_tokens", "_deadline", "_scope", "_state")

    def __init__(self, app: "WebCortex", timeout: float | None, max_output: int | None) -> None:
        self.app, self.timeout, self.max_output = app, timeout, max_output

    def __enter__(self) -> "_CallContext":
        import time

        app = self.app
        seconds = self.timeout if self.timeout is not None else app.request_timeout
        self._tokens = _guard.TOOL_MAX_OUTPUT.set(self.max_output or app._tool_max_output)
        self._deadline = _guard.deadline_scope(time.monotonic() + float(seconds))
        self._deadline.__enter__()
        self._scope = self._state = None
        if app._policy.enforce == "strict":
            # The tripwire (a PEP 578 audit hook, installed once per process) watches
            # this call: a connection, program or file write the app does not declare
            # is refused, WC719. A tripwire, not a sandbox.
            if not _guard._core.tripwire_installed():
                _install_tripwire()
            self._scope = _guard.scope(app._policy)
            self._state = self._scope.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        try:
            if self._scope is not None:
                self._scope.__exit__(exc_type, exc, tb)
        finally:
            self._deadline.__exit__(exc_type, exc, tb)
            _guard.TOOL_MAX_OUTPUT.reset(self._tokens)
        violation = self._state.violation if self._state is not None else None
        if violation is not None and not isinstance(exc, _guard.GuardError):
            raise violation
        return False


def _install_tripwire() -> None:
    """Install the shared core's audit hook, priming ``tempfile.gettempdir()`` first: the hook
    asks it for the temp directory, and its first call writes a probe file, which re-enters the
    hook and deadlocks on tempfile's own lock (filed in SHARED_CHANGE_REQUESTS)."""
    import subprocess
    import tempfile

    tempfile.gettempdir()
    # CPython 3.14 on Linux starts most subprocesses through os.posix_spawn, which raises its
    # own audit event after subprocess.Popen's; the shared core lets a declared program through
    # only on the Popen event, so strict mode refused app.program(...).run(). Until the shared
    # core accepts a declared path on os.posix_spawn too (requested of Jongo, which owns it),
    # Popen keeps to fork_exec while the tripwire is installed.
    subprocess._USE_POSIX_SPAWN = False
    _guard._core.install_tripwire()


def _in_call_context(app: "WebCortex", fn: Callable, timeout: float | None, max_output: int | None) -> Callable:
    """``fn`` wrapped to run inside :class:`_CallContext`, keeping its
    signature (``functools.wraps``), sync or async as it was."""
    if getattr(fn, "__webcortex_call_context__", False):
        return fn
    if inspect.isasyncgenfunction(fn) or inspect.isasyncgenfunction(getattr(fn, "__call__", None)):

        @functools.wraps(fn)
        async def agen(*args: Any, **kwargs: Any) -> Any:
            with _CallContext(app, timeout, max_output):
                async for item in fn(*args, **kwargs):
                    yield item

        wrapper: Any = agen
    elif _is_async_callable(fn):

        @functools.wraps(fn)
        async def acall(*args: Any, **kwargs: Any) -> Any:
            with _CallContext(app, timeout, max_output):
                return _materialize(await fn(*args, **kwargs))

        wrapper = acall
    elif inspect.isgeneratorfunction(fn) or inspect.isgeneratorfunction(getattr(fn, "__call__", None)):
        # The body of a generator runs as it is iterated, after a plain wrapper has returned:
        # iterate it inside the context, so strict mode, the deadline and the output cap apply
        # to every step (review round 1: a sync-generator tool ran wholly outside them).

        @functools.wraps(fn)
        def gen(*args: Any, **kwargs: Any) -> Any:
            with _CallContext(app, timeout, max_output):
                yield from fn(*args, **kwargs)

        wrapper = gen
    else:

        @functools.wraps(fn)
        def call(*args: Any, **kwargs: Any) -> Any:
            with _CallContext(app, timeout, max_output):
                return _materialize(fn(*args, **kwargs))

        wrapper = call
    wrapper.__webcortex_call_context__ = True
    return wrapper


def _materialize(value: Any, depth: int = 0) -> Any:
    """``value`` with everything the encoder would evaluate later evaluated now, inside the call's
    scope, deadline and slot (review round 4, B1: ``map(...)``, a generator expression, ``zip``,
    a dict view, a custom iterable or a ``model_dump()`` ran after the scope had exited, outside
    strict mode). Each conversion is the encoder's own (``_bridge._fallback``), so what is sent is
    unchanged; a Response, bytes and plain JSON values are left as they are."""
    from ._bridge import Response, _fallback

    if value is None or isinstance(value, (str, bool, int, float, bytes, bytearray, memoryview, Response)):
        return value
    if depth > 200:
        raise ValueError("the result nests more than 200 levels deep")
    if isinstance(value, dict):
        return {k: _materialize(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_materialize(v, depth + 1) for v in value]
    converted = _fallback(value)
    if converted is value:
        return value
    return _materialize(converted, depth + 1)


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

    # Native since 2.10.0 (`_core.Binder`), with the 2.9.1 rules: per
    # parameter in signature order, the Request itself for `request_param`;
    # every `?name=` value for a sequence-typed parameter given only in the
    # query; else `req.get(name)`; a missing one takes its default or is a 422
    # with this message; the value then goes through `schema.coerce`, run from
    # a plan `schema.coercion_plan` compiles once (when the Dispatcher is
    # built, so names defined after the route still resolve).
    return _core.Binder(
        [(name, annotation, default, name in sequence_params, f"missing required parameter {name!r}")
         for name, annotation, default in params],
        request_param, inspect.Parameter.empty)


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


_SQL_TYPES = {
    int: "INTEGER",
    float: "REAL",
    str: "TEXT",
    bool: "INTEGER",
    bytes: "BLOB",
}


_SQL_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESOURCE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


def _sql_type(typ: Any) -> str:
    """The column type for a field annotation. ``Optional[float]`` is a REAL
    column that may hold NULL, not TEXT."""
    import typing as _t
    import types as _types

    for _ in range(8):
        origin = _t.get_origin(typ)
        if origin is _t.Annotated:
            typ = _t.get_args(typ)[0]
        elif origin in (_t.Union, _types.UnionType):
            args = [a for a in _t.get_args(typ) if a is not type(None)]
            if len(args) != 1:
                break
            typ = args[0]
        elif getattr(typ, "__supertype__", None) is not None:
            typ = typ.__supertype__
        else:
            break
    try:
        return _SQL_TYPES.get(typ, "TEXT")
    except TypeError:  # unhashable annotation
        return "TEXT"


def _create_table_sql(table: str, fields: dict[str, type], primary_key: str) -> str:
    cols = []
    for name, typ in fields.items():
        sql_type = _sql_type(typ)
        if name == primary_key:
            cols.append(
                f"  {name} {sql_type} PRIMARY KEY"
                # SQLite lets a non-INTEGER primary key be NULL unless told otherwise.
                + (" AUTOINCREMENT" if sql_type == "INTEGER" else " NOT NULL")
            )
        else:
            cols.append(f"  {name} {sql_type}")
    body = ",\n".join(cols)
    return f"CREATE TABLE IF NOT EXISTS {table} (\n{body}\n);"
