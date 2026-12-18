# AGENTS.md

Instructions for AI coding tools (Claude Code, Cursor, Codex, Aider, Copilot
Workspace) working **on this repository** or **writing applications that use
WebCortex**.

This is a reference, not a tutorial. It states the API surface exactly, names the
constraints the runtime enforces, and lists the mistakes that are easy to make
and expensive to debug. Prose explanation lives in `docs/`; the human entry point
is `README.md`.

Everything here is verified against the source at the commit this file ships
with. If a claim here disagrees with the code, the code is right — fix this file.

---

## 1. What WebCortex is, in one paragraph

WebCortex is a Python web framework with a Rust core. A `WebCortex` app object is
a **description**, not a server: importing `api.py` builds a JSON manifest, and
the Rust runtime executes that manifest. The consequence that matters for code
generation is that **whole categories of route never enter the interpreter at
request time** — SQL-backed routes, proxies, static responses, file serving and
server-rendered pages are all executed by Rust. Only `@app.get`-style Python
handlers, `@app.behaviour` procedures and `@app.page_handler` contexts run
Python per request.

Every route can simultaneously be a REST endpoint, an OpenAPI operation, and an
MCP tool. That is the point of the framework: you declare a thing once and it
shows up in all three surfaces. Agents, behaviours and flows are routes too,
so they are tools too, and they compose: a supervisor lists workers in
`tools=`, a front desk names specialists in `handoffs=`, a flow names any of
them as steps. One budget bounds the whole tree.

### The design rule

> If something can be declared, declare it.

Declared things are executable by Rust and readable by agents. Prefer
`app.query(...)` over a Python handler that runs the same SQL. Prefer
`app.resource(...)` over five hand-written CRUD handlers. Reach for a Python
handler when there is real logic, not as a default.

---

## 2. Repository layout

```
crates/webcortex-core/     Rust runtime: router, server, auth, db, mcp, openapi,
                           templates, typegen, agent loop (agent.rs), providers
                           and model registry (agent/), flows and the swarm
                           shapes: map, vote, refine (flow.rs), context
                           providers (context.rs), spend ledger (ledger.rs),
                           error catalogue (errors.rs), live status view (status.rs),
                           run traces and the OTLP exporter (trace.rs), the output
                           schema checker (schema.rs), cassettes (agent/replay.rs)
crates/webcortex-py/       PyO3 bindings. Compiles to webcortex._core. The
                           behaviour ctx lives in behaviour.rs; the per-request
                           bridge (2.10) in dispatch.rs, pool.rs, request.rs,
                           jsonparse.rs, bind.rs, coerce.rs, encode.rs, pyjson.rs
                           (§12, "The bridge")
python/webcortex/          The Python package users import
  __init__.py                public exports + __version__
  app.py                     the WebCortex class — the whole declarative API
  _bridge.py                 Response / HTTPError / Dispatcher facade, and the
                             Python rules the native bridge defers to
  schema.py                  type annotation → JSON Schema
  contextpack.py             `webcortex context`: the app described for a model
  errors.py                  the error catalogue, read from _core (never a second copy)
  diagnostics.py             `webcortex doctor`, the `webcortex status` and `trace` clients
  evals.py                   `app.eval`, `webcortex eval`: declared checks, cassettes
  cli.py                     the `webcortex` command
  starters.py                templates used by `webcortex new`
tests/                     pytest. test_swarms.py drives the 2.10 shapes
                           and app.swarm. test_pentest.py and test_security.py are
                           adversarial and should not be weakened to pass.
                           oracles/bridge_2_9_1.py is the frozen 2.9.1 bridge
                           that test_bridge_differential.py compares against
                           test_orchestration.py drives the whole agent stack
                           over HTTP against the offline fake provider
docs/                      MkDocs site (built with --strict; see §10)
examples/hello/            a complete app exercising every subsystem
benchmarks/diagnostics/    the failure-reporting benchmark (2.4.0 vs current), RESULTS.md
benchmarks/bridge/         the bridge benchmark protocol (runab.py's docstring)
scout/                     a local-model reviewer for this repository (§13)
```

`_core` is a compiled extension. It does not exist until something builds it —
`maturin develop` for a working copy, or installing a wheel. Any `ImportError`
or `ValueError` from `from . import _core` means the extension is missing or
incompatible, never that the Python source is wrong. See §11.

---

## 3. The application object

```python
from webcortex import WebCortex

app = WebCortex(
    name,                          # str, positional, required
    *,
    description="",                # str
    version="0.1.0",               # str
    database=None,                 # str | None — e.g. "sqlite://./app.db"
    host="127.0.0.1",              # str
    port=8000,                     # int
    workers=None,                  # int | None — None means derive from cores
    control_prefix="/_webcortex",  # str
    templates=None,                # str | None — directory of templates
    request_timeout=30,            # int, seconds
    agent_timeout=600,             # int, seconds — agent, flow and behaviour routes
    shutdown_timeout=25,           # int, seconds
    start_halted=False,            # bool — boot with the emergency stop engaged
    max_connections=10_000,        # int — open connections incl. WebSockets; 0 = no cap
    api_key_header="x-api-key",    # str (2.9) — lower-cased; authorization/cookie refused
)
```

`database` is required before `app.resource(...)`, `app.query(...)`, or
`app.page(..., sql=...)` will work. Each raises `ValueError` at declaration time
if it is missing — a boot error, not a runtime one.

---

## 4. Routes

### 4.1 Python handlers

```python
@app.route(method, path, *, tool=False, tool_name=None, read_only=None,
           idempotent=None, scopes=(), approval="never", actuator=False, summary="")
```

`actuator=True` marks a handler that moves hardware. While the emergency stop is
engaged (`POST /_webcortex/halt`, `webcortex halt`, or
`WebCortex(..., start_halted=True)` at boot) `App::dispatch` answers it with
**423** before the op runs — so HTTP, agent tool calls, behaviours, flows, MCP
and approvals resumed after the stop are all refused. A Python actuator is
checked again as its handler starts (`PyBridge::call_actuator` passes a
`HaltGate`): a call queued behind busy handler threads when the stop is pressed
gets 423, and one whose caller already timed out (504) is not started.
A handler already running is not interrupted. `security_report()` lists
actuators and warns about any that are unscoped, or agent tools without
`approval="required"`. Section 8a covers images.

A tool call names its route (`WebCortexRequest.route_id`); its path is built
from the arguments with each value percent-encoded as one segment, and
`App::dispatch` refuses (400) if that path routes anywhere else. Approval gates
are checked by tool name, so an argument must never select a different route.

Shorthands: `@app.get`, `@app.post`, `@app.put`, `@app.patch`, `@app.delete` —
all take `(path, **kw)` with the same keywords.

Two handler signature styles:

```python
# Preferred — parameters bind by name, and the signature doubles as the
# tool schema an agent sees.
@app.get("/books/{id}", tool=True)
def get_book(id: int) -> Book: ...

# Escape hatch — the whole request. Use only when you need headers,
# raw body, or the caller's scopes.
@app.post("/webhook")
def webhook(req: Request) -> dict: ...
```

Binding rules, exactly:

- A parameter named `req` or `request`, **or** annotated `Request`, receives the
  whole `Request` and is excluded from the schema.
- Every other parameter is resolved **path → query string → JSON body**, in that
  order, and converted to its annotation. **A value that cannot be converted is
  passed through unchanged** (`id: int` can receive `"abc"`; a dataclass
  parameter can receive the raw dict). The annotation is not validation: in
  generated handlers, check values before relying on them, and never
  interpolate one into SQL, a shell command or a path. Strict binding (422 on a
  failed conversion) is not implemented.
- Path parameters are taken from `{name}` segments in `path` (`{*rest}`, a
  wildcard, binds `rest`).
- Parameters with defaults are optional; parameters without are required.
  A default with no JSON spelling (a sentinel `object()`) is left out of the
  schema.
- A body that is not JSON answers 400 (`WC205`): `req.json()` raises
  `webcortex._bridge.InvalidJSON`, an `HTTPError(400)` that is also a
  `ValueError`.
- `async def` handlers, objects with `async def __call__`, and async
  generators (collected into a list) run on the event loops; a sync handler
  that returns a coroutine has it awaited. `sys.exit()` in a handler fails
  that request only.
- The return annotation becomes the output schema.
- `inspect.getdoc(fn)` becomes the route description; its first line becomes the
  summary unless `summary=` is passed.

Defaults for the tool metadata are derived from the method, not guessed:

| keyword | default |
| --- | --- |
| `read_only` | `True` for GET, HEAD, OPTIONS |
| `idempotent` | `True` for GET, HEAD, OPTIONS, PUT, DELETE |

Override them only when the method lies about the semantics — e.g. a POST that
is genuinely read-only.

`path` **must** start with `/` and `method` must be one of GET, POST, PUT,
PATCH, DELETE, HEAD, OPTIONS. Both raise `ValueError` otherwise.

### 4.2 Declarative routes — no interpreter in the request path

```python
app.static(method, path, body, *, status=200, **kw) -> int
```
A constant response, serialised once at boot.

```python
app.query(method, path, sql, *, params=(), returns="many", **kw) -> int
```
Binds a route directly to SQL. `params` names the values bound to each `?` **in
order**; each is resolved path → query → body. `returns` is `"many"`, `"one"`,
or `"affected"` — any other value raises `ValueError`. `"affected"` answers
`{"affected", "last_insert_id"}`, with `last_insert_id` `null` unless the
statement inserted a row. An integral number outside i64 is refused (400
`WC211`), never bound as a rounded float. This is the fastest kind of route
WebCortex has.

```python
app.upstream(name, base_url, *, headers=None, bearer_env=None, timeout_ms=30_000,
             max_response_bytes=64 * 1024 * 1024) -> None
app.proxy(method, path, *, upstream, rewrite=None, **kw) -> int
```
Declare an external API, then forward routes to it. **Credentials are named, not
embedded**: `bearer_env` holds the *name* of an environment variable, resolved at
boot. This keeps the manifest safe to log, diff, and hand to an agent. Never
inline a token here (`headers=` values are embedded; `webcortex context --json`
redacts them, but the manifest holds them). The proxy has its own HTTP client
that never follows redirects and sends no `Referer`: a `3xx` is relayed to the
caller with its `Location` (rewritten when it points inside `base_url`).

