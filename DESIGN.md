# WebCortex — design and feasibility

This document is the honest version. It states the bet, reports what has been
measured rather than hoped for, and grades every remaining piece by risk. Where
something is hard, it says so; where something should *not* be built, it says
that too.

---

## 1. The bet

Django's execution model assumes the client is a browser and the server is a
single interpreted process. Both assumptions are now shaky. The client is
increasingly a model, and CPython since 3.13 can run without a GIL.

WebCortex's bet is one sentence:

> **Most of a web API is declarative, and declarative things can be executed by
> Rust and read by agents.**

Two consequences follow, and they are the entire architecture.

**Consequence A — the boundary moves.** Existing Rust-accelerated Python servers
(Granian, Robyn, Socketify) put Rust at the socket and call Python once per
request. The handler is still interpreted, so the ceiling is Python's. WebCortex
instead treats Python as a *build-time* declaration language that emits a
manifest; Rust compiles that manifest into a router and a set of executable ops.
A route that is a query, a proxy, a static response, or an agent invocation is
executed entirely in Rust and never enters the interpreter at request time.

**Consequence B — the tool surface is not a separate artifact.** Every framework
bolting MCP onto an existing app maintains two descriptions of the same
endpoint: the route, and the tool. They drift. In WebCortex the route *is* the tool.
`tools/list` is a projection of the route table, and a tool call re-enters the
same dispatcher an HTTP request would, in-process.

**Consequence C — control flow belongs in code, not in a prompt.** A prompt-based
"skill" asks a model to follow a procedure; when it deviates, nothing notices.
A **Behaviour** is Python whose loops and branches always execute, with model
calls only at the leaves. The structure is deterministic and the steps are
probabilistic, which is the opposite of the usual arrangement and the reason a
behaviour can be given a budget, a scope set, and an audit trail that mean
something.

**Consequence D — composition is a property of the runtime, not of the prompt.**
Once every agent, behaviour and flow is a route, a supervisor is a tool list,
a handoff is a tool the runtime interprets, and a pipeline is data. What makes
that safe rather than merely convenient is that the runtime carries three
things through every in-process call: the delegated principal (authority only
shrinks), the nesting depth (cycles are bounded), and a shared token budget
(the tree spends against one ceiling). None of those can be forgotten by a
prompt or a generated file, because none of them live there.

**Consequence E — the application should describe itself to the model writing
it.** A framework built to be authored with a model should be small enough to
hold in a prompt. The context pack is the manifest rendered for that purpose;
`webcortex evolve` is the loop that uses it. The framework's own review loop
(`scout/`) is the same idea applied to the repository.

Everything else in this document is downstream of those five ideas.

---

## 2. What exists and has been measured

Working today, with **491 Rust tests and 2,690 Python tests** passing and clippy
clean (as of 2.11.0):

**Runtime**
- Manifest IR, boot-time validation, method-partitioned radix router
- Native ops: `Static`, `Query` (SQLite via sqlx), `Proxy`, `Page` (minijinja),
  `Files`
- Python bridge over PyO3 onto a free-threaded interpreter worker pool. Since
  2.10 the runtime queues a request without touching the interpreter, and
  binding, coercion, request parsing and response encoding run in Rust on the
  pool thread (measured below)
- Graceful shutdown with connection draining; per-request timeouts

**Security**
- Principals from API keys (SHA-256, constant-time) and JWT (HS/RS, expiry
  enforced); scope enforcement on one code path shared by HTTP, MCP, and agents
- Per-principal token-bucket rate limiting, sharded to avoid a contention point
  under exactly the load that motivates it
- CORS with boot-time rejection of `*`-with-credentials; security headers
- Static server hardened against traversal, symlink escape, and dotfile leaks

**Agents and Behaviours**
- Tool loop with two providers — Anthropic Messages, and OpenAI Chat
  Completions for Ollama, vLLM, LM Studio, OpenAI, Groq, OpenRouter — chosen by
  model-name prefix through a registry with aliases (`default`, `fast`, …)
