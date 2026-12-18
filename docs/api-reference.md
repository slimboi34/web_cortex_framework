# API reference

```python
from webcortex import WebCortex, ToolServer, Request, Response, HTTPError, free_threaded, guard
```

## `WebCortex(name, **options)`

```python
app = WebCortex(
    "myapp",
    description="",
    version="0.1.0",
    database=None,           # "sqlite://./app.db"
    templates=None,          # "templates"
    host="127.0.0.1",
    port=8000,
    workers=None,            # None = CPU count
    control_prefix="/_webcortex",
    request_timeout=30,
    agent_timeout=600,       # agent, flow and behaviour routes
    shutdown_timeout=25,
    start_halted=False,      # boot with the emergency stop engaged
    max_connections=10_000,  # open connections incl. WebSockets; past it 503 WC218; 0 = no cap
    api_key_header="x-api-key",  # 2.9: the header API keys are read from
    allowed_hosts=None,      # 2.11: Host names accepted on a loopback bind (DNS rebinding check)
    tool_max_output=1_048_576,  # 2.11: bytes of a tool result on MCP and the CLI (WC716)
    tool_max_concurrent=8,   # 2.11: tool calls at once on MCP and the CLI (WC717)
    audit=None,              # 2.11: a JSONL audit-log path, or "-" for stderr
)
```

`start_halted=True` boots with every `actuator=True` route refusing (423 `WC502`) until
`webcortex release`: see [Vision and robotics](vision-and-robotics.md#actuators-and-the-emergency-stop).
`api_key_header` must be a valid HTTP header name; it is lower-cased, and `authorization`,
`cookie` and other reserved names are refused (`ValueError`).

`allowed_hosts` turns on the `Host` check for a loopback bind: a request whose `Host` is not
`localhost`, `127.0.0.1`, `[::1]` or one of these names is refused with 403 `WC731` (a page that
rebinds its own name to 127.0.0.1 sends that name). A `ToolServer` always checks.

## `ToolServer(name, *, version=None, description="", instructions=None, package=None, request_timeout=60, tool_max_output=1_048_576, tool_max_concurrent=8, audit=None, allowed_hosts=None, **options)`

A `WebCortex` app that is a standalone tool server for another system: its own MCP server and
agent CLI, in its own package. `version` defaults to the owning distribution's (`package`, else
the one that ships the calling module; `"0+local"` when there is none); the built-in
`webcortex_*` tools are off; strict mode is on; over HTTP it serves only MCP and always checks
`Host`; an upstream that needs `allow_http` or `allow_private` and lacks it is a declaration error.
`app.main(argv=None)` is the console-script entry (`[project.scripts] acme = "acme_tools.server:main"`).

---

## Routes

### `app.route(method, path, **opts)` and shorthands

`app.get` · `app.post` · `app.put` · `app.patch` · `app.delete`

```python
@app.get("/items/{id}", tool=True, scopes=["read"])
def get_item(id: int) -> dict: ...
```

Shared options on every route-declaring call:

| Option | Default | |
|---|---|---|
| `tool` | `False` | Expose as an agent tool |
| `tool_name` | derived | Override the generated name |
| `scopes` | `()` | Required to reach the route at all |
| `approval` | `"never"` | `"required"` gates agent, behaviour and MCP calls, not a direct HTTP call; a flow may not contain such a tool (boot error) |
| `actuator` | `False` | Moves hardware: refused with 423 `WC502` while the emergency stop is engaged ([details](vision-and-robotics.md#actuators-and-the-emergency-stop)) |
| `read_only` | by method | MCP hint |
| `idempotent` | by method | MCP hint |
| `summary` | docstring | |
| `description` | docstring | Replaces the docstring as the tool's description (`route` and the shorthands) |
| `title` | `summary` | A human name: MCP `title`, the CLI's help heading |
| `destructive` | not declared | Whether a call may destroy something. Not declared, a tool that is not read-only counts as destructive: MCP omits `destructiveHint` (clients assume `true`) and the agent CLI asks for `--yes` ([rules](mcp.md#destructive-tools)) |
| `open_world` | proxies and actuators | MCP `openWorldHint` |
| `examples` | `None` | Argument dicts shown in CLI help, `describe` and AGENTS.md; never sent in an MCP description |
| `resource` | `None` | Also offer this GET route as an MCP resource at this URI or level-1 template (`"notes://{id}"`) |
| `timeout` | `request_timeout` | Seconds a tool call may take (`WC203`); guard helpers stop at the same deadline |
| `max_output` | `tool_max_output` | Bytes of the encoded result on MCP and the CLI (`WC716`) |
| `on_overflow` | `"error"` | `"truncate"` cuts a string or a list at `max_output` and marks the result `truncated` |
| `untrusted` | `open_world` | Results are content from outside the server's control: marked in `_meta` and the CLI envelope; `"wrap"` also fences the text block |
| `audit_args` | `"digest"` | `"redacted"` writes argument values (redacted, 500 characters each) to the audit log |

`app.agent`, `app.behaviour` and `app.flow` take `title`, `destructive`, `open_world` and
`examples` too.

Typed parameters are converted to their annotations, but a value that cannot be converted
reaches the handler unchanged: see [Routing](routing.md#two-handler-styles).

### `app.static(method, path, body, *, status=200, **opts)`

Constant response, serialised at boot.

### `app.query(method, path, sql, *, params=(), returns="many", **opts)`

Bind a route to SQL. `returns` is `"many"` · `"one"` · `"affected"` (`{"affected", "last_insert_id"}`,
with `last_insert_id` `null` unless a row was inserted). A param named `@principal` binds the
root principal's id. An integer outside the 64-bit range is refused (400 `WC211`), not rounded.

### `app.resource(name, *, fields, **opts)`

```python
app.resource(
    "items",
    fields={"id": int, "name": str},
    table=None,              # defaults to name
    primary_key="id",
    tools=False,
    scopes=(),               # shorthand for both below
    read_scopes=None,
    write_scopes=None,
    create_table=True,
)
```

Returns a `Resource`. Generates five routes. Bodies are validated against the advertised
schema (422 `WC206` for a missing field, an unknown key or a wrong type); `PUT` replaces every
writable field; the list is newest first, `limit` 1–1000 (default 50). See
[Routing](routing.md#resource).

### `app.page(path, template, **opts)`

```python
app.page("/", "index.html",
         sql=None, params=(), returns="many", bind="data",
         data=None, status=200, scopes=(), method="GET")
```

Pass `sql=` **or** `data=`, never both. The template's extension sets the content type
(`.html` → `text/html`, `.txt` → `text/plain`, `.json` → `application/json`, `.xml`, `.svg`):
see [Frontend](frontend.md#escaping).

### `app.page_handler(path, template, *, status=200, scopes=())`

Decorator. The function returns a dict used as template context.

### `app.static_files(path, directory, *, index=None, cache_secs=3600)`

### `app.upstream(name, base_url, *, headers=None, bearer_env=None, timeout_ms=30000, max_response_bytes=67108864, bearer=None, redirects=0, allow_private=False, allow_http=False, ca_file=None) -> guard.Upstream`

A proxy route buffers the upstream's answer; one over `max_response_bytes` (64 MiB) is a 502 `WC217`.
Repeated query keys are forwarded as sent.

2.11: it returns a handle tool code calls the API through: `acme.get("/issues/{id}", id=7).json()`
(also `head`, `post`, `put`, `patch`, `delete`, `request`; `params=`, `json=`, `data=`, `headers=`,
`check=False`). Each path variable is encoded as one segment. The handle reaches this origin only,
connects to the address it vetted (loopback, private and link-local only with `allow_private=True`,
cloud metadata never), follows no redirect unless `redirects=N` (each hop vetted, credentials
dropped on an origin change), needs `allow_http=True` for plain `http://`, verifies TLS (a private CA
through `ca_file`), and reads at most the smaller of `max_response_bytes` and the calling tool's
`max_output`. `bearer=app.secret("NAME")` is `bearer_env="NAME"` plus redaction; a header value may
be a Secret. A non-2xx answer raises `WC706` with the upstream's status mapped to the CLI's exit
code (401/403 → 4, 404 → 3, 429 → 6); unreachable or slow is `WC210` (exit 7).

### `app.secret(name, *, required=True, min_length=8) -> guard.Secret`

A secret by name (`UPPER_CASE`): the environment variable, else the file named by `NAME_FILE`.
It never prints; its value (and its base64 and URL-encoded forms) is scrubbed from results, errors
and logs; the manifest, install entries and `doctor` name it, never its value. Missing, shorter
than `min_length` or a placeholder: the call that needs it fails with `WC106` (exit 8).

### `app.files(name, path, *, write=False, max_bytes=1_048_576, symlinks=False, create=False, hardlinks=False) -> guard.Root`

A directory tools may use by name: `read_text`, `read_bytes`, `write_text`, `write_bytes`, `list`,
`exists`, `open`, `resolve`. Names are relative: `..`, absolute paths, drives, streams, `~` and
reserved device names are `WC707`. Opened one component at a time without following links
(`WC708`; `symlinks=True` follows links that stay inside), regular files only, up to `max_bytes`
(`WC709`; an open stream and a file that grows while read too), read-only unless `write=True`
(`WC710`; an overwrite keeps the file's mode). A file with other hard links is `WC708` unless
`hardlinks=True` (it may be a file outside the root). The root is held open from the start, so
replacing the directory later does not redirect it. `create=True` makes the directory (0700).

### `app.program(name, path=None) -> guard.Program`

A program tools may run: `app.program("git").run("log", "-n", "5")`. Found once (on `PATH`, or the
absolute `path`) and pinned; run from a list of arguments, never a shell (`WC711`), with a rebuilt
environment, its process group killed at the timeout, and capped output (`WC712`).

### `app.capabilities(*, strict=None)`

`strict=True` adds the strict-mode tripwire (a Python audit hook): during a tool call a connection,
lookup, listener, program, file write or sqlite file the app does not declare is refused with
`WC719`, in the common ways code goes around the helpers ([the list](tool-servers.md#strict-mode-a-tripwire-not-a-sandbox)).
It is a tripwire, not a sandbox: C code without an audit event, ctypes and what a permitted child
process does step around it. Default: strict on a `ToolServer`, helpers-only on a plain app. Called once.

### `app.proxy(method, path, *, upstream, rewrite=None, **opts)`

Forwards only `content-type` and `accept`, never the caller's credentials. A `3xx` from the
upstream is relayed with its `Location`, never followed.

---

## Agent surfaces

The same declarations are an MCP server and an agent CLI. See [MCP server](mcp.md) and
[Agent CLI](agent-cli.md).

### `@app.tool(name=None, *, description="", title=None, read_only=None, idempotent=None, destructive=None, open_world=None, scopes=(), approval="never", actuator=False, examples=None, expose_at=None, timeout=None, max_output=None, on_overflow="error", untrusted=None, audit_args="digest")`

Function-first sugar: exactly `@app.post(expose_at or "/tools/<name>", tool=True, tool_name=name, ...)`.
The name defaults to the function's.

### `@app.mcp_resource(uri, *, name=None, title="", description="", mime_type="application/json", scopes=(), expose_at=None, untrusted=True, max_output=None, timeout=None)`

`uri` is fixed (`notes://recent`) or an RFC 6570 level-1 template (`notes://{id}`) whose
variables are exactly the function's parameters. Served by `GET /resources/<name>[/{param}...]`
(or `expose_at`). Returning `str` gives text, `bytes` a blob, anything else JSON. The
`webcortex://` scheme is reserved; a gated route cannot be a resource (boot error).

### `@app.mcp_prompt(name=None, *, title="", description="", scopes=(), expose_at=None)`

Every parameter must be annotated `str`. Return a `str` (one user message) or a list of
`{"role": "user" | "assistant", "content": str}`. Served by `POST /prompts/<name>`.

### `app.mcp(*, instructions=None, page_size=200, builtins=True, output_schemas=True, mount=None)`

| Option | Default | |
|---|---|---|
| `instructions` | the app's `description` | What the server tells a client about itself |
| `page_size` | `200` | Items per page of each list method |
| `builtins` | `True` | Offer the `webcortex_*` tools and `webcortex://` resources to callers who may read the control plane |
| `output_schemas` | `True` | Advertise each tool's `outputSchema` and hold results to it (`WC326` on a mismatch) |
| `mount` | `None` | A second path serving the same endpoint, e.g. `"/mcp"` |

### `app.cli(argv=None, *, prog=None) -> int`

The app's own agent CLI, for a console script: `raise SystemExit(app.cli())`.

### `app.agent_tools(*, scopes=None, key=None, token=None, allow=None, read_only=False, confirm=None, max_tool_calls=200, workers=None) -> AgentTools`

The app's tools for a model loop you run with your own SDK client. A context manager.
`tools.tool_schemas(format="anthropic"|"openai"|"mcp") -> list[dict]`;
`tools.execute_tool_call(call, *, format=None) -> dict` runs an Anthropic `tool_use` block, an
OpenAI tool call or `{"name", "arguments"}` (dicts or SDK objects) and returns the result block;
`tools.execute_tool_calls(calls)` does every call in a response; `tools.names`;
`tools.system_note`. Approval-gated tools are never offered (`WC314`); destructive ones need
`confirm(name, arguments)` (`WC327`); `max_tool_calls` per tool set (`WC407`). See
[Your AI API](your-ai-api.md).

### `app.tool_schemas(format="anthropic", **kw) -> list[dict]` · `app.execute_tool_call(call, *, format=None, **kw) -> dict`

The same, without a `with` block: `**kw` are `agent_tools`'s, and the tool set for them is
built once and kept for the process.

### `webcortex.testing.MCPTestClient(app, *, scopes=None, key=None, token=None, protocol="2026-07-28", mode="live", cassette=None, actuators=False)`

In-process MCP for tests: `list_tools()`, `call(name, **args) -> ToolResult` (`is_error`, `data`,
`error_code`, `progress`), `read(uri)`, `list_resources()`, `list_resource_templates()`,
`list_prompts()`, `get_prompt(name, **args)`, `rpc(method, params)`. See [MCP server](mcp.md#testing).

## Security

### `app.api_key(env_var, *, id, scopes=())`

Read from the header `api_key_header` names (`x-api-key`). A secret starting `replace-me` is
not registered.

### `app.jwt(*, secret_env, algorithm="HS256", audience=None, issuer=None, leeway_secs=30)`

`algorithm` is one of HS256, HS384, HS512, RS256, RS384, RS512, ES256, ES384, EdDSA (anything
else is a `ValueError`). With `audience` or `issuer` set, a token must carry a matching `aud`
or `iss` claim. A token whose `sub` equals an API key's `id` is refused. See
[Security](security.md#jwt).

### `app.anonymous_scopes(*scopes)`

### `app.cors(*origins, credentials=False, methods=None, headers=None, expose=(), max_age=600)`

### `app.rate_limit(per_second=50.0, *, burst=100)`

### `app.security_headers(*, enabled=True, frame_options="DENY", referrer_policy="strict-origin-when-cross-origin", content_security_policy=None, hsts_max_age=31536000)`

---

## Models

### `app.models(**aliases)`

```python
app.models(default="claude-opus-5-5", fast="claude-haiku-5-5", local="ollama/qwen3.5:9b")
```

`default` and `fast` have built-in values. Aliases may chain.

### `app.models_from_env(*, environ=None) -> dict`

Sets `default` and `fast` from the first configured API: `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`
(with `OPENAI_BASE_URL`), `OPENROUTER_API_KEY`, `OLLAMA_HOST`; `WEBCORTEX_MODEL` and
`WEBCORTEX_FAST_MODEL` name the models. Returns `{"provider", "default", "fast", "key_env"}`,
never a key. `environ` replaces `os.environ` (for tests). `WC106` when nothing is set, `WC111`
for a plaintext base URL. See [Your AI API](your-ai-api.md).

### `app.provider(name, *, base_url, kind="openai", api_key_env=None, options=None, api_version=None, allow_insecure=False)`

Reachable as `<name>/<model>`. `kind` is `"openai"` or `"anthropic"`. `options` are extra
request-body fields for every call to it. `api_version` (`kind="anthropic"` only, `YYYY-MM-DD`)
is the `anthropic-version` header; unset, it is `WEBCORTEX_ANTHROPIC_VERSION` or `2023-06-01`.
See [Models](models.md#the-api-version). With `api_key_env`, `base_url` must be `https://` or
`http://` to this machine (`WC111`) unless `allow_insecure=True`.

### `app.request_options(provider, /, **options)`

Extra top-level request-body fields for every call to one provider: a declared one, or the
built-in `"anthropic"`, `"openai"` or `"ollama"`. `None` removes a field the runtime would
send; an agent's or behaviour's own `options` override these key by key. `model`, `messages`,
`tools`, `tool_choice`, `system` and `stream` are reserved (`ValueError`). See
[Request options](request-options.md).

```python
app.request_options("ollama", keep_alive="30m")
app.request_options("openai", max_tokens=None, max_completion_tokens=8000)
```

### `app.pricing(model, *, input_per_mtok, output_per_mtok, cache_read_per_mtok=0.0, cache_write_per_mtok=0.0)`

USD per million tokens. Nothing is built in.

---

## Context and memory

### `app.context(name, *, sql=None, params=(), returns="many", data=None, description="", max_chars=4000)`

Declarative with `sql=` or `data=`; a decorator otherwise:

```python
app.context("policy", data={...})
app.context("mine", sql="SELECT * FROM t WHERE owner = ?", params=["@principal"])

@app.context("account")
def account(req) -> dict: ...
```

### `app.memory(name="memory", *, scopes=(), read_scopes=None, write_scopes=None, max_results=10) -> list[str]`

Creates `wcx_<name>` and four tools: `<name>_remember(key, value)`,
`<name>_recall(key)`, `<name>_search(query, limit)`, `<name>_forget(key)`.
Returns their names.

---

## Agents, Behaviours, Flows

### `app.agent(name, **opts)`

```python
app.agent(
    "assistant",
    model="default",
    system="",
    description="",
    tools=(),
    handoffs=(),
    context=(),
    memory=None,
    scopes=(),               # what a run MAY DO (intersected with caller)
    expose_scopes=None,      # who may START a run; defaults to scopes
    max_steps=12,
    token_budget=None,       # shared with everything the run calls
    max_tool_calls=2000,     # every tool call in the tree this run starts (WC407); None: no limit
    max_seconds=None,        # wall clock for that tree (WC408)
    cache=True,
    tool_result_limit=16_384,
    context_window=None,
    compact_with=None,       # defaults to the "fast" alias
    keep_recent=6,
    temperature=None,        # sent only when set
    reasoning=None,          # "none" | "low" | "medium" | "high"
    max_tokens=16_000,
    max_images=4,            # images kept in context as pixels
    expose_at=None,          # defaults to /agents/<name-with-hyphens>
    tool=True,
    output=None,             # a dataclass, TypedDict or object schema the answer must match
    options=None,            # extra provider request-body fields, e.g. {"seed": 7}
    betas=None,              # Anthropic beta names, sent as the anthropic-beta header
)
```

`reasoning` is sent as `reasoning_effort` on the OpenAI wire format: see
[Models](models.md#local-models). `max_images` bounds how many images stay in the
conversation as pixels: see [Vision and robotics](vision-and-robotics.md#frames-are-expensive-context).
`max_steps` bounds model calls, not tool calls: one response can ask for several tools.

The route takes `{"input": str, "session_id"?: str, "reset"?: bool, "images"?: [...]}` and
answers `{run_id, agent, path, status, output, steps, usage, trace_id?, data?, code?, hint?,
pending_approval?, session_id?}`. With `output=` the agent answers through a `final_answer`
tool, the runtime validates the answer (two corrections, then `failed` / `WC318`) and `data`
holds it: see [Structured output](structured-output.md). `trace_id` names the run's
[trace](tracing.md). A model that declines fails the run with `WC328`; a model that refuses
forced tool use and will not call `final_answer` when asked twice fails it with `WC329`.

`betas` (2.11) is for a model the Anthropic provider serves (a boot error otherwise), each name
`[a-z0-9-]`; the body fields a beta needs go in `options`, e.g.
`betas=["server-side-fallback-2026-07-01"], options={"fallbacks": "default"}`. See
[Models](models.md#refusals-and-server-side-fallback).

### `@app.behaviour(name=None, **opts)`

```python
@app.behaviour(
    "triage",
    description="",
    tools=(),
    context=(),
    scopes=(),
    max_steps=50,
    token_budget=None,
    max_tool_calls=2000,     # as for agents: the tree's tool calls (WC407)
    max_seconds=None,        # and its wall clock (WC408)
    model="default",
    max_tokens=16_000,
    temperature=None,        # sent only when set
    reasoning=None,          # as on app.agent
    expose_at=None,
    expose_scopes=None,      # defaults to scopes; empty means anyone may start it
    tool=True,               # Behaviours are agent tools by default
    options=None,            # extra provider request-body fields for ctx.ask calls
)
def triage(ctx, input): ...
```

### The `ctx` object

| Member | Signature |
|---|---|
| `ctx.call` | `(tool, **kwargs) -> Any` |
| `ctx.gather` | `(*items, return_exceptions=False) -> list` — items are `(tool, kwargs)`, a tool name, or `{"tool": ..., **kwargs}` |
| `ctx.ask` | `(prompt, *, schema=None, system=None, model=None, max_tokens=None, temperature=None) -> Any` — with `schema`, the answer is validated; two corrections, then it raises with `WC318` |
| `ctx.ask_many` | `(prompts, *, schema=None, system=None, model=None, max_tokens=None, temperature=None, concurrency=8) -> list` |
| `ctx.context` | `(name) -> Any` — only declared providers |
| `ctx.run` | `(name, **kwargs) -> Any` |
| `ctx.log` | `(message) -> None` |
| `ctx.halt` | `(reason) -> NoReturn` |
| `ctx.progress` | `(done, total=None, message="") -> None` — progress for an MCP caller that asked (2.11); a no-op otherwise; `done` must increase |
| `ctx.tools` | `list[str]` |
| `ctx.contexts` | `list[str]` |
| `ctx.user` | `dict` — `{id, root_id, authenticated, scopes}` |
| `ctx.usage` | `dict` — `steps, max_steps, input_tokens, output_tokens, cache_tokens, token_budget, tree_tokens, tree_budget, depth` |
| `ctx.trace` | `list[dict]` |
| `ctx.run_id` | `str` |
| `ctx.depth` | `int` |

### `app.flow(name, **opts)`

```python
app.flow(
    "name",
    pipeline=None,           # exactly one of pipeline / parallel / route / map / vote / refine
    parallel=None,
    merge="collect",         # or "merge"
    route=None,              # {label: step}
    default=None,
    classify_with=None,      # defaults to "fast"
    classify_prompt=None,    # may use {labels} and {input}
    map=None,                # 2.10 — the worker step, run once per item of a list
    over=None,               # where the list is: "$", "$.a.b", "$input", "$input.a.b"
    plan=None,               # a step run first; over= reads its output
    reduce=None,             # a step given the list of results
    concurrency=4,           # workers in flight, 1–32
    max_items=50,            # a longer list is refused (WC321), 1–1000
    on_error="fail",         # or "skip": a failed item is null and listed under "failed"
    vote=None,               # 2.10 — a list of voter steps (at most 16; repeat a name)
    judge=None,              # a step that decides; without it the plurality wins
    refine=None,             # 2.10 — the worker step that drafts and revises
    critic=None,             # required with refine=; answers {"passed": bool, "feedback": str}
    max_rounds=3,            # reviews at most, 1–10
    description="",
    scopes=(),
    expose_scopes=None,
    token_budget=None,
    max_tool_calls=2000,     # every step in the tree, nested flows included (WC407)
    max_seconds=None,        # wall clock for the tree (WC408)
    expose_at=None,          # defaults to /flows/<name-with-hyphens>
    tool=True,
    input_schema=None,
)
```

A step is a tool name or `{"tool": name, "input": {...}}`; template strings
`"$"`, `"$.path"`, `"$input"`, `"$input.path"` resolve against the incoming
value and the original input. A flow cannot wait for a human, so a flow whose steps include
an approval-gated tool (directly or through a nested flow) is a boot error. An option that
belongs to another shape (`reduce=` on a pipeline, `judge=` on a map) is a `ValueError`.
[Swarms](swarms.md) describes `map`, `vote` and `refine` and what each adds to the result
(`items`, `failed`, `not_started`; `tally`, `decided_by`, `abstained`; `rounds`, `passed`,
`feedback`, and the status `max_rounds`).

### `app.swarm(name, **opts)`

```python
app.swarm(
    "name",
    agents=[...],            # two or more declared agents; each gains a handoff to every other
    entry=None,              # where a run starts; defaults to the first agent
    description="",
    expose_at=None,          # defaults to /swarms/<name-with-hyphens>
    expose_scopes=None,      # defaults to the guard on the entry agent's own route
    tool=True,               # a tool named <name>
)
```

A group of peers (2.10). It declares handoffs and one more route to the entry agent, so a
run's `max_steps` and `token_budget` are the entry agent's. Declare the agents first.
See [Peers](swarms.md#peers).

---

## Device hub

See [The device hub](device-hub.md).

### `app.camera(name, *, description="", source=None, headers=None, bearer_env=None, keep=8, max_fps=30.0, max_frame_bytes=5242880, ingest_scopes=("devices:ingest",), read_scopes=("devices:read",), tool=True, prefix="/devices")`

A pushed camera, or a pulled one with `source=` (an HTTP snapshot URL; `headers` /
`bearer_env` are its credentials). `keep` frames are held; `max_fps` and `max_frame_bytes`
bound ingest. Routes live under `prefix` + `/<name>`; the tools are `<name>_snapshot`,
`<name>_telemetry` and `<name>_insights`. `ingest_scopes` is shared by every device that
keeps the default: give each device its own scope to bind a key to one device
([why](device-hub.md#one-key-per-device)).

### `app.sensor(name, *, description="", max_fps=30.0, ingest_scopes=("devices:ingest",), read_scopes=("devices:read",), tool=True, prefix="/devices")`

Telemetry only, at most 64 KB per reading.

### `app.watch(name, *, device, agent, input, every=10.0, only_on_change=True, scopes=(), max_runs_per_hour=60, webhook=None, webhook_bearer_env=None)`

Every `every` seconds, run `agent` on the newest frame and telemetry of `device` and publish
the answer as an insight. `only_on_change=True` skips a tick whose frame and telemetry are
byte-for-byte unchanged. `scopes` is the run's whole authority; `max_runs_per_hour` caps
spend; the insight is POSTed to `webhook` (bearer token from `webhook_bearer_env`).

---

## Traces and evals

### `app.tracing(*, enabled=True, keep=200, max_spans=500, otlp_endpoint=None, otlp_headers_env=None, service_name=None)`

Run traces are on without calling this. `keep` and `max_spans` bound what is held in memory;
`otlp_endpoint` exports finished spans as OTLP/HTTP JSON (`/v1/traces` is appended), with
headers from the environment variable `otlp_headers_env` names (`k=v,k2=v2`). When no endpoint
is declared, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` and `OTEL_EXPORTER_OTLP_ENDPOINT` are read.
See [Traces](tracing.md).

### `app.traces(*, url=None, key=None) -> dict` · `app.trace(trace_id="latest", *, url=None, key=None) -> dict`

The running app's recent traces, and one trace with every span, from the control plane.

### `app.eval(name, *, target, input, expect=None, check=None, scopes=(), description="")`

Declare an eval: one call to a tool and what must be true of the result. `input` is a dict of
arguments, or a string as shorthand for `{"input": ...}`. `expect` keys: `status`,
`http_status`, `code`, `output_contains`, `output_not_contains`, `output_matches`, `data`,
`tools_called`, `tools_not_called`, `path`, `max_steps`, `max_tokens`, `max_model_calls`;
an unknown key is a `ValueError`. `check` is a function of the result body. See
[Evals and cassettes](evals.md).

### `app.run_evals(*, mode="auto", directory="evals", only=None) -> dict`

Run the declared evals in-process. `mode` is `auto` (replay a cassette when there is one),
`replay`, `live` or `record`. Returns `{ok, total, passed, failed, tokens, mode, directory,
results: [{name, target, mode, ok, failures, status, code, tokens, model_calls, duration_ms,
trace_id, cassette, result}]}`.

---

## Introspection

| Method | Returns |
|---|---|
| `app.check()` | Validated report: routes, tools, agents, behaviours, flows, contexts; raises on an invalid app |
| `app.security_report()` | Public surface, gated tools, agents, behaviours, flows, memories |
| `app.context_pack()` | The app described for an AI coding tool, as Markdown |
| `app.openapi()` | OpenAPI 3.1 document |
| `app.typescript_client()` | Generated TS source |
| `app.manifest()` · `app.manifest_json()` | The raw manifest, as a dict or as JSON text |
| `app.schema_sql` | Generated DDL |
| `app.doctor(*, online=False, url=None, key=None)` | What `webcortex doctor` reports, as a dict |
| `app.status(*, url=None, key=None)` | The running app's live view (`GET /status`) |
| `app.run()` | Boot and serve; blocks |

`public_routes` in the security report lists every route a caller with no credential can
reach: routes with no scopes, and routes whose scopes are all in `app.anonymous_scopes(...)`.

---

## Control plane

Mounted under `control_prefix`. Everything but `/health` needs
`webcortex:admin` once any authentication is configured.

| Endpoint | |
|---|---|
| `GET /health` | Liveness, counts, sessions, pending approvals |
| `GET /openapi.json` · `GET /tools` · `GET /routes` | The surfaces |
| `GET /agents` · `GET /behaviours` · `GET /flows` · `GET /contexts` | Declarations |
| `GET /models` | Aliases, live providers, priced models |
| `GET /usage` | The spend ledger |
| `GET /audit` | Recent events |
| `GET /status` · `GET /errors` | The live view: requests, recent errors, runs, spend, devices |
| `GET /devices` | Every device, with frames in and dropped |
| `GET /halt` · `POST /halt` · `POST /release` | The emergency stop |
| `GET /traces` · `GET /traces/{id}` | Recent run traces, and one with every span (`latest` works as an id) |
| `GET /approvals` | Runs waiting on a human |
| `POST /approvals/{id}` | `{"approve": bool, "note": str}` — continue a run |
| `GET /security` | Public attack surface |
| `POST /mcp` | MCP JSON-RPC |

---

## Request

| Member | Type | |
|---|---|---|
| `req.method` | `str` | |
| `req.path` | `str` | |
| `req.params` | `dict` | Path parameters |
| `req.query` | `dict` | Query string; a repeated key keeps its last value |
| `req.query_list(name)` | `list[str]` | Every value of a query key, in order (`?tag=a&tag=b`) |
| `req.headers` | `dict` | Lower-cased keys |
| `req.body` | `bytes` | Raw |
| `req.json()` | `Any` | Parsed, cached |
| `req.user` | `dict` | `{id, authenticated, scopes}` |
| `req.scopes` | `list[str]` | |
| `req.get(name, default=None)` | `Any` | Path → query → body |

## Response

```python
Response(body=None, status=200, headers=None, content_type="application/json")
```

## HTTPError

```python
raise HTTPError(422, "style must be 'short' or 'long'")
```

The message **is** returned to the caller — unlike an unhandled exception, which
is logged and returns a bare `"internal error"`.

## `free_threaded() -> bool`

`True` when running on a GIL-disabled interpreter.