```python
app.static_files(path, directory, *, index=None, cache_secs=3600) -> int
```
Serves a directory. If `path` does not already end in a wildcard segment,
`/{*file}` is appended. `directory` must exist at declaration time or it raises
`ValueError`. The runtime refuses traversal, symlink escapes and dotfiles — do
not add your own checks on top, and do not weaken the tests that prove it.

All of these return an `int` route id.

### 4.3 CRUD resources

```python
app.resource(
    name, *, table=None, fields, primary_key="id", tools=False,
    scopes=(), read_scopes=None, write_scopes=None, create_table=True,
) -> Resource
```

Generates the full five-route CRUD surface (list, get, create, update, delete),
executed entirely in Rust. With `tools=True` those five become five agent tools.

Since 2.9 a native query route that carries an `input_schema` and takes a body
validates the body before binding: a missing required field, an unknown key or
a wrong type is 422 `WC206` naming the field. `POST` requires every field but a
generated integer key; `PUT` replaces the row and requires every writable
field (there is no `PATCH`), so a generated `ctx.call("update_x", ...)` must
send the whole row: `ctx.call("update_x", **{**row, "field": value})`. The list
is `ORDER BY <primary_key> DESC`, `limit` clamped to 1–1000 (default 50),
`offset` ≥ 0. A field declared `bool` reads back as `true`/`false`.

Authorization is deliberately split, because reads and writes rarely warrant the
same scope:

- `read_scopes` guards list and get
- `write_scopes` guards create, update and delete
- `scopes` sets both at once

Leaving all three unset makes the resource **fully public**. That is legal, and
`webcortex security` reports it. Do not silently leave it unset in generated
code — either set scopes or say in a comment that public is intended.

`primary_key` must appear in `fields`, else `ValueError`.

---

## 5. Security

Every setting below defaults to the safe value. **Relaxing costs a line of code;
tightening does not.** Preserve that property in any change.

```python
app.api_key(env_var, *, id, scopes=())
```
Accepts an API key read from `env_var`. The secret never appears in source or in
the manifest — only the variable name. The runtime stores a SHA-256 and compares
in constant time. It is read from the `api_key_header` header (`x-api-key`). A
secret that starts with `replace-me` (a starter placeholder) is not registered,
and `webcortex doctor` fails on it; starters ship the variables empty.

```python
app.jwt(*, secret_env, algorithm="HS256", audience=None, issuer=None, leeway_secs=30)
```
Bearer JWTs verified with the secret in `secret_env` (the PEM public key for RS,
ES and EdDSA). Scopes come from the standard `scope` (space-delimited) or
`scopes` (array) claims. `exp` is **required and always validated**; `aud` and
`iss` are **required** when `audience` / `issuer` are set (2.9; before, a token
without the claim passed). `algorithm` is one of HS256/384/512, RS256/384/512,
ES256, ES384, EdDSA, else `ValueError`. A token whose `sub` equals a configured
API key's `id` or starts with `watcher:` is a 401, because principal ids are not
namespaced by how they authenticated. `leeway_secs` is stated explicitly rather than
inherited because the underlying library defaults to 60s, and an expired token
staying valid for another minute should be a decision.

```python
app.anonymous_scopes(*scopes)
```
Grants scopes to callers with no credential. Empty by default. This is the single
most common way a route someone believed was protected becomes public. A route
is public when every scope it requires (route and tool scopes; `expose_scopes`
for agents, behaviours and flows) is in `anonymous_scopes` (`"*"` grants all);
`security_report()["public_routes"]` and `/_webcortex/security` list exactly
those (2.9: they used to list only unscoped routes). With no auth configured, a
scoped route answers 401 to everyone, so it is not listed. An agent, behaviour or flow in that
list can be started anonymously, so give it a `token_budget`.

```python
app.cors(*origins, credentials=False, methods=None, headers=None, expose=(), max_age=600)
```
Explicit origins only. `credentials=True` together with a `"*"` origin is
**rejected at boot** — the combination is forbidden by the CORS spec.
The listed origins are also the only *other* origins a browser may send a
state-changing request or a WebSocket upgrade from: since 2.4.1 a cross-origin
browser request (by `Sec-Fetch-Site`, or `Origin` ≠ `Host`) is refused with 403
on anything but `GET`/`HEAD`/`OPTIONS`. Non-browser clients send neither header
and are unaffected.

```python
app.rate_limit(per_second=50.0, *, burst=100)
```
Token bucket, keyed per principal (IP when anonymous).

```python
app.security_headers(*, enabled=True, frame_options="DENY",
                     referrer_policy="strict-origin-when-cross-origin",
                     content_security_policy=None, hsts_max_age=31_536_000)
```
Already sensible without calling this. Call it to tune, not to enable.

### Scope model

- Route `scopes=` is what a caller must hold to reach the route.
- Agent `scopes=` is what the agent may **use**; `expose_scopes=` is who may
  **start** a run. They default to the same set.
- Behaviour tool calls run under a **delegated principal** and cannot exceed the
  caller's scopes. `tests/test_pentest.py` proves this; do not regress it.
- `expose_scopes` defaults to `scopes`, so an agent, behaviour or flow with
  neither is a public route.
- The control plane needs `webcortex:admin` once auth is configured, except
  `/mcp`, which `webcortex:mcp` also reaches (and nothing else). Give an MCP
  client a `webcortex:mcp` key, not an admin key (§9a).

---

## 6. Pages and templates

```python
app.page(path, template, *, sql=None, params=(), returns="many", bind="data",
         data=None, status=200, scopes=(), method="GET") -> int
```

Data comes from **exactly one** declared source and is resolved *before*
rendering: `sql=` for a query, `data=` for a constant, or neither. Passing both
raises `ValueError`. `bind` names the template variable the rows land in.

The template has no handle to the database and no way to call Python. That
constraint is deliberate — it stops this layer becoming a second, worse view
layer. If a page needs real logic:

```python
@app.page_handler(path, template, *, status=200, scopes=())
def ctx(...) -> dict: ...
```

Template output is HTML-escaped. `tests/test_fullstack.py` asserts this.

Escaping and the response's content type both follow the template's extension,
looking through `.j2`/`.jinja`/`.jinja2` (2.9): `.html`/`.htm`/`.xhtml` →
`text/html`, `.xml` → `application/xml`, `.svg` → `image/svg+xml` (all
HTML-escaped), `.txt` → `text/plain` (not escaped), `.json` →
`application/json` (JSON auto-escape: `{{ v }}` writes a JSON value). The
`json` filter (alias `tojson`) is script-safe: `<`, `>`, `&`, `'`, U+2028 and
U+2029 come out as `\uXXXX`, and it returns a safe string. **Never generate
`| safe` after `| json`** or on user data.

---

## 6a. Models, context providers, memory

```python
app.models(**aliases)                      # e.g. default=..., fast=..., local="ollama/qwen3.5:9b"
app.provider(name, *, base_url, kind="openai", api_key_env=None, options=None, api_version=None)
app.request_options(provider, /, **options)   # extra request-body fields per provider (§8c); provider is positional-only
app.pricing(model, *, input_per_mtok, output_per_mtok,
            cache_read_per_mtok=0.0, cache_write_per_mtok=0.0)
```

A model name resolves aliases first (`fast` → concrete name; `default` and
`fast` are built in), then picks a provider by prefix: `ollama/…` (built in,
no key, `OLLAMA_HOST`), `openai/…` or `gpt-*` (`OPENAI_API_KEY`),
`anthropic/…` or bare `claude-*` (`ANTHROPIC_API_KEY`), `<declared>/…`. Two
wire formats exist — Anthropic Messages and OpenAI Chat Completions — and
`kind` selects one for a declared provider. **Do not add a third abstraction
layer.** The spend ledger groups by the resolved name, so `fast` shows up as
whatever it pointed at.

`temperature` is sent only when an agent or behaviour sets it: Claude Opus 4.7
and later, Sonnet 5 and later, Fable and Mythos reject sampling parameters with a
400 (`provider::rejects_sampling`; `webcortex check` warns, `model.sampling_rejected`).
Nothing in the runtime sets one for you — compaction, flow routing and `evolve` included.

**Anthropic API version and betas (2.11).** `AnthropicProvider` sends
`anthropic-version: 2023-06-01` (`ANTHROPIC_VERSION`). `2026-10-21` is opt-in
(`WEBCORTEX_ANTHROPIC_VERSION`, or `api_version=` on a `kind="anthropic"` provider,
`ProviderDef.api_version`), because it refuses `temperature`/`top_p`/`top_k` on every
model; under it the provider refuses such a call before sending (`WC101`). An unusable
env value makes every call through the built-in provider (`anthropic_error` in the
registry) and through a declared one without its own `api_version` (`Unavailable`) fail
with `WC101`. `AgentDef.betas` (`app.agent(betas=[...])`) is sent as `anthropic-beta`;
each token is `[a-z0-9-]{1,64}` (`provider::beta_problem`, checked in Python, in
`Manifest::validate` and before the header is set), an agent whose model another
provider serves may not set any (`ModelsConfig::speaks_anthropic`), and betas join the
cassette fingerprint only when set. Do not add per-beta logic: a beta is a header plus
whatever body fields `options` carries (refusal fallback is
`betas=["server-side-fallback-2026-07-01"], options={"fallbacks": "default"}`).
`parse_anthropic` sums `usage.iterations` when present (every fallback/compaction
attempt is billed).
`max_tokens` (default 16,000) caps thinking and answer together.
`reasoning` (`none` | `low` | `medium` | `high`, default unset) is sent as
`reasoning_effort` on the OpenAI wire format only; `none` is what stops a
local thinking model (Qwen 3.5, Gemma 4, MiniCPM through Ollama) from
deliberating for a minute per call. Validated at declaration.