- Scope delegation by intersection; approval gates that suspend a run and
  **resume** it after a human decides, including the rest of the interrupted
  turn; step budgets per run and a token budget **shared by the request tree**
- Handoffs between agents; every agent, behaviour and flow is a tool, so
  supervisors are a tool list; multi-turn sessions keyed by principal
- Context bounding: tool results capped before the model sees them, and
  conversation compaction against the measured input size
- Context providers (constant / SQL / Python) and a per-principal memory as
  four Rust-executed tools
- Flows — pipeline, parallel, route — executed in Rust
- Behaviours: Python control flow bridged back into the runtime, exposed as
  tools, composable, with the same budgets, scopes, gates, and audit; `gather`
  and `ask_many` run leaves concurrently
- Prompt caching on Anthropic; a spend ledger by caller and model
- Audit trail including refused calls, handoffs, compactions and decisions
- A deterministic fake provider so the whole stack is tested end to end over
  HTTP with no key
- Structured agent output: an output schema checked by the runtime, with
  bounded correction (2.8)
- Request options: a per-agent and per-provider pass-through into the request
  body, uninterpreted (2.8)
- Run traces: a span tree per request tree, joined to a caller's `traceparent`,
  exported as OTLP/HTTP JSON (2.8)
- Evals that replay recorded model responses against the real tools, with
  cassettes that go stale when the agent they were recorded for changes (2.8)

**Developer surface**
- OpenAPI 3.1, MCP (2026-07-28 and the `initialize` handshake of 2025-11-25 and
  older; Streamable HTTP with SSE progress, and stdio; tools, resources, templates,
  prompts, pagination, progress, cancellation), an agent CLI per app
  (`app.cli()`), TypeScript client generation
- `webcortex` CLI: `new`, `dev`, `run`, `check`, `security`, `openapi`, `tools`,
  `typegen`, `sql`, `keygen`, `context`, `evolve`, `doctor`, `status`,
  `explain`, `trace`, `eval`
- The context pack and `webcortex evolve`; the scout


### Measured numbers

Apples-to-apples, M-series arm64, CPython 3.14.4, **the same free-threaded
client driving both servers** so the load generator is not a confound. Zero
failed requests in every run.

| Route kind | free-threaded server | GIL server |
|---|---:|---:|
| `Static` (Rust) | 29,170 req/s | 33,429 req/s |
| `Query` (Rust + SQLite) | 25,315 req/s | 26,124 req/s |
| Python handler (bridge) | 15,215 req/s | 19,019 req/s |

CPU-bound Python handler, scaling with concurrency:

| Concurrency | free-threaded | GIL |
|---|---:|---:|
| 1 | 1.00x | 1.00x |
| 2 | 2.23x | 1.45x |
| 4 | 3.55x | 1.42x |
| 8 | **4.82x** | **1.38x** |

**Read these carefully.**

- The **CPU-scaling table is the real result.** Free-threading delivers genuine
  parallelism for Python handlers — 4.82x at concurrency 8, against a GIL build
  that plateaus at ~1.4x and then degrades. This is the finding that justifies
  the architecture, and it is not achievable on any pre-3.13 runtime.
- The **throughput table is not yet a meaningful comparison.** Both builds land
  at 25–33k req/s for I/O-shaped routes, and the GIL build is nominally *higher*
  on some rows. That is a strong hint the ~30k ceiling belongs to the stdlib
  load generator, not to either server. The native-versus-Python ratio this
  section used to quote ("roughly 1.7–2x") is superseded by the bridge
  measurements below. The absolute ceiling is unmeasured, and claiming a number
  against Django or FastAPI would require `wrk`/`oha` and a tuned host. That
  benchmark is owed before any performance marketing.
- Free-threading costs single-thread speed (the well-known ~5–10% CPython
  penalty, visible in the concurrency-1 rows). It wins only when you are
  actually concurrent — which a server is.

### The bridge, measured (2.10.0)

The protocol in `benchmarks/bridge/runab.py`: release builds (fat LTO), `ab -k
-n 20000` at concurrency 32 and 1, the ten routes of `benchapp.py`, five rounds
with the published 2.9.1 wheel and the 2.10.0 build interleaved in the same
session, medians, server logs to `/dev/null`. 10-core arm64 Mac, CPython
3.13.13 and 3.14.4t. Zero failed requests. Requests per second:

| Route | 3.13, c=32: 2.9.1 → 2.10.0 | 3.14t, c=32: 2.9.1 → 2.10.0 | 3.13, c=1: 2.9.1 → 2.10.0 |
|---|---:|---:|---:|
| native (static) | 170,920 → 173,570 | 160,862 → 161,560 | 38,250 → 37,740 |
| Python, small dict | 49,451 → 156,539 | 17,738 → 148,532 | 23,988 → 28,840 |
| Python, takes `Request` | 49,666 → 155,767 | 10,100 → 144,119 | 24,043 → 28,931 |
| Python, `async def` | 43,549 → 74,804 | 7,050 → 83,602 | 13,045 → 13,712 |
| Python, 6 typed params | 36,894 → 139,799 | 7,176 → 135,811 | 19,312 → 27,179 |
| Python, JSON body → 4 params | 37,025 → 155,806 | 6,603 → 139,330 | 18,939 → 27,375 |
| Python, `req.json()` | 45,798 → 117,148 | 6,708 → 141,113 | 21,544 → 27,260 |
| Python, returns a dataclass | 40,605 → 148,245 | 6,323 → 111,161 | 21,138 → 27,900 |
| Python, same data as a dict | 48,416 → 151,773 | 6,323 → 141,402 | 23,613 → 28,920 |
| Python, list of 100 dicts | 13,129 → 25,230 | 6,016 → 26,208 | 10,906 → 14,662 |

What this supports, and no more:

- **Small synchronous Python routes now run within 1.1–1.5x of a native
  route** at concurrency 32, on both builds (2.9.1, measured in the same
  session: 3.5–4.6x on 3.13), and within 1.3–1.4x at concurrency 1 (2.9.1:
  1.6–2.0x). `ab` is single-threaded, so the native figure at concurrency 32 is
  bound by the client: the true ratio is at least the one quoted, and the
  Python routes are now close to that client limit too.
- **Free-threaded 3.14t is no longer 7x slower than the GIL build** for Python
  routes: 6–18k req/s became 111–149k.
- `async def` routes gain less (1.7x on 3.13 at concurrency 32; c=1 latency
  76.7 → 72.9 µs), because the event-loop wake dominates; payload-heavy routes
  (100 dicts) gain about 2x, because building and encoding the payload is
  real work.
- **Python load no longer stalls native routes on a GIL build.** With `/py/big`
  loaded at concurrency 32, a native route kept 82% of its throughput (2.9.1:
  14%), because runtime threads no longer wait for the interpreter. On 3.14t it
  kept 57% (2.9.1: 7%): there the Python threads really run in parallel and
  take CPU from everything else on the box (71% with two workers instead of
  ten), which is sharing, not a stall.

---

## 3. Feasibility, by component

Graded by risk of *not working well*, not by effort.

### Tier 1 — Solved or straightforward

| Component | Risk | Notes |
|---|---|---|
| Rust HTTP core (hyper/tokio) | **Very low** | Done. Well-trodden. |
| Radix routing | **Very low** | Done, via `matchit`. |
| PyO3 bridge | **Low** | Done. The `Completer` handoff is the one subtle part and it is tested. |
| OpenAPI generation | **Very low** | Done. Derived, not authored. |
| MCP server | **Low** | Done. The protocol is small and stable. |
| Static/Proxy ops | **Low** | Done. |

### Tier 2 — Real engineering, known shape