Prices are never built in. `GET /_webcortex/usage` reports
`estimated_cost_usd: null` when any model that spent tokens is unpriced.

```python
app.context(name, *, sql=None, params=(), returns="many", data=None,
            description="", max_chars=4000)        # declarative, or a decorator
```

Exactly one of `sql=` / `data=` / decorated function. Resolved at run start
for agents (`context=[...]`, injected into the system prompt as
`<context name="…">…</context>` blocks) and on demand for behaviours
(`ctx.context(name)`, only for names in the behaviour's `context=[...]`).
SQL providers may bind `@principal` and keys of the run's input
(`{"input": "..."}` for agents; the payload for behaviours). A Python provider
is a normal handler called with a synthetic POST whose body is that input.
`max_chars` is a hard cap and is re-sent every step — keep it small.

```python
app.memory(name="memory", *, scopes=(), read_scopes=None, write_scopes=None,
           max_results=10) -> list[str]
```

Creates table `wcx_<name>` (DDL via `app.schema_sql`; applied by `app.run()`
for SQLite) and four **Query** routes exposed as tools:
`<name>_remember(key, value)` (upsert), `<name>_recall(key)` (404 when
absent), `<name>_search(query, limit)` (substring, newest first),
`<name>_forget(key)`. Every row is keyed by `@principal`, the **root**
principal — the human or service behind any chain of agent delegation —
enforced in the SQL, not by the model. Anonymous callers get a 401 from all
four, because they share one identity. Search is substring on purpose; do not
add embeddings here.

### `@principal`

`WebCortexRequest::lookup("@principal")` returns `principal.root_id()`. A
delegated principal carries `claims.root`, set on the first delegation and
preserved through every subsequent one. Use it in `app.query(params=[...])`
and `app.context(params=[...])` to scope data to the caller without a Python
handler. When the root caller is anonymous (`Principal::root_is_anonymous`), a
query or page route that binds `@principal` answers 401 and a context provider
binds it as NULL: every anonymous caller shares the id `anonymous`, so binding
it would pool their data.

---

## 7. Behaviours

```python
@app.behaviour(name=None, *, description="", tools=(), context=(), scopes=(),
               max_steps=50, token_budget=None, model="default", max_tokens=16_000,
               temperature=None, reasoning=None, expose_at=None, expose_scopes=None, tool=True,
               options=None)
def handler(ctx, input): ...
```

Both `@app.behaviour` and `@app.behaviour("name")` work; bare usage takes the
function name.

**A Behaviour is the answer to "a prompt-as-skill is only a suggestion."** The
loops and branches are Python that always runs; only the leaves are
probabilistic.

```python
@app.behaviour("triage", tools=["list_tickets", "update_tickets"])
def triage(ctx, input):
    tickets = ctx.call("list_tickets", status="open")
    urgent = 0
    for ticket in tickets:                       # a real loop
        verdict = ctx.ask(                       # a model call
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
        if verdict["urgency"] > 7:                # a real branch
            urgent += 1
            ctx.call("page_oncall", ticket=ticket["id"])
        ctx.call("update_tickets", **{**ticket, "category": verdict["category"]})  # PUT: whole row
    return {"triaged": len(tickets), "urgent": urgent}
```

The `ctx` surface:

| call | meaning |
| --- | --- |
| `ctx.call(tool, **kwargs)` | invoke one of the app's tools, in-process, under the delegated principal |
| `ctx.gather(*items, return_exceptions=False)` | several tool calls concurrently; items are `(tool, kwargs)`, a name, or `{"tool": …, **kwargs}`; one step each; admitted/scoped/gated exactly like `call`. Admission (undeclared tool → `PermissionError`, gated tool or a flow containing one → halt, step budget) happens before any call and raises **even with `return_exceptions=True`** |
| `ctx.ask(prompt, *, schema=None, system=None, model=None, max_tokens=None, temperature=None)` | a model call; with a schema the model is **forced** into that shape (tool_choice), JSON is recovered from prose if a local model answers in text, and (2.9) the answer is validated with `schema::validate`: up to two corrections, then it raises with `WC318`; `model` may be an alias |
| `ctx.ask_many(prompts, *, schema=None, ..., concurrency=8)` | concurrent `ask`; answers in order; one step per prompt; each answer validated like `ask` |
| `ctx.context(name)` | a declared context provider's raw value; `PermissionError` if not declared on the behaviour |
| `ctx.log(msg)` | structured log line |
| `ctx.halt(reason)` | stop the behaviour |
| `ctx.usage` | `steps, max_steps, input_tokens, output_tokens, cache_tokens, token_budget, tree_tokens, tree_budget, depth` |
| `ctx.trace` | the step trace |
| `ctx.user` | `{id, root_id, authenticated, scopes}` |
| `ctx.tools` / `ctx.contexts` | what the behaviour may call / read |

`input` is the JSON payload the caller sent.

Behaviours are exposed as tools by default (`tool=True`), so agents can invoke
behaviours and behaviours compose with each other. Default route is
`/behaviours/<name-with-hyphens>`; override with `expose_at`. A behaviour
declared with `tool=False` is not a tool, and naming it in any `tools=` is a
boot error.

`max_steps` caps total leaf operations and `token_budget` caps spend — **both
enforced by the runtime**, so a runaway loop costs a bounded amount. Tokens are
also charged to the request tree's shared budget (§8a), so a behaviour started
by an agent cannot outspend the agent. Do not remove these bounds in generated
code.

Behaviours run on a thread pool of their own (2.9: separate from the sync
handler pool, so a nested `ctx.call` to a sync route always has a thread) and
block on `Handle::block_on`; `gather`/`ask_many` block once on a `join_all`.
Every such block has a deadline (the request's remaining time), and a run that
finds the behaviour pool full (`max(32, workers × 8)`, or `WEBCORTEX_MAX_BEHAVIOURS`)
is refused with 503 `WC215` instead of queued. Never run a behaviour on an event
loop, and never add an unbounded `block_on`.

A behaviour with no `scopes` and no `expose_scopes` is a public route.

---

## 8. Agents

```python
app.agent(name, *, model="default", system="", tools=(), handoffs=(), context=(),
          memory=None, description="", max_steps=12, token_budget=None,
          expose_at=None, scopes=(), expose_scopes=None, temperature=None, reasoning=None,
          max_tokens=16_000, cache=True, context_window=None,
          tool_result_limit=16_384, compact_with=None, keep_recent=6,
          max_images=4, tool=True, output=None, options=None, betas=None) -> None
```

`tools` names routes that were declared with `tool=True` — including other
agents, behaviours and flows. The agent calls them through the same dispatcher
the HTTP server uses, so **a tool call is an in-process function call, not a
loopback HTTP request**, and it inherits the route's declared scopes.

**Every agent is a route and a tool.** It is mounted at `expose_at` (default
`/agents/<name-with-hyphens>`) with tool name `<name>`, guarded by
`expose_scopes` (default `scopes`). The route takes
`{"input": str, "session_id"?: str, "reset"?: bool, "images"?: [...]}`. This is a change from
0.3, where an agent without `expose_at` had no route: an agent declared with
`scopes=()` is now a public route, and `webcortex security` reports it.

`handoffs` names agents; each becomes a `transfer_to_<name>` tool with the
target's `description`. On a handoff the active `AgentDef` is swapped, the
conversation and budget carry over, and the actor is re-delegated from the
original caller then filtered by the previous actor's scopes. Limits
(`max_steps`, `token_budget`, `policy`) are always the **entry** agent's.
`path` in the result lists every agent visited.

`memory="notes"` appends the four memory tools and a one-sentence usage hint
to `system`. `context=[...]` names providers (§6a).

`cache=True` sends Anthropic `cache_control` breakpoints on the system block
and the last tool. `tool_result_limit` bounds what the model sees of a tool
result (the step record keeps the full value). `context_window` compares
against the **measured** input tokens of the last call; when exceeded, turns
before the last `keep_recent` are summarised with `compact_with` (default
`fast`) and replaced by one user message. The cut always lands on an
assistant message so `tool_use`/`tool_result` pairs stay together. A failed
compaction is a `compaction` step with `error` set, naming the model; the run
continues uncompacted, and the next attempt waits 2, then 4, 8… steps.

A typo in `tools`, `handoffs` or `context` is a **boot error** with a "did you
mean" hint. An agent that lists itself in `handoffs` is rejected, and so is one
whose `tools` include `transfer_to_<h>` for one of its own handoffs `h`.

`max_steps` counts provider round trips, not tool executions: every tool call
in one response runs. A gated call is suspended only if the run's delegated
principal holds the route's scopes; otherwise it is refused at once
(WC602) and no approval is created, with a hint naming the
agent's scopes (2.9). So give an agent the scopes of every gated tool it should
be able to propose. Agent turns over a WebSocket are rate limited per turn
(WC401 + `retry_after`), and a socket opened with a JWT refuses turns after the
token's `exp` (WC603, close 1008).

Result shape: `run_id, agent, path, status, output, steps, usage,
pending_approval?, session_id?, data?, trace_id?`. `status` ∈ `completed | max_tokens |
step_limit | budget_exhausted | awaiting_approval | failed` (`max_tokens`: the
last response was cut off, and no tool call in it was run). Step kinds: `model, tool_call,
tool_refused, approval_requested, approval_denied, handoff, compaction, output`.
`data` is the validated answer of an agent with `output=`; `trace_id` names the
run's trace (both §8c).
HTTP status: 202 for `awaiting_approval`, 502 for `failed`, 200 otherwise.
A tool call whose arguments are not a JSON object is refused (`tool_refused`,
WC317) rather than run; tool calls that will not be run (a `max_tokens` cut, a
non-`tool_use` stop) and empty turns are kept out of the conversation, so a
session never replays a `tool_use` without its `tool_result`.
Since 2.5 a run that did not complete also carries `code` and `hint` (§10a),
and a failed step carries `code` and `hint`.

### 8a. The shared budget, sessions, approvals

`WebCortexRequest.budget: Option<Arc<SharedBudget>>` travels with every
in-process call (`App::call_tool_in_tree`). The outermost agent, behaviour or
flow creates it from its own `token_budget`; nested runs charge the same
counter and stop with `budget_exhausted` when it is spent. `usage.tree_tokens`
reports the total. A nested agent's or behaviour's own `token_budget` still
caps the model calls it makes itself, but sets no smaller ceiling for what it
starts; a nested flow's `token_budget` is not consulted. Steps stay per-run. **Any new op that can re-enter the
dispatcher must pass `depth + 1` and the budget through**; the 0.3 agent loop
reset depth to zero on tool calls, which bypassed the nesting ceiling.

Sessions: `SessionStore` keyed by `(agent, principal.id, session_id)`,
in-memory, `server.session_capacity` (1000) / `session_ttl_secs` (3600),
LRU-evicted, with a per-root-principal share (2.9: a principal at its share evicts its own
LRU session, never another's); each keeps its newest 400 messages / 8 MB, cut at a turn boundary
(`session::bound`). Those, `approval_ttl_secs` and `max_invocation_depth` are
manifest defaults that `WebCortex(...)` does not set yet. Saved after any terminal status except `awaiting_approval`. A `session_id` from an anonymous root caller is a 401.

Approvals: a gated call suspends the run into `App.approvals` with the whole
`RunState`, the turn's tool calls, the index of the gated one, and the results
already produced. `POST /_webcortex/approvals/{id}` with
`{"approve": bool, "note": str}` (admin scope) executes or refuses the gated
call, runs the **rest of the turn**, and continues the loop. A decision is
consumed; expiry is `server.approval_ttl_secs` (3600). Denial pushes a
`tool_result` error carrying the note. The store holds at most 1000, with a
per-root-principal share: at its share a principal's own oldest request is
evicted. The gate binds models only: a direct HTTP call by a caller holding the
route's scopes runs at once.

### 8b. Flows

```python
app.flow(name, *, pipeline=None, parallel=None, merge="collect", route=None,
         default=None, classify_with=None, classify_prompt=None,
         map=None, over=None, plan=None, reduce=None, concurrency=4, max_items=50,
         on_error="fail", vote=None, judge=None, refine=None, critic=None, max_rounds=3,
         description="", scopes=(), expose_scopes=None, token_budget=None,
         expose_at=None, tool=True, input_schema=None) -> None
```

Exactly one of `pipeline` / `parallel` / `route` / `map` / `vote` / `refine`
(the last three are 2.10, §8b.1); an option of another shape is a `ValueError`.
A step is a tool name or
`{"tool": name, "input": template}`; every step must be an exposed tool, a
flow may not contain itself, and (2.9) a flow whose steps name an
approval-gated tool, transitively through nested flows and parallel/route
branches, is a boot error: a flow cannot suspend, and in 2.8 the gated step ran
unchecked. `flow::call_step` refuses such a step again (WC309), and MCP and
behaviours refuse to start such a flow. Executed in Rust (`flow.rs`) under a delegated
principal, `depth + 1`, and one shared budget. Mounted at
`/flows/<name-with-hyphens>` as a
tool named `<name>`.

Argument rules without a template: agent target → `{"input": <previous>}`
(an object with an `input` key passes through; anything else is stringified);
other targets → an object passes through, a scalar becomes `{"input": …}`.
Agent and flow results are envelopes; the next step receives `output`. A step
whose run is `awaiting_approval` or `failed` fails the flow. Templates:
`"$"` incoming, `"$.a.b"` path, `"$input"` original, `"$input.a"` path.

Route flows classify with a forced `choose` tool whose schema enumerates the
labels; an unknown label falls to `default`, else the flow fails naming the
label. The classifier is charged to the ledger as `flow:<name>`.

A flow started on a spent budget runs nothing (not even the classifier) and
reports `budget_exhausted`.

Result: `{flow, run_id, status: completed|budget_exhausted, output, steps:
[{tool, duration_ms, ok, error?, label?}], usage: {tree_tokens}, duration_ms}`.

### 8b.1 Swarm shapes (2.10)

Three more `FlowKind`s, run by `flow::run_map`, `run_vote` and `run_refine`.
`FlowKind::steps()` lists every step of every shape, and boot validation and
the approval-gate walk go through it: **a new shape must add its steps there**
or a gated tool can hide in it.

- **`map=worker`** (`over=`, `plan=`, `reduce=`, `concurrency=4` (1–32),
  `max_items=50` (1–1000), `on_error="fail"|"skip"`). `plan` runs on the
  flow's input; the list is `over` resolved against the plan's output (the
  input without a plan), or, with no `over`, the value itself or its `items`.
  Not a list, or longer than `max_items`: `WC321`, no worker run. One worker
  call per item through `stream::buffered(concurrency)`, so results and
  `steps` are in item order. The budget is read as each item's turn comes; an
  item past it is not started (`null`, counted in `not_started`, status
  `budget_exhausted`, no reduce). `skip` leaves a failed item `null` and lists
  `{index, error}` under `failed`; if every worker that ran failed the flow
  fails anyway. An empty list returns `[]` and runs nothing. Envelope adds
  `items`, and `failed` / `not_started` when non-empty.
- **`vote=[voters]`** (`judge=`; 1–16 voters). Voters run concurrently on the
  flow's input; a failed voter abstains, all failing fails the flow. No judge:
  plurality over `vote_key` (text: case and whitespace runs ignored; else the
  JSON), ties to the answer given first. A judge agent with no template gets
  one prompt with the task and the numbered candidates; any other judge gets
  `{"input": task, "candidates": [{"voter", "answer"}]}`. Envelope adds
  `tally: [{answer, votes, voters}]`, `abstained`, `decided_by:
  "plurality"|"judge"`. Budget spent before the judge: the plurality, status
  `budget_exhausted`.
- **`refine=worker, critic=`** (`max_rounds=3`, 1–10). One draft, then up to
  `max_rounds` reviews; each failed review but the last is followed by a
  revision. The critic answers an object with boolean `passed` (`pass` is read
  too; text holding that JSON is recovered), else `WC322`. Agents get prompts
  built by the flow; other tools and templates get `{"input": task, "draft",
  "feedback", "round"}`. Envelope adds `rounds`, `passed`, and `feedback` when
  it did not pass; status `max_rounds` (not an error) returns the last draft.

`App::run_flow` answers 500 with `WC321`/`WC322` when the flow's own error
names one, else `WC315` (`WC402` for a spent budget), as before. Since 2.10
`flow::build_args` sends an agent step a non-text `input` as its JSON (the
agent route refuses anything but a string), which is what lets a flow that
answers a list feed an agent in an outer flow.

```python
app.swarm(name, *, agents, entry=None, description="", expose_at=None,
          expose_scopes=None, tool=True) -> None
```

Pure Python (`app.py`): appends each member to every other member's
`handoffs`, and adds a route `/swarms/<name-with-hyphens>` whose op is
`{"kind": "agent", "agent": entry}` with tool name `<name>`, guarded by
`expose_scopes` or else the entry agent route's scopes. Nothing in the
manifest says "swarm"; `security_report()["swarms"]` and the context pack list
them. Members must be declared first (`ValueError` with a suggestion). The
run's `max_steps` and `token_budget` are the entry agent's, which bounds
members handing off in a cycle.

---

## 8a. Images and vision

No vision model is embedded (DESIGN §5); pixels are carried to the model.

- **Marker.** An image inside any JSON value is the one-key object
  `{"$image": {"media_type": "image/png|jpeg|gif|webp", "data": "<base64>"}}`
  or `{"$image": {"url": "http(s)://…"}}`. `webcortex.Image`
  (`python/webcortex/media.py`) serialises to it via `__webcortex_json__`, which
  `_bridge._fallback` honours; `from_bytes | from_path | from_url | from_pil |
  from_array(pixels, bgr=False)` — `from_array` is a stdlib PNG encoder that
  takes NumPy `uint8` arrays by duck typing or nested lists.
- **Runtime** (`crates/webcortex-core/src/agent/vision.rs`). `dispatch_call`
  runs `vision::extract` on a tool result *before* `bounded`: each marker
  becomes a placeholder string and a canonical Anthropic image block appended to
  the `tool_result.content` array (`tool_result_with_images`). The step record
  gets `vision::redact` (size, no base64). `vision::prune` runs before every
  provider call and keeps the newest `policy.max_images` images as pixels.
  Input images (`RunOptions.images`, from the request's `images`) precede the
  text block of the first user message. Limits: 16 images, 5 MB each. A
  caller's image `url` naming a loopback/private/link-local/metadata host is
  refused (`vision::names_an_internal_host`); tool-returned URLs are not.
- **OpenAI-compatible** (`to_openai_messages`): tool messages stay text; tool
  images follow in one `user` message as `image_url` parts (data URLs).
- **MCP** `tools/call`: images become `{"type": "image", "data", "mimeType"}`
  items after the text item; `structuredContent` is the redacted value.
  `tools/list` annotations carry `actuator`, and `destructiveHint` /
  `openWorldHint` are true for actuators.
- **FakeProvider** appends ` [saw N image(s)]` when the last message held images.

## 8b. The device hub (2.3)

`crates/webcortex-core/src/devices.rs` and `ws.rs`; Python declarations in
`app.camera / app.sensor / app.watch` (`python/webcortex/app.py`), client in
`python/webcortex/client.py`.

- **Manifest:** `devices: [DeviceDef]` (`kind` camera|sensor, `source`
  PullSource for IP cameras, `keep`, `max_fps`, `max_frame_bytes`) and
  `watchers: [WatcherDef]` (`device`, `agent`, `input`, `every_secs` ≥ 1,
  `only_on_change`, `scopes`, `max_runs_per_hour`, `webhook`). Routes use
  `Op::Device { device, action }` with `DeviceAction` snapshot | image |
  telemetry | insights | ingest_frame | ingest_telemetry | socket_ingest |
  socket_stream | connect_page | view_page. `app.camera` registers all of them
  under `/devices/<name>/…`; the snapshot, telemetry and insights routes are the
  tools `<name>_snapshot|_telemetry|_insights`.
- **Hub:** `DeviceHub` on `App` (`app.devices()`). Per device: a `VecDeque`
  ring of `Arc<Frame>`, latest telemetry, last 32 insights, and a
  `tokio::sync::broadcast` channel (capacity 64; slow subscribers get
  `lagged`). `push_frame` sniffs the media type from magic bytes, enforces
  `max_frame_bytes` and `max_fps` (a GCRA with half an interval of tolerance,
  `Device::admit`; `IngestError::TooFast` → 429 over HTTP, silent drop over
  WS). Sequence numbers are assigned under the ring's lock. Pulled cameras are
  fetched in `current_frame`; concurrent askers share one in-flight pull.
- **WebSockets:** `server.rs` detects an upgrade after authentication and rate
  limiting, then calls `ws::accept`, which runs `App::authorize` (route match
  and scope check, the same check as `dispatch`) and spawns the socket task.
  Ingest replies go through a 16-message queue on their own task and are
  dropped when the device is not reading; every send has a 30 s stall limit
  (`Timing`), streams are pinged when quiet, and protocol errors are closed
  with 1002/1007/1009 (`close_for`).
  Connections are served with `serve_connection_with_upgrades`. A browser may
  authenticate an upgrade with `?access_token=` (only on upgrades with no header
  credential): a three-segment token becomes `authorization: Bearer` when JWT is
  configured, anything else the API-key header. A JWT socket is closed at the
  token's `exp`. Agent routes accept
  sockets too: `RunOptions.events` (an mpsc sender) receives
  `{"type":"step"}` from `RunState::emit`, called after each model step, each
  tool call, at the top of the loop and in `finish`.
- **Ingest authority is by scope, not by device.** Every device that keeps the
  default `ingest_scopes=["devices:ingest"]` accepts any key holding it. For
  per-device keys, give each device its own scope (`devices:ingest:<name>`);
  the default is kept for compatibility.
- **Watchers:** `devices::spawn_watchers` (called in `serve_with_shutdown`,
  aborted on shutdown) → `run_watcher_once`: current frame and telemetry →
  SHA-256 of their bytes (skip if unchanged and `only_on_change`) → hourly
  ceiling → `invoke_agent` as principal `watcher:<name>` with the frame in
  `RunOptions.images` → an insight (with `error` when the run failed) →
  `publish_insight` (subscribers), an audit `watcher_run` event, and a webhook
  POST on a spawned task.
- **FakeProvider** works unchanged: watcher inputs are echoed with
  ` [saw N image(s)]`.

## 8c. Structured output, request options, traces, evals (2.8)

**Structured output** (`app.agent(output=...)` → `AgentDef.output_schema`). `output` is a
dataclass, a `TypedDict` or a schema dict; its top-level type must be `"object"`
(`_output_schema` in app.py, `schema::output_schema_problem` at boot). The agent loop
(`agent.rs`) then:

- offers one more tool, `FINAL_TOOL = "final_answer"`, with that schema (`specs_for`), and
  adds a sentence to the system suffix. Both follow the **entry** agent across a handoff;
- validates a `final_answer` call in `execute_calls` with `schema::validate`. A match is an
  `output` step, `st.final_answer`, a `tool_result` `{"accepted": true}` (so the session
  replays cleanly), and the run finishes `completed` at the top of the loop with
  `RunResult.data` set and `output` holding the same JSON as text;
- on a mismatch pushes an `output` step with `code: "WC318"` and returns the problems to the
  model as the tool's error result (`reject_output`). A prose answer is searched for
  conforming JSON (`recover_json`); failing that the model is corrected and the next call
  **forces** the tool (`force_final`). After `MAX_OUTPUT_REPAIRS` (2) corrections the run is
  `failed` with `WC318`;
- **models that refuse forcing (2.11).** `provider::FORCED_TOOL_REFUSED_BY` (Opus 5.5,
  Sonnet 5.5, Fable/Mythos 5.1/5.2) plus any model that answered a forced call with
  `tool_choice: type "tool" and "any" are not supported` (`learned_unforceable`, process
  lifetime, retried unforced at once). `AnthropicProvider::complete` sends those
  `tool_choice: auto`, a second system block (after the cached one) telling the model to
  call the tool, and `strict: true` on the forced tool when `strict_compatible(schema)`
  (a conservative reading of the strict subset; a schema the API refuses under strict is
  resent without it and remembered), and sets `ProviderResponse::unforced`. The
  `CompletionRequest` is unchanged, so cassette fingerprints are too. Callers: a forced
  step whose response `skipped_unforced(FINAL_TOOL)` fails the run with `WC329` (it was
  already re-asked by the correction), and prose on such a step is never `recover_json`ed;
  `ctx.ask` and a flow's `choose` re-ask once (`correction_turns` +
  `provider::call_the_tool_now`) and then fail with `WC329`;
- **refusals.** `stop_reason: "refusal"` → `StopReason::Refusal` + `ProviderResponse::refusal`
  (category, explanation). The agent loop charges it, records a model step with `WC328`
  and the category, keeps none of the refused output and fails the run; compaction, `ctx.ask`
  (`code`, `category` on the error), flows (502 `WC328`) and `evolve` treat it as an
  error. `model_context_window_exceeded` → `StopReason::ContextWindow`: cut off like
  `max_tokens` (status `max_tokens`) with code `WC330`. `pause_turn` cannot arise (no
  server tools: `tools` is reserved), so it stays `Other`;
- `flow::unwrap_output` hands the next step `data` rather than `output` when a run has it.

`schema.rs` is a deliberate subset of JSON Schema (the keywords `schema.py` emits, plus
bounds, `uniqueItems`, `anyOf`/`oneOf`/`allOf`, and `$ref` to a local `#/$defs/...`);
unknown keywords are **ignored**. Do not make it refuse them, and do not add a regex
dependency for `pattern`. `patternProperties` is ignored and, when present, switches off the
`additionalProperties` check for that object. Known keywords of the wrong type (a non-list
`required`, a fractional `minItems`, a dangling local `$ref`) are refused at boot by
`output_schema_problem`, and so is a `$ref` graph the checker could not follow (`ref_graph`:
an in-place cycle, or more than `MAX_REFS_IN_PLACE` in a row). Numeric equality is by value
and recursive; integers in the 64-bit range compare exactly, and a double beyond it
(`rounded`) never passes `type: integer` or an equality that rests on it. Checking must stay
polynomial: alternatives are tried fail-fast in a trial `Sink` (scalars first), `anyOf`
stops at the first match and `oneOf` at the second, `$ref` verdicts on objects and arrays are
memoised by address, and a step budget (`STEPS_PER_VALUE`, `MIN_STEPS`, `MAX_STEPS`) ends a
check with one problem. Do not add a keyword that walks the value without going through
`check`, or the budget stops counting it. `agent.rs` checks answers on the blocking pool
(`check_output`); `ctx.ask` checks them with the GIL released. `schema.py` closes dataclass and `TypedDict` output schemas
(`additionalProperties: false`; `dict[str, X]` stays open) and describes a recursive type
under root `$defs`. Prose recovery (`recover_json`) returns the **last** balanced JSON object
that parses.

A typed agent may not hand off, directly or transitively, to an agent whose `tools` include
a `final_answer` route (boot error), and `specs_for` never sends two tools of one name.

**Request options** (`options=` on agents and behaviours, `app.request_options` /
`app.provider(options=)` per provider → `AgentDef.options`, `BehaviourDef.options`,
`ModelsConfig.options`). `provider::apply_options` writes each key as a top-level field of
the request body on **both** wire formats, last, so an option overrides a keyword; `null`
removes a field. `ProviderRegistry::complete` merges the provider's options beneath the
agent's (`options_for`; the provider name is the model's prefix, else `openai` for
`gpt-*`/`o1`/`o3`/`o4`, else `anthropic`). `RESERVED_OPTIONS` (`model, messages, tools,
tool_choice, system, stream`) are refused in Python, in `Manifest::validate`, and skipped
in `apply_options`. This is a pass-through, not an abstraction: **do not translate,
rename or validate an option per provider.**

**Traces** (`trace.rs`). `Tracer` on `App` (`app.tracer()`): a mutex-guarded ring of the
last `tracing.keep` (200) traces, each at most `max_spans` (500) spans. Span kinds: `agent`
(`AgentRuntime::run`, ended in `finish` or by `CancelGuard`), `model` and `tool` (RAII
`Scoped` guards in `drive_steps` / `dispatch_call`, cancelled if dropped), `handoff` and
`output` (zero-length `event`s), `flow` and `behaviour` (`App::run_flow` /
`run_behaviour`), and the behaviour's own calls (`behaviour.rs`). The context is explicit:
`WebCortexRequest.trace` and `RunOptions.trace` carry a `TraceCtx`, and
`App::call_tool_traced` passes the caller's span down. **Any new op that re-enters the
dispatcher must pass its span as well as `depth + 1` and the budget**, or the nested run
starts a trace of its own. A root span adopts a valid incoming `traceparent`
(`RunOptions.traceparent`, `App::span_for`). `RunResult.trace_id`, the flow envelope's
`trace_id` and the `x-webcortex-trace` response header (depth 0 only) name the trace.
**A span never holds a prompt, an argument, a result or a credential** — names, timings,
token counts and codes, the same rule as the recorder. Attribute names follow the
OpenTelemetry GenAI conventions where one exists. Only model-backed routes open spans;
keep it that way so plain routes never take the tracer's lock.

Export: `Tracer::export_target` resolves the endpoint (manifest, then
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, then `OTEL_EXPORTER_OTLP_ENDPOINT` + `/v1/traces`)
and `start_export` (called in `serve_with_shutdown`) posts OTLP/HTTP **JSON** batches with
the app's own `reqwest` client. It is lossy by design: a bounded queue, failed batches
dropped and counted, no retry. Do not add the OpenTelemetry SDK crates for this.

**Evals and cassettes** (`evals.py`, `agent/replay.rs`, `_core.eval_call`). `app.eval`
appends an `EvalCase` to `app._evals` (never to the manifest). `run_evals` calls
`_core.eval_call(manifest_json, dispatcher, workers, tool, args_json, scopes, mode,
cassette_json)` once per eval: it builds a fresh `App` with the Python bridge, swaps the
provider with `App::with_provider` for `record` (`RecordingProvider` around the registry) or
`replay` (`ReplayProvider`), calls the tool through `App::tool_response` as principal `eval`,
and returns `{status, body, error, usage, trace, cassette?, replay?}`. Expectations are
checked in Python (`check_result`); `tools_called` is read from the trace, so it sees the
whole tree. Replay is per agent name, in recorded call order, and each call's
`replay::fingerprint` (agent name, model alias and the concrete model it resolved to, system,
context provider names and static definitions, tools with schemas, forced tool,
`max_tokens`, `temperature`, `reasoning`, the agent's options merged over the provider's)
must match or the call fails with `WC319`; 2.8.0 cassettes are therefore stale once. The
conversation is deliberately **not** fingerprinted: tool results carry run ids
and timings. `WC320` is an unreadable cassette or an eval that cannot be run (every
`OSError` on a cassette, with the path). Trace-derived checks (`tools_called`,
`tools_not_called`, `max_model_calls`) **fail closed** when the trace is missing or has
dropped spans. Refused calls (`WC307`, `WC317`, `WC602`, `WC502`) are not "called". `expect`
values are type-checked at declaration; `true` never equals `1` in `data`; an exception in
`check` fails that eval only. There is no model-graded check, on purpose.

## 9. Introspection and output

| call | returns |
| --- | --- |
| `app.check()` | validated report: routes, tools, agents, behaviours, flows, contexts. Raises on any invalid declaration (2.9: including a page template that is missing or does not parse). `webcortex check` also prints `route_table`: one `{method, path, engine, tool, scopes}` per route |
| `app.manifest()` / `app.manifest_json()` | the manifest the Rust runtime executes |
| `app.openapi()` | OpenAPI document, with `x-webcortex-tool` and `x-webcortex-op` extensions |
| `app.schema_sql` | property — DDL for declared resources and memories |
| `app.typescript_client()` | dependency-free typed TS client source |
| `app.security_report()` | public attack surface, `auth_configured` flag, agents, behaviours, flows, memories |
| `app.context_pack()` | the app described for a coding model (Markdown); `webcortex context` |
| `app.run()` | hand the manifest to Rust and serve |
| `app.run_evals(mode="auto", directory="evals", only=None)` | run the declared evals in-process; the report `webcortex eval` prints |
| `app.traces()` / `app.trace(id="latest")` | the running app's recent traces / one with every span |

Control plane (admin scope once auth is configured): `/health`,
`/openapi.json`, `/tools`, `/routes`, `/agents`, `/behaviours`, `/flows`,
`/contexts`, `/models`, `/usage`, `/audit`, `/approvals`,
`POST /approvals/{id}`, `/security`, `/status`, `/errors`, `/devices`,
`/traces`, `/traces/{id}`, `/halt`, `POST /halt|release`, `POST /mcp`. Only `/health` is open,
and `POST /mcp` (plus `app.mcp(mount=...)`) also admits `webcortex:mcp`, which reaches nothing
else (2.11). `GET`/`DELETE /mcp` are 405.

### 9a. Agent surfaces (2.11): MCP and the agent CLI

| declaration | what it adds |
| --- | --- |
| route kwargs `title`, `destructive`, `open_world`, `examples`, `resource` | MCP `title` / annotations, the CLI's `--yes` rule, help examples, a resource URI for a GET route |
| `@app.tool(name=None, ...)` | exactly `@app.post("/tools/<name>", tool=True, tool_name=name, ...)` |
| `@app.mcp_resource(uri, ...)` | a GET route at `/resources/<name>[/{param}]` served as an MCP resource (fixed URI or level-1 template) |
| `@app.mcp_prompt(name=None, ...)` | a POST route at `/prompts/<name>`; `str` parameters only; returns a `str` or `[{"role", "content"}]` |
| `app.mcp(instructions=, page_size=200, builtins=True, output_schemas=True, mount=None)` | server settings; `output_schemas` holds results to the declared schema (WC326) |
| `app.cli(argv=None, prog=None)` | the agent CLI (`python/webcortex/agentcli.py`) |
| `ctx.progress(done, total=None, message="")` | behaviour progress to an MCP caller that asked |
| `webcortex.testing.MCPTestClient` | in-process MCP for tests (`_core.LocalApp`) |

Rules:

- **`crates/webcortex-core/src/surface.rs` is the one choke point** from "tool name + arguments +
  principal" to a call, for MCP over HTTP and stdio, the CLI and the test client: the gate
  (checked first), scopes, the in-process actuator rule, the per-op timeout, output validation,
  the audit record. Do not add a second path from a tool name to a handler.
- `Manifest::destructive_of` is the one rule for "may this destroy something". Undeclared is
  treated as destructive everywhere.
- In-process surfaces build the app with `App::into_in_process()`: permanently halted.
- **Nothing but JSON-RPC on the stdio protocol stream.** `mcpserve.claim_stdio()` points fd 1
  at stderr before the app is imported; never `print` in the serve path.
- Names, titles, descriptions, `instructions` and schemas come from source code only; no
  runtime data (rows, model output, device names learnt later) may reach them.
- Never write a key into a client config, AGENTS.md, a manifest or an error;
  `webcortex mcp config/install` reference `WEBCORTEX_API_KEY`.
- The agent CLI's contract (one JSON line off a terminal, exit codes 0-10 and 130, `--yes`,
  `--dry-run`, `--arg-NAME`) is shared with Jongo; change it only together.

### 9b. Tool servers (2.11): the guard

`ToolServer(name, instructions=...)` (python/webcortex/toolserver.py) is a WebCortex app that is
its own MCP server and agent CLI for another system. Tool code reaches that system through the
guard helpers, never directly:

| declaration | what it gives a tool |
| --- | --- |
| `app.secret("NAME", required=True, min_length=8)` | a `guard.Secret`: env `NAME` or the file in `NAME_FILE`; never prints; its value is scrubbed from every output |
| `app.upstream(name, base_url, bearer=secret, redirects=0, allow_private=False, allow_http=False, ca_file=None, ...)` | a handle: `acme.get("/issues/{id}", id=7).json()`; one origin, vetted address, no redirects, credentials never leave the origin, size and time caps |
| `app.files(name, path, write=False, max_bytes=1 MiB, symlinks=False, create=False)` | a `guard.Root`: relative names only, opened without following links, regular files only |
| `app.program(name, path=None)` | a `guard.Program`: `.run(*args)`; argument list, never a shell; group killed at the timeout |
| `app.capabilities(strict=None)` | strict mode: the audit-hook tripwire (not a sandbox) |
| tool kwargs `timeout`, `max_output`, `on_overflow`, `untrusted`, `audit_args` | per-call limits and result marking |

Rules:

- **`python/webcortex/guard/_core.py` is shared with Jongo byte for byte** (and
  `tests/agent_security_vectors.json` with it); `tests/test_guard_sync.py` pins its sha256.
  Never edit it here: change both projects or neither (the oss-dev skill says how).
- A `GuardError` reaches every surface through `guard.to_error` (`_bridge._deliver_exception`):
  code by `guard.CODES[(kind, reason)]`, `capability` and `retryable` in the error. New reasons
  need a row there (a test fails otherwise) and every new WC code a catalogue entry and a docs row.
- The manifest holds secret NAMES only. Do not add a code path that writes a value to it.
- `<prog> mcp serve|config|install|pin|verify` live in `python/webcortex/standalone.py`, parsed
  from the raw argv (never through `--url` mode). `--http` is MCP only and needs a token or an
  explicit `--no-token` on loopback; install entries come from the shared `guard/_install.py`.

`check()`, `openapi()`, `typescript_client()` and `security_report()` all
`from . import _core`. They are the first things to fail when the extension is
missing — which is exactly the failure described in §11.

### 9c. Your own AI API (2.11): `models_from_env`, `agent_tools`, tree limits

- `app.models_from_env()` sets `default`/`fast` from `ANTHROPIC_API_KEY` | `OPENAI_API_KEY`
  (+ `OPENAI_BASE_URL`) | `OPENROUTER_API_KEY` | `OLLAMA_HOST`, with `WEBCORTEX_MODEL` /
  `WEBCORTEX_FAST_MODEL`. It returns names, never a key. Keep it that way.
- `app.agent_tools(scopes=|key=, allow=, read_only=, confirm=, max_tool_calls=200)`
  (`python/webcortex/agenttools.py`) wraps a `LocalApp`: `tool_schemas("anthropic"|"openai"|"mcp")`
  from MCP `tools/list`, `execute_tool_call(...)` through MCP `tools/call`. Everything a surface
  enforces comes from `surface.rs`; this file adds only the allowlist, read-only, the confirm rule
  (destructive or undeclared needs `confirm=`, else WC327), the per-set cap (WC407) and the
  client-side fence for `webcortex/untrusted` results. Approval-gated tools are never offered.
- Model keys: `agent/provider.rs` `endpoint_refusal` (https, or http to loopback; WC111),
  `provider_client()` (no redirects), `read_capped` (32 MiB), `scrub_secret`. The app registers
  `model_key_envs()` values with the hygiene (`app.rs`). New provider code must use these.
- Tree limits live on `SharedBudget`: `charge_call()` is taken in `App::tool_response` (every
  in-tree call, one place) and on each handoff; `exhausted()` covers tokens, calls and the
  deadline; `exhausted_code()` says which (WC402/WC407/WC408). Roots build it with
  `SharedBudget::with_limits` from their def's `token_budget`, `max_tool_calls`
  (`DEFAULT_TREE_TOOL_CALLS` = 2000) and `max_seconds`; nested runs share the root's.
- The agent loop cleans every tool result with `app.hygiene()` and fences `untrusted_tool(...)`
  results with `surface::wrap_untrusted`; swarm judge/critic/reviser prompts fence peers' text
  (`flow.rs` `PEER_NOTE`). Changing these prompts makes cassettes stale (WC319).

### Type annotation → JSON Schema

`webcortex.schema.json_schema_for` handles: `str`, `int`, `float`, `bool`,
`bytes` (base64), `datetime.date`, `datetime.datetime`, `None`, `Any`,
`Optional[X]` / `X | None` (as `nullable`), `Union` (as `anyOf`), `list`, `set`,
`frozenset`, `tuple` (`tuple[int, str]` as `prefixItems`), `dict`, `Literal`
and `Enum` (as `enum`), `TypedDict`, `Annotated`, `NewType`, `UUID`, `time`,
`Decimal`, and dataclasses (a recursive one is described loosely at the point
it recurs). `schema.coerce` converts inputs to the same types (dates, enums,
UUIDs, base64 `bytes`, nested dataclasses, `list[Item]`) and passes through
anything it cannot convert without losing information.

**Unknown types degrade to `{}` — accept anything — rather than raising.** A
handler with an exotic signature still serves traffic; it just advertises a less
precise tool schema. Do not "fix" this by making it raise.

Handler return values are encoded by `_bridge._fallback` / `jsonable`:
dataclasses (slotted too) by field, enums by value, dates and times as ISO
8601, `Decimal`/`UUID` as strings, bytes as base64, sets and generators as
arrays, NaN/±inf as `null` (strict JSON has no spelling for them), and a
reference cycle is a refused response rather than a crash. Behaviour results
go through the same rules before they cross into Rust.

Since 2.10 the encoder itself is native (`_core.encode_response`, which
`_bridge._encode` names), byte-identical to
`json.dumps(payload, default=_fallback, allow_nan=False)` with the
`jsonable` second pass, and its depth limit is a fixed 1,000 levels. The
rules stay in Python: change `_fallback`, never a Rust copy of it. The few
types the encoder answers without calling `_fallback` (exact dates, `Decimal`,
and `UUID`/enum/dataclass values that define none of its hooks) follow its
rules exactly; `tests/test_bridge_differential.py` holds them to it.

---

## 10. The CLI

```
webcortex new NAME [-t api|fullstack|agent|behaviour|orchestration|robotics|hub] [-d DIR] [--description D]
webcortex keygen
webcortex dev      [target] [--host H] [--port P] [--workers N]
webcortex run      [target] [--host H] [--port P] [--workers N]
webcortex check    [target]
webcortex openapi  [target]
webcortex tools    [target]
webcortex sql      [target]
webcortex security [target]
webcortex typegen  [target] [-o client/api.ts]
webcortex context  [target] [--json] [--show-secrets]
webcortex mcp-config [target]
webcortex evolve   REQUEST [target] [-m MODEL] [-o FILE] [--json]
webcortex halt     [target] [--reason R] [--status] [--key K] [--url U]
webcortex release  [target] [--key K] [--url U]
webcortex doctor   [target] [--online] [--json] [--url U] [--key K]
webcortex status   [target] [--json] [--url U] [--key K]
webcortex explain  [CODE] [--list] [--json]
webcortex trace    [TRACE_ID|latest] [--app target] [--json] [--url U] [--key K]
webcortex eval     [target] [--record | --replay | --live] [--dir D] [--only NAME]... [--list] [--json]
```

`doctor` exits 1 when any check fails; `eval` exits 1 when any eval fails;
`status` and every other command exit 1 on a coded failure. A CLI failure prints `error[WCnnn]: …` + `hint:` to stderr,
or `{"ok": false, "error": {code, message, hint}}` on stdout with `--json` (and
always for `check`).

`halt` and `release` call the running app's control plane (`POST
{control_prefix}/halt|release`, admin scope) using `--key` or
`$WEBCORTEX_API_KEY`, at `--url` (2.9), else `WEBCORTEX_HOST`/`WEBCORTEX_PORT` or
the app's own over plain HTTP.

`context --json` replaces upstream and camera header values, and any
`user:password@` in an upstream, camera, webhook or database URL, with
`"<redacted>"` unless `--show-secrets` is passed. `mcp-config` prints the `mcpServers` entry and a
shell-quoted `claude mcp add` command (server name reduced to `[A-Za-z0-9_-]`).
`dev` does not reload; restart it after editing `api.py`.

`evolve` calls `_core.ask_model(manifest_json, model, system, prompt, schema,
max_tokens)`, which builds a `ProviderRegistry` from the app's `models`
config and the environment, so aliases and declared providers work on the
command line. It prints a proposal and never edits files.

`target` defaults to `api.py` and accepts `module` or `module:attr`. A `.env`
file is loaded before the app is imported, for every command except `new` and
`keygen`.

`webcortex security` exits 0 even when nothing is authenticated, but prints a
warning to **stderr**. If you are scripting a gate, check
`security_report()["auth_configured"]`, not the exit code.

---

## 10a. Diagnostics (2.5): error codes, doctor, the live view

**The catalogue** is `crates/webcortex-core/src/errors.rs` (`CATALOGUE`, one
`ErrorInfo {code, title, category, status, hint}` per code). It is the single
source: Python reads it through `_core.error_catalogue()` (`webcortex/errors.py`),
and `docs/error-codes.md` lists it (regenerate the page from
`webcortex explain --list --json` when you add a code). Ranges: `WC0xx`
internal, `WC1xx` config, `WC2xx` HTTP, `WC3xx` agents/providers, `WC4xx`
limits, `WC5xx` devices/actuators, `WC6xx` auth. Tests on both sides scan the
sources for `"WCnnn"` literals and fail on one that is not catalogued, and the
Python test also fails if the docs page lacks one.

- **A code, once released, keeps its meaning.** Add codes; never renumber or
  repurpose one.
- **Every new error site uses `WebCortexResponse::coded(status, "WCnnn", msg)`**
  (or `coded_with_hint` for a hint specific to the occurrence).
  `WebCortexResponse::error(status, msg)` still works and picks the generic
  code for the status (`errors::code_for_status`); prefer a specific one.
  Bodies are `{"error": {status, message, code, hint}}` — `status` and
  `message` are the 2.4 fields and must stay — plus the `x-webcortex-error`
  header, which is what `error_code()` reads.
- Python: `HTTPError(status, message, *, code=None, hint=None)`; unhandled
  handler exceptions are `WC002`, behaviours `WC003`.
- Agent runs: `RunResult.code`/`hint` for every status except `completed` and
  `awaiting_approval` (`outcome_code` in agent.rs); `Step.code`/`hint` on
  failed steps. Provider errors are strings, classified by
  `errors::classify_run_error` — if you reword a provider error, its test in
  errors.rs tells you.
- MCP tool errors: `structuredContent.error {code, message, hint}`; JSON-RPC
  errors: `error.data {code, hint}`.

**The live view** is `status.rs`. `Recorder` (on `App`, `app.recorder()`) is fed
by `server::handle` once per request (`record_request`: lock-free atomics in a
slot per route id, plus a mutex-guarded ring of the last 100 failures), by the
agent runtime (`run_started` / `run_progress` / `run_finished`, failed and
refused tool calls via `record_failure("tool", …)`), by MCP tool errors and by
watchers. `status::snapshot(app)` (`app.status()`) builds the document for
`GET {prefix}/status`, the `webcortex_status` MCP tool and the
`webcortex://status` resource. **Never put a body, header, query string or
credential into the recorder**; failures record the route *pattern*.
Throughput with and without it is in `benchmarks/diagnostics/RESULTS.md`; keep
the request path free of locks and allocation on success.

**MCP built-ins**: `webcortex_status`, `webcortex_explain` and (2.8) `webcortex_trace` tools and the
`webcortex://status` / `webcortex://errors` resources, offered only when the
caller may read the control plane (`mcp::may_observe`). An app tool with the
same name shadows the built-in.

**Doctor** (`diagnostics.py`) checks presence of every env var the app names,
never its value; model resolution goes through `_core.diagnose_models`, i.e.
the runtime's own `ProviderRegistry::diagnose`, so it reports the exact error a
run would fail with.

**Fake provider:** `fail:<message>` as the input makes the call fail with that
message (e.g. `fail:anthropic 529: overloaded` → `WC304`).

---

## 11. Resolved: the CPython 3.14 import failure

**Status: fixed in 0.3.2.** 3.12, 3.13 and 3.14 — GIL-enabled and free-threaded
— are all supported, tested and shipped. Kept here because the *reason* it took
a day to find is a trap worth not repeating.

On CPython **3.14.7 with the GIL enabled**, importing the compiled extension
fails:

```
ValueError: module functions cannot set METH_CLASS or METH_STATIC
```

Established by controlled runs, not inference:

| interpreter | pyo3 0.29.1 | pyo3 0.29.2 |
| --- | --- | --- |
| 3.12, 3.13 | passes | passes |
| 3.14.6, GIL-enabled | passes | passes |
| **3.14.7, GIL-enabled** | **fails** | **passes** |
| 3.14.7 free-threaded (`3.14t`) | passes | passes |

### The cause

pyo3 **0.29.1**, fixed upstream in **0.29.2**.

### Why that took a day to establish

`crates/webcortex-py/Cargo.toml` was changed to require `0.29.2` early on. The
failure continued, so the fix looked falsified — and on that basis 3.14 was
dropped from the matrix and the wheel set entirely.

It had never been built. `Cargo.lock` still pinned `0.29.1`. Cargo resolves the
newer version at build time, so any *fresh* build was correct, but
`Swatinem/rust-cache` keys its cache off `Cargo.lock` — which had not changed —
so every CI job restored objects compiled against the broken version.

The tell was available and went unread for hours: a dispatch-only probe on the
same commit and the same 3.14.7 build imported cleanly, and its only material
difference from the failing job was a cold cache.

### The second cause, found while shipping 2.0

The same error came back on the macOS 3.14 job of the 2.0.0 branch, with
pyo3 0.29.2 correctly pinned and Homebrew's CPython 3.14.7 — a combination
the table above says passes. The log showed the tell: the job compiled only
`webcortex-core` and `webcortex-py`; pyo3 came from a cache whose key was
**identical to the one the passing 3.14t job restored**.

`Swatinem/rust-cache` keys on the job id, and every entry of the Python
matrix has the id `python`, so 3.12, 3.13, 3.14 and 3.14t on one OS shared
one cache. `pyo3-ffi`'s build script configures itself against the interpreter
it is built with (`Py_GIL_DISABLED` among other things), and cargo's
fingerprint does not include the interpreter. A GIL-enabled 3.14 job that
restored objects built by the free-threaded job therefore imported a module
compiled for the wrong ABI — and whichever matrix job won the race to save
the cache decided whether the *next* run passed. That is what "passed at
09:54 and failed at 10:17" was.

The cache key now includes `matrix.python`. The pyo3 0.29.1 → 0.29.2 upgrade
was still correct; it was just not the whole story.

### What now prevents a repeat

- `Cargo.lock` pins 0.29.2 explicitly.
- The rust-cache key hashes `Cargo.toml` as well as `Cargo.lock`, so a manifest
  change invalidates the cache even when the lock lags behind it.
- The rust-cache key includes the matrix interpreter, so builds for different
  ABIs never share compiled objects.
- CI prints the resolved interpreter as a `::notice::` on every job, and raises
  `_core` import failures as `::error::` annotations.


**If you are ever debugging a dependency fix that appears not to work: build once
with a cold cache before concluding anything.** A cache that silently serves
objects from before your change will falsify a correct hypothesis.

**Symptom to recognise:** a wall of ~100 pytest fixture errors that all bottom
out in `from . import _core`. That is one binding failure, not a hundred test
failures. CI imports `_core` explicitly right after the build so this surfaces in
three seconds rather than several minutes.

---

## 12. Working on this repository

### Build a working copy

```bash
uv venv --python 3.14t         # or 3.12 / 3.13 / 3.14
uv pip install maturin pytest
source .venv/bin/activate
maturin develop --uv
pytest tests/ -q
```

`maturin develop` is what produces `_core`. Nothing works before it.

### Rust side

```bash
cargo test -p webcortex-core --all-features
cargo clippy -p webcortex-core --all-targets -- -D warnings
cargo audit
```

Clippy warnings are errors in CI. A warning nobody fails on is a warning nobody
reads.

### The bridge (2.10)

How a Python route runs, since 2.10.0. Runtime (tokio) threads never attach
to the interpreter in steady state: `PythonBridge::submit` moves the request
into a pool's queue and awaits a oneshot (`dispatch.rs`). The pools
(`pool.rs`) are `threading.Thread(daemon=True)` objects whose target is a
Rust loop: wait detached, attach, run, take the next queued job without
detaching (up to 64 jobs or 0.5 ms). On the pool thread a sync handler is
bound (`bind.rs`, `coerce.rs`), called, encoded (`encode.rs`, `pyjson.rs`) and
completed; a typed handler that takes no `Request` gets no `Request` object.
Async handlers go to their event loop from a small feed pool; behaviours are
admitted on the runtime thread and run the Python `_behaviour_task`.

Rust takes the hot success path; every cold or error path calls the existing
Python function (`_deliver_exception`, `_unsendable`, `_refused`,
`_parse_json_body`, `_fallback`, `jsonable`, `schema._coerce` for an
annotation that did not resolve at boot). "Exact builtin fast path, otherwise
ask Python": Rust handles only cases whose equivalence is provable. Python
`_bridge` stays the facade, so the names tests and users import still work.

Rules for changing it:

- Equivalence is tested, not argued. `tests/oracles/bridge_2_9_1.py` is the
  frozen 2.9.1 bridge; `tests/test_bridge_differential.py` compares it with the
  current build on random and canned inputs (encode, JSON bodies, coercion,
  binding and dispatch). Run it with `WEBCORTEX_DIFF_EXAMPLES=100000` before a
  release that touches the bridge, under an RSS watchdog. Do not edit the
  oracle; a behaviour change is a deliberate, documented difference.
- Never write a Rust copy of an error message Python can produce: call the
  Python function (`HTTPError(422, …)`'s text is made in Python, once; the
  WC215 behaviour refusal is made by `Dispatcher` at boot).
- Locking (the new class of bug; `pool.rs` has them at the top): no Python
  and no blocking under the queue mutex; condvar waits only while detached;
  decide "start a thread" under the lock and start it after; set `closed`
  under the mutex, then notify all; never run Python inside a std `OnceLock`
  or mutex (use `PyOnceLock`); a worker that wakes while the interpreter is
  finalizing parks instead of re-attaching; a worker takes one job at a time,
  and only when free.
- New pyclasses must be `frozen` and `Sync` (the module is
  `gil_used = false`). Iterate with PyO3's safe iterators; take a snapshot
  (`PyDict_Items`, as CPython's own encoder does) when user code may run
  during the walk.
- `_core._runtime_attaches()` counts runtime-thread attaches by reason
  (`thread_start`, `cold`); `tests/test_bridge_native.py` checks it.
- Benchmarks follow `benchmarks/bridge/runab.py`'s protocol (release build,
  old and new in the same session, five interleaved rounds, both 3.13 and
  3.14t), or they are not quoted.

### Rules that CI enforces, so you may as well know them up front

- **Docs build with `--strict`.** Every page listed in `mkdocs.yml` nav must
  exist, and every internal link must resolve. Adding a nav entry without the
  file turns a warning into a build failure. Relative links out of `docs/` (e.g.
  `../examples/`) do not resolve on the published site — use absolute GitHub
  URLs.
- **The Python matrix is 3.12, 3.13, 3.14, 3.14t** on macOS (arm64), and the
  same without 3.13 on ubuntu (x86_64), testing a source build; wheels build
  for all four on Linux x86_64/aarch64, macOS x86_64/aarch64, and Windows x64.
  Change the interpreter lists together: a tested target that ships no wheel,
  or a shipped wheel nothing tests, is worse than either. Today the Linux
  aarch64, macOS x86_64 and Windows wheels are built but never run — a known
  gap, not a precedent.
- **PyO3 is used without `abi3`**, because the free-threaded builds expose a
  distinct ABI that cannot be combined with the stable-ABI feature. That is why
  there is one wheel per interpreter version rather than one abi3 wheel.
- **Linux aarch64 builds natively** on `ubuntu-24.04-arm` rather than
  cross-compiling: `ring`'s ARM assembly fails to cross-build with "ARM assembler
  must define `__ARM_ARCH`".
- **Intel macOS is cross-compiled** from the ARM runner, since GitHub retired the
  macos-13 Intel runners.
- **Releases publish via PyPI Trusted Publishing (OIDC)**, environment `pypi`.
  There is no API token to find, and none should be added.

### Things not to do

- Do not weaken `tests/test_pentest.py` or `tests/test_security.py` to make a
  build pass. They encode the security guarantees the README makes.
- Do not embed a credential anywhere in a manifest, an example, or a test
  fixture. Use `*_env` parameters that name a variable.
- Do not add a smoke check that only calls `webcortex.free_threaded()`. It
  reads `sys._is_gil_enabled`, so it says nothing about the native module.
  Through 2.9 it passed cleanly on a build whose `_core` could not load at
  all, which cost several hours; since 2.10 `import webcortex` itself needs
  `_core` (the bridge is native), and the explicit `from webcortex import
  _core` in `ci.yml` still reports the reason on one line.
- Do not make `json_schema_for` raise on unknown types (§9).
- Do not remove `max_steps` / `token_budget` bounds from behaviours (§7).
- Do not add a route kind that re-enters the dispatcher without passing
  `depth + 1` and the shared budget (§8a).
- Do not build in model prices (§6a), a third provider abstraction, an ORM, or
  a vector store. Memory search is substring on purpose.
- Do not let a session or approval store grow unbounded; both are capped and
  expire, and both are documented as ephemeral.
- Do not make the control plane's new endpoints (`/usage`, `/approvals`,
  `/models`) reachable without `webcortex:admin` once auth is configured.