| Component | Risk | The actual difficulty |
|---|---|---|
| ~~Auth / scopes~~ | **Done** | Shipped in v0.2. Credential ingestion, principals, per-caller MCP scoping, and scope delegation for agents. |
| ~~TypeScript generation~~ | **Done** | Shipped in v0.2. |
| ~~Templating~~ | **Done** | Shipped in v0.2 via minijinja, executed in Rust. |
| **Postgres support** | Low–Medium | sqlx makes the driver easy. The work is that `Query` assumes `?` placeholders and SQLite's `RETURNING` semantics. Needs a small dialect layer. |
| **Migrations** | Medium | Deliberately *not* auto-applied (see §5). A real versioned migration tool is a week of careful work, and it must produce reviewable SQL. |
| **SSE / WebSocket streaming** | Medium | Required for agent token streaming. The response body is `Bytes`; it needs to become a stream, which touches every op signature. The single most invasive item remaining — better done soon than late. |
| **Session auth for pages** | Low–Medium | Server-rendered apps want cookies and CSRF, not just bearer tokens. The principal abstraction already accommodates it; the cookie/CSRF machinery does not exist yet. |

### Tier 3 — The genuinely hard parts

| Component | Risk | The honest assessment |
|---|---|---|
| **Agent runtime in Rust** | **Shipped; medium ongoing risk** | The loop, handoffs, compaction and approval resume are done and tested. The remaining risk is provider drift: two wire formats are implemented properly and a third is refused on principle. Non-streaming keeps cancellation simple — a request timeout bounds a hung provider — and is why token streaming is still deferred. |
| **Orchestration (flows, shared budget)** | **Shipped, low ongoing risk** | Flows are data executed by the same dispatcher; the shared budget is an `Arc` on the request. The one genuinely subtle part — resuming a run mid-turn after an approval — is covered by tests for the approve and deny paths. |
| **Compaction** | **Shipped, medium ongoing risk** | Correctness depends on cutting where the provider allows (an assistant turn, so tool pairs stay intact) and on the summariser preserving what later steps need. The first is enforced; the second is a prompt, and prompts are the probabilistic part. Mitigation: `keep_recent` keeps the tail verbatim, and every compaction is a visible step. |
| **Behaviour runtime** | **Shipped, low ongoing risk** | The bridge is `Handle::block_on` from Python worker threads, which are deliberately not tokio contexts. The design constraint that keeps it sound: behaviours run on the thread pool, never on a shared event loop, because `ctx.call` blocks. Budgets, scope checks, and approval gates all sit on the Rust side of the boundary rather than being enforced in Python, so a behaviour cannot talk its way past them. |
| **Durable / resumable agent runs** | **High** | This is what separates a demo from production: checkpointing each step so a run survives a deploy. It is essentially building a small workflow engine, and getting exactly-once tool execution right is genuinely hard. v2 resumes a run *within* a process (approvals, sessions) and says plainly that neither survives a restart. **Recommendation: still do not build the durable version until there is a real design for exactly-once tool execution.** |
| **Local models** | **Shipped as routing, not hosting** | `ollama/<model>` and any OpenAI-compatible endpoint work today with no key. *Embedding* inference in the server process, with GPU memory management and continuous batching, is a different project — that is what vLLM is. **Supervise or route to a sidecar; never embed.** Process supervision of the sidecar itself is not built and probably should not be: `ollama serve` and systemd already do it. |
| **Own ORM** | **High** | See §5. |

---

## 4. Why free-threaded Python is the enabling condition

Worth stating plainly, because it is the reason this is buildable now:

- On a GIL build, N Python worker threads give you concurrency for I/O and
  nothing for CPU. Measured above: 1.38x at concurrency 8.
- On a free-threaded build, they give real parallelism. Measured: 4.82x.
- PyO3 0.29 supports it directly (`#[pymodule(gil_used = false)]`).

The cost is ecosystem maturity: any C extension without free-threading support
will either fail to import or silently re-enable the GIL. Pure-Python and
Rust-backed packages are fine; the long tail of older C extensions is not.

**Mitigation, and it matters:** WebCortex runs correctly on a GIL build. The
dispatcher checks `sys._is_gil_enabled()`, sizes its pools accordingly, and
prints which mode it is in at startup. Free-threading is the fast path, not a
hard requirement — so adoption is never blocked on a dependency.

---

## 5. What WebCortex should deliberately not build