- Do not select `FakeProvider` by anything other than
  `WEBCORTEX_FAKE_PROVIDER`; it is a test double and logs a warning when on.
- Do not put a prompt, a tool argument, a tool result or a header into a span
  (§8c); traces are exported to third-party collectors.
- Do not interpret request `options` per provider, and do not let one set a
  reserved field (§8c). That road ends at a universal LLM abstraction.
- Do not fingerprint the conversation in a cassette, add a model-graded eval
  check to the framework, or put evals in the manifest (§8c).
- Do not retry or queue trace exports without a bound; the exporter is lossy
  on purpose.

---

## 13. The fake provider and the scout

`WEBCORTEX_FAKE_PROVIDER=1` replaces every model call with `FakeProvider`
(`agent/provider.rs`), which answers from a tiny command language in the last
user message: `tool:<name> <json>`, `handoff:<agent>`, `json:<object>` (for a
forced tool), `context?` (echoes the system suffix), `options?` (answers with
the request options the call carries, provider's merged with agent's, as JSON),
anything else is echoed. `tool:final_answer <json>` is how a test makes an agent
with `output=` answer. A forced call with no `json:` in the last message answers
from the newest earlier user message that has one.
`fail:<message>` fails the call with that message, as a provider error.
After tool results it summarises them and stops. Input tokens scale with the
conversation, so compaction is observable. `tests/test_orchestration.py` is
built on it; extend the DSL rather than mocking around it.

`scout/scout.py` is a stdlib-only script that runs a local Ollama model over
recent commits and a rotating focus area and appends structured suggestions to
`scout/suggestions.md` (git-ignored). `scout/README.md` explains the loop:
the scout proposes, a human or a coding agent decides. It is not part of the
package and must not be imported by it.