Scope discipline is the difference between this shipping and this becoming
another abandoned framework.

**Do not build an ORM.** This is the single biggest trap. SQLAlchemy is
twenty years of accumulated correctness around identity maps, lazy loading, and
transaction boundaries. Competing with it is a multi-year project that is
orthogonal to everything interesting here. WebCortex's `Query` op is deliberately
*not* an ORM — it is a way to bind a route to SQL so Rust can execute it. When a
developer needs real object mapping, they should use SQLAlchemy inside a Python
handler. The framework's value is the routing, tool, and agent layer.

**Do not auto-migrate.** `resource(create_table=True)` emits
`CREATE TABLE IF NOT EXISTS` and nothing more. Silently issuing `ALTER TABLE`
because a Python dict changed is how frameworks destroy production data.
Migrations must be versioned, reviewable, and explicit.

**Do not build a universal LLM abstraction.** Every provider's streaming
tool-call format differs and changes underneath you. One provider done properly
beats five done leakily.

**Do not embed inference.** Route to a sidecar. See Tier 3.

**Do not build in model prices.** They change monthly; a stale number is worse
than none. `app.pricing` is the operator's statement, and the ledger reports
`null` rather than zero for anything unpriced.

**Do not build a vector store.** `app.memory` is substring search over a
table, on purpose. Semantic retrieval belongs in a Python handler over the
embedding store the operator already runs.

**Do not build an OAuth authorization server, or MCP sampling.** MCP clients
authenticate with the app's own API keys or bearer JWTs; an authorization server
is someone else's product. Sampling would be a second model path beside the
agent runtime, and elicitation would move the human check to the client the
approval gate exists to constrain.

**Do not build a sandbox.** The tool-server guard (`webcortex.guard`, shared with Jongo) makes
the safe path the easy one: declared origins, roots and programs, helpers that refuse everything
else, and a strict mode that watches a tool call through Python's audit hooks. Python cannot
sandbox itself, so strict mode is a tripwire, not a sandbox: `ctypes`, a C extension or a child
process can step around it, and the docs say so. Isolation belongs to the operating system (a
container, a dedicated user, the platform's sandbox), and WebCortex says how to run under one
rather than pretending to be one.

**Do not build a third provider abstraction.** Two wire formats cover
Anthropic and everything OpenAI-compatible, which is everything that matters
locally. A universal layer would hide exactly the differences (tool-choice
forcing, cache semantics, usage fields) that the token economy depends on.

---

## 6. Roadmap

Ordered by what unblocks the most.

**v0.2 — shipped**
1. ✅ Credential ingestion, principals, per-caller MCP scoping
2. ✅ Graceful shutdown, request timeouts, request IDs, rate limiting, CORS,
   security headers
3. ✅ Agent runtime with delegation, approval gates, budgets, audit
4. ✅ Server-rendered pages, static files, TypeScript generation, scaffolding

**v0.3 — shipped**
✅ Behaviours: programmable procedures with deterministic control flow,
   composable, budget-capped, and exposed as tools.

**v2.0 — shipped: the orchestration generation**
✅ Agents as tools, handoffs, flows (pipeline / parallel / route), sessions,
   approvals that resume mid-turn, a shared budget across the request tree,
   tool-result bounding and compaction, context providers, memory, a second
   wire format (OpenAI-compatible, which is how local models arrive), prompt
   caching, the spend ledger, `gather` / `ask_many`, the context pack and
   `evolve`, an offline end-to-end suite, and the scout.

**v2.1 — the streaming release**
5. SSE step events on agent and flow routes, then token deltas. The response
   body has to become a stream; that touches every op signature and is the
   most invasive change left, so it goes first.
6. Postgres dialect for `Query`, memory and context providers.
7. Session cookies + CSRF, so the page layer is usable for public apps.

**v2.2 — operational depth**
8. Trusted-proxy configuration for the rate limiter.
9. `webcortex.toml` for environment/deploy configuration.
10. A real load benchmark against Django and FastAPI (see §2).
11. Ledger export (OpenTelemetry metrics) so spend leaves the process.

**v2.2 — shipped: perception and physical tools**
✅ Images in and out of agent runs: `webcortex.Image`, an `$image` marker
   lifted out of tool results before bounding, both wire formats, MCP image
   content, and `max_images` pruning, because frames are the most expensive
   context there is. Still no embedded inference: pixels go to the model.
✅ `actuator=True` and an emergency stop checked in `App::dispatch`, so no path
   (HTTP, agent, behaviour, flow, MCP, a late approval) gets around it;
   `start_halted` so a restart does not re-arm hardware; a robotics starter.
   Streaming (item 5) moves behind this. A camera agent needed a frame more
   than it needed token deltas.

**v2.3 — shipped: the device hub**
✅ Cameras and sensors as declared devices: ring buffers, sniffing, per-device
   ingest limits and broadcast fan-out in Rust, so no Python runs per frame.
   Push over WebSocket or HTTP, or pull an IP camera's snapshot URL.
✅ WebSockets, for device ingest, subscriber streams, and agent runs that
   stream their steps. That delivers half of item 5 (step events); token
   deltas are still to come.
✅ Watchers: newest frame → agent → insight → subscribers and webhooks, skipped
   when nothing changed and capped per hour. Still no embedded inference:
   detection that has to run on every frame belongs in a sidecar that pushes
   its results as telemetry.

**v2.5 — shipped: diagnostics**
✅ A stable error code and a hint on every failure that reaches a user — HTTP
   bodies (added beside the 2.4 fields), agent runs and their steps, MCP tool
   errors, the CLI — from one table in the Rust core that Python reads, with
   tests that fail on a code used anywhere but not catalogued.
✅ `GET /_webcortex/status` and the `webcortex_status` MCP tool: per-route
   counters and latency, recent failures by code and request id, runs in flight
   and recent with tokens and cost, budgets, e-stop, devices. Lock-free on the
   success path; the measured cost is in `benchmarks/diagnostics/RESULTS.md`.
✅ `webcortex doctor`, which resolves models through the runtime's own registry
   so it reports the error a run would fail with.
   The design rule behind it: a framework meant to be extended by coding agents
   has to be *debuggable* by them, which means failures they can branch on
   (codes), recover from (hints) and look up afterwards (the live view) — not
   prose and a log file.

**v2.8 — shipped: evidence**
✅ Structured output. An agent declared with an output schema answers through a
   `final_answer` tool and the runtime validates what it sent, corrects it at
   most twice, and fails the run with a code otherwise. The check is in the
   core because a provider only *asks* a model to follow a tool's schema. The
   validator is a deliberate subset of JSON Schema: no `pattern` (that would
   be a regex engine in the core for one keyword), no `$ref`.
✅ Request options: `options=` on an agent, a behaviour or a provider becomes
   top-level fields of the request body, uninterpreted. This is how §5's "no
   universal LLM abstraction" stays true while a local thinking model's
   switches, a sampling seed or a provider's newest field stay reachable: the
   framework carries the field and knows nothing about it. Six fields the tool
   loop owns are reserved.
✅ Traces. Every model-backed run is a span tree that follows the request tree
   through agents, tools, flows and behaviours, by explicit context rather
   than a task-local (a behaviour re-enters the runtime from a Python thread).
   Kept in memory, served by the control plane and MCP, exported as OTLP/HTTP
   JSON with the app's existing HTTP client and no OpenTelemetry SDK. That is
   most of item 11: token counts leave the process on spans. Ledger *metrics*
   export is still open. Spans carry no content, which is what makes them
   safe to send to someone else's collector.
✅ Evals with cassettes. The model is the probabilistic half of an agent app;
   the tools, scopes, handoffs, budgets and flows are the deterministic half,
   and that half deserves tests that cost nothing to run. A cassette replays
   the model's responses per agent and refuses when the agent's prompt, model,
   tools or options no longer match the recording, so a prompt change cannot
   pass on old answers. Deliberately no model-graded checks: a grader is
   another probabilistic step, and belongs in the application.
   This is *replay of recorded responses within a test*, not the durable runs
   of item 12: nothing here survives a restart or resumes a run.

   What 2.8 did not do: item 5's token deltas (SSE) are still deferred, for
   the reason given in Tier 2 — the response body is still `Bytes`.

**v2.9 — shipped: hardening**
✅ A stress test of 2.8.0, planned up front and run by several agents in
   parallel (authorization and agent authority, injection and denial of
   service, concurrency, the 2.8 evidence features, the upgrade, and newcomers
   following the docs), confirmed 60 defects; with 10 already known, all are
   fixed or documented. See `SECURITY.md` ("Review — 2.9.0").
✅ The output validator now follows local `#/$defs/...` references, so a
   recursive output type is checked at every depth, and a malformed schema is
   a boot error rather than silently ignored.
✅ Behaviours run on a pool of their own with a cap, and every blocking call
   from a behaviour has a deadline (see §7).
✅ 2.9.1: machine-driven testing of 2.9.0 (fuzzing, a differential test of the
   validator, property and mutation tests) found the validator exponential on
   recursive unions and path parameters decoded twice. Checking is now
   polynomial with a step budget, off the async workers; see `SECURITY.md`
   ("Review — 2.9.1").
✅ 2.10: swarm shapes. Three more flow kinds (`map`, `vote`, `refine`) and
   `app.swarm` for peers, all under the existing guarantees: one shared
   budget, delegated authority, no approval gate inside a flow. Deliberately
   not durable and not distributed (see 12 below).

**v2.11 — shipped: agent surfaces**
✅ One definition, three surfaces: a route, agent, behaviour or flow with
   `tool=True` is an HTTP endpoint, an MCP tool and an agent CLI command, all
   through one choke point (`surface.rs`): the approval gate, scopes, the
   in-process actuator rule, per-op timeouts, output validation and the audit
   record live there once. MCP 2026-07-28 and the older handshake on one
   endpoint, over HTTP and stdio; `webcortex:mcp` reaches it without admin;
   `webcortex mcp install` for four clients; `app.cli()` with a contract shared
   with Jongo; `mcp` and `cli` starters.

**Later, if warranted**
11. An OAuth resource-server mode for hosted, multi-user MCP connectors
    (RFC 9728 metadata, audience binding), as its own release.
12. Durable agent runs — only with a real design for exactly-once tool
    execution. Sessions and approvals stay in memory until then, and say so.

---

## 7. What the security review changed

An adversarial review (see [`SECURITY.md`](SECURITY.md)) found six issues. Two
are worth pulling into the design record because they were *design* faults, not
slips:

**Budgets did not compose.** A behaviour's `max_steps` bounded that behaviour,
but each nested invocation received a fresh budget — so recursion was unbounded
even though every individual frame was capped. The lesson generalises: a
per-invocation limit is not a per-request limit, and anything that can re-enter
the dispatcher needs a counter that travels *with the request* rather than with
the frame. `WebCortexRequest.depth` is that counter.

**A panic was indistinguishable from a network fault.** A dependency panicking
in the auth path severed the connection with no status line. The framework had
no boundary, so the symptom was "connection closed" — one of the hardest
failures to diagnose. The request path now catches unwinds. This is why
`panic = "abort"` was rejected in v0.1: an aborting process would have made the
same bug a crash loop instead of a contained 500.

**A tool name is not a route (2.4.1).** An in-process tool call was dispatched
by rebuilding a path from its arguments and routing it again, while approval had
been decided on the tool's name. The two could disagree — an argument equal to a
sibling's static segment landed on the sibling — so a gate held only as long as
nothing sent an awkward value. The call now carries its route id and dispatch
refuses a path that routes elsewhere: a decision made about one identity must be
enforced against the same identity, not a re-derivation of it.

**A gate checked at the doors is not a gate (2.9.0).** Approval was checked by
tool name at each entry point (the agent loop, MCP, behaviours), and a flow ran
its steps through the dispatcher, which never looked. Wrapping a gated tool in a
flow walked it past every door. A flow cannot wait for a human, so the fix
refuses such a flow at boot and checks again where the step runs: a rule about
an action belongs where the action happens, and a configuration that cannot
honour it should not start.

**A blocking wait needs a deadline (2.9.0).** Behaviours and sync handlers
shared one pool, and a behaviour's `ctx.call` blocked on a pool thread with no
bound, so a handful of anonymous requests could hold every thread waiting for
another. Two independent fixes, either of which prevents the wedge: behaviours
have their own capped pool that refuses rather than queues, and every wait from
a behaviour ends at the run's deadline or when its caller goes away.

### The tool-server review (2.11)

Building a standalone server against a fake API with each framework, the way a hurried developer
writes one, found that the tool surface was a side door of a web app: nothing supplied an HTTP
client, a path guard or a secret loader, so the naive tools read files outside their folder, ran
`; echo` through a shell and followed a redirect to another host with the bearer token. The
framework's own `--url` mode leaked the token the same way; `mcp serve --http` silently served
stdio; HTTP had no Host check, so a page that rebinds its name to 127.0.0.1 could call the tools;
every tool was also a public route; and a 50 MB result went out as one line.

What changed in the design, not just the code: the dangerous parts moved into the framework
(`guard/_core.py`, the same bytes in Jongo and WebCortex, pinned by hash, with shared vectors),
capabilities became declarations the manifest publishes and the helpers enforce, environment
variables and flags may only tighten (never loosen) the policy, results are cleaned in one place
in Rust on every surface, a tool server serves MCP and nothing else, and every install entry is
pinned and names secrets without holding them. The residual risks are written down: a model can
still be talked into misusing what a server does declare, and only the operating system can
contain a malicious dependency.

## 8. The honest summary

The novel, defensible idea here is **"declared once, executed by Rust, callable
by agents"** — and it is demonstrated working end to end today, not sketched.
The free-threading result (4.82x vs 1.38x) is real and measured, and it is the
technical justification for the whole approach. v2 adds the second idea:
**composition belongs to the runtime.** A supervisor, a handoff, a pipeline
and a budget are things the dispatcher carries, not things a prompt promises.

The performance story against Django/FastAPI is **not yet proven** — the current
benchmark is client-limited and a proper one is owed.

The security model is now real rather than structural: scope enforcement runs on
one code path shared by HTTP, MCP, and agents, and agent authority is a subset of
its caller's *by construction*. Three genuine holes were found and fixed by
tests while building v0.2 — MCP substituting route scopes for caller scopes,
`resource()` leaving writes public while claiming otherwise, and `expose_at`
creating an unauthenticated agent endpoint. That is the argument for the test
suite, not for the absence of remaining bugs.

**Known unfinished edges**, stated plainly: neither provider is exercised
against a live API in CI, so the agent loop is tested against a scripted
provider in Rust and a deterministic fake over HTTP rather than the real
thing; sessions and suspended approvals live in memory and do not survive a
restart; responses are returned whole, with no token streaming; there is no
CSRF or cookie-session support, so the page layer suits internal tools more
than public authenticated apps; compaction quality depends on a summarisation
prompt, which is the probabilistic part of an otherwise deterministic loop;
and a Behaviour holds a worker thread for its whole run, which is fine for
procedures measured in seconds and wrong for ones measured in hours.
As of 2.8: traces are held in memory and lost on restart; the trace exporter
is tested against a local endpoint that records what it receives, not against
a real collector, and speaks OTLP's JSON encoding only; the cost of tracing a
run has not been benchmarked; a cassette replays responses in recorded order
per agent, so two differently-named agents racing each other are matched by
name rather than by time; and the output-schema validator ignores `pattern`,
`format`, `patternProperties` and any `$ref` that does not point into the
root's `$defs`.


The largest genuine risk is still not technical, it is scope. A framework that
also tries to be an ORM, a migration tool, a workflow engine, and an inference
server will ship none of them. The pieces marked "do not build" in §5 are the
ones most likely to sink this if they creep back in.
