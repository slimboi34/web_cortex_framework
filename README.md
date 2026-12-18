# WebCortex

```bash
pip install web-cortex-framework
```

> Installs as **`web-cortex-framework`**, imports as **`webcortex`** — the same
> split as `djangorestframework` → `import rest_framework`.
>
> **Python 3.12, 3.13 and 3.14**, including the free-threaded build (`3.14t`),
> which is the fast path for Python-backed routes.

**📖 [Documentation](https://slimboi34.github.io/web_cortex_framework/)** ·
[Tutorial](https://slimboi34.github.io/web_cortex_framework/tutorial/) ·
[Orchestration](https://slimboi34.github.io/web_cortex_framework/orchestration/) ·
[Swarms](https://slimboi34.github.io/web_cortex_framework/swarms/) ·
[Token economy](https://slimboi34.github.io/web_cortex_framework/models/) ·
[Security](https://slimboi34.github.io/web_cortex_framework/security/)

A Python web framework with a Rust core, built on one idea:

> **If you declared it, Rust can run it — and an agent can call it.**

Django and Rails were designed when the only client was a browser and the only
author was a person. Today the client is just as likely to be a model, and so
is the author. WebCortex treats both as the primary case: every declaration is
simultaneously a REST route, an OpenAPI operation and an MCP tool; agents,
behaviours and flows are first-class and compose; and the whole application
can describe itself to the model that is writing it.

```python
# api.py
from webcortex import WebCortex

app = WebCortex("bookstore", database="sqlite://./app.db")

app.api_key("WEBCORTEX_API_KEY", id="service", scopes=["read", "write"])
app.rate_limit(per_second=50)
app.anonymous_scopes("read")

app.resource(
    "books",
    fields={"id": int, "title": str, "author": str, "year": int},
    tools=True,
    read_scopes=["read"],
    write_scopes=["write"],
)

@app.get("/books/{id}/blurb", tool=True, scopes=["read"])
def blurb(id: int) -> str:
    """One-line pitch for a book."""
    return f"Book {id} — highly recommended."
```

```
$ webcortex dev
```

You now have a REST API, an OpenAPI 3.1 document, **a live MCP server exposing
all six endpoints as tools**, authentication, rate limiting, and security
headers. No second file, no schema written twice, no drift.

Twenty more lines make it a multi-agent system:

```python
app.models(default="claude-opus-5-5", fast="ollama/qwen3.5:9b")   # tiers, not models

app.context("policy", data={"max_discount": 0.2})              # what agents know at step one
notes = app.memory("notes", scopes=["read"])                     # a durable, per-user scratchpad

app.agent("librarian", description="Finds and pitches books.",
          tools=["list_books", "get_books_by_id_blurb"], context=["policy"],
          memory="notes", scopes=["read"], token_budget=60_000)

app.agent("front_desk", handoffs=["librarian"], scopes=["read"],
          context_window=40_000, token_budget=60_000,
          expose_at="/ask")                                     # hands off; compacts

app.flow("pitch_all", parallel=["librarian", "librarian"],
         token_budget=120_000)                                  # orchestration as data

# anonymous_scopes("read") above means anyone, with no key, may start /ask,
# /agents/librarian and /flows/pitch-all: the token budgets and the rate limit
# are what bound that. Use expose_scopes=["write"] to keep a run for key holders.
```

Every one of those is a route, a tool, and an MCP entry. The front desk hands
a conversation to the librarian; the librarian remembers what it learned about
the caller; the whole run, handoff included, is bounded by one budget; and
`webcortex context` prints the lot in a form a coding model can extend.

---

## Tool servers: MCP servers and CLIs for other systems

A package that wraps another system (an HTTP API, a folder, a local program) and is its own
command: an MCP server any harness can launch, and the same tools from a shell for agents without
MCP. The framework supplies the dangerous parts; the developer declares what the tools may reach.

```python
# src/acme_tools/server.py
from webcortex import ToolServer

app = ToolServer("acme", instructions="Acme tracker tools.")
token = app.secret("ACME_API_TOKEN")                      # never printed; scrubbed from every output
acme = app.upstream("acme", "https://api.acme.com/v1", bearer=token)   # this origin only
data = app.files("data", "~/acme-data")                   # read-only; no .., no links


@app.tool(read_only=True, open_world=True)
def get_issue(issue_id: int) -> dict:
    """One issue by id."""
    return acme.get("/issues/{id}", id=issue_id).json()


@app.tool(read_only=True)
def read_note(name: str) -> str:
    """Read a note from the data folder."""
    return data.read_text(name)


main = app.main                                           # [project.scripts] acme = "acme_tools.server:main"
```

```console
$ uvx --from acme-tools==1.2.0 acme mcp serve           # stdio, what an MCP client launches
$ acme get_issue --issue-id 7                           # the same tool from a shell
$ acme mcp install --client claude-code,vscode --write  # pinned, secret-free entries
$ acme mcp serve --http --token-env ACME_MCP_TOKEN      # MCP only, a token, the Host check
$ acme doctor && webcortex check src/acme_tools/server.py
```

Through its helpers that file can reach only `api.acme.com` and read only under `~/acme-data`;
the token is masked in every result, error and log line it would appear in (its common encodings
too); a call that runs past its timeout is answered (Python code cannot be stopped, so the answer
says it may still be running and the body keeps its slot); a result over 1 MiB is refused. Results
from the API are marked untrusted and stripped of invisible characters; every call can be written
to a JSONL audit log. Strict mode catches the common ways around the helpers (a connection, a
program, a write it did not declare), but it is a tripwire, not a sandbox: run code you do not
trust in a container.
`webcortex new acme -t tool-server` starts one. [Tool servers](docs/tool-servers.md).

---

## Start here

```bash
uv venv --python 3.13 && source .venv/bin/activate   # puts `webcortex` on PATH
uv pip install web-cortex-framework

webcortex new myapp                # --template api | fullstack | agent | behaviour | orchestration | swarm | robotics | hub | mcp | cli | tool-server
cd myapp
export WEBCORTEX_API_KEY=$(webcortex keygen)
webcortex doctor                   # anything else to set first: other keys, model provider keys
webcortex dev
```

## Why a Rust core, specifically

Most Rust-accelerated Python servers put Rust at the socket and call Python for
every request. You get faster parsing; your handler is still interpreted.

WebCortex puts the boundary somewhere more useful. **Python is a declaration
language that compiles to a plan the Rust runtime executes.** A route whose work
is expressible as data — a query, a proxy, a rendered page, a static file, an
agent invocation, a flow — runs entirely in Rust and *never enters the
interpreter at request time*. In practice that is most of a CRUD API and all of
an orchestration.

```
$ webcortex dev                # the boot banner
  19 routes, 17 served without touching Python
```

When a route genuinely needs Python, it crosses onto a pool of free-threaded
interpreter workers (free-threaded CPython 3.14, GIL disabled), each running its own
event loop. Handlers run in real parallel — **measured at 4.82× vs 1.38× under
the GIL** ([DESIGN.md](DESIGN.md) has the numbers and their caveats).

WebCortex runs correctly on a GIL build too, and tells you which mode it is in.

## Behaviours

A "skill" written as a prompt is a *suggestion*. The model reads it and may
ignore it, and "if X then Y" fails silently when it does.

A **Behaviour** inverts that. The control flow is real Python — a `for` loop is
a loop, an `if` is a branch, and both execute whether or not a model would have
chosen to. Only the *leaves* are probabilistic, and in v2 the leaves run
concurrently:

```python
@app.behaviour("triage", tools=["list_tickets", "update_tickets"],
               scopes=["read", "write"],                       # unscoped = anyone may start it
               model="fast", max_steps=200, token_budget=100_000)
def triage(ctx, input):
    """Classify every open ticket at once and escalate the urgent ones."""
    tickets = [t for t in ctx.call("list_tickets", limit=50) if t["state"] == "open"]

    verdicts = ctx.ask_many(                                   # fifty model calls, one wait
        [f"Grade this ticket:\n{t['body']}" for t in tickets],
        schema={"type": "object",
                "properties": {"urgency": {"type": "integer"},
                               "category": {"enum": ["bug", "billing", "other"]}},
                "required": ["urgency", "category"]},
    )

    escalated = [t["id"] for t, v in zip(tickets, verdicts)     # a real branch
                 if v["urgency"] >= input.get("threshold", 7)]

    ctx.gather(*[                                                # fifty writes, one wait
        ("update_tickets", {**t, "urgency": v["urgency"], "category": v["category"],
                            "state": "escalated" if t["id"] in escalated else "triaged"})
        for t, v in zip(tickets, verdicts)
    ])
    return {"escalated": escalated, "usage": ctx.usage}
```

You get a procedure with **deterministic structure and probabilistic steps**,
rather than a probabilistic procedure.

`ctx` is how a behaviour reaches the world:

| | |
|---|---|
| `ctx.call(tool, **kwargs)` | invoke one of the app's tools, in-process |
| `ctx.gather((tool, kwargs), ...)` | several tool calls, concurrently |
| `ctx.ask(prompt, schema=..., model="fast")` | a model call; a schema **forces** the shape; the model may be a tier |
| `ctx.ask_many([prompts], schema=...)` | the classification loop collapsed into one wait |
| `ctx.context(name)` | a declared context provider, resolved on demand |
| `ctx.log(msg)` / `ctx.halt(reason)` | narrate or stop deliberately |
| `ctx.usage` / `ctx.trace` | budget consumed (this run and the whole tree) and every leaf executed |
| `ctx.user` / `ctx.tools` | the delegated principal and what it may call |

**A behaviour is a tool.** It registers as a route, so it is automatically an
MCP tool, an OpenAPI operation, and something an agent — or another behaviour,
or a flow — can call.

**The runtime enforces the limits, not your diligence:** `max_steps` caps leaf
operations; `token_budget` caps spend for the run *and everything it calls*; a
behaviour cannot call a tool it did not declare; an approval-gated tool cannot
be laundered through a behaviour or a `gather`; scopes are delegated by
intersection, never unioned.

## Orchestration

One agent is a tool loop. Several are a system, and a system needs answers a
loop never asks: who is in control, what may it do, how much may the whole
thing cost, what happens when a human has to decide. Four primitives, all
executed by the runtime:

**Every agent is a tool.** An agent is mounted at `/agents/<name>` (underscores
become hyphens) and exposed
under its own name, so `app.agent("editor", tools=["researcher", "writer"])` is
the entire supervisor/worker pattern. Workers run under a principal delegated
from the supervisor's, one nesting level deeper, against the supervisor's
budget.

**Handoffs.** `app.agent("front_desk", handoffs=["billing", "technical"])`
gives the front desk `transfer_to_*` tools. Calling one moves the *conversation*
to the specialist — its system prompt, tools and context apply from the next
step — while the budget and the caller's authority carry over. Authority can
only shrink along a chain.

**Flows: orchestration as data.**

```python
app.flow("briefing", pipeline=["researcher", "writer"], token_budget=150_000)
app.flow("review",   parallel=["security_review", "style_review"], merge="collect")
app.flow("desk",     route={"billing": "billing", "technical": "technical"},
                     default="front_desk", classify_with="fast")
```

Every step is a tool — an agent, a behaviour, another flow, a plain route — so
composition is uniform, and a flow is itself a tool. Steps map arguments with
`{"tool": "x", "input": {"id": "$.id", "q": "$input.query"}}`.

**Swarms (2.10).** Four more arrangements, for work that is divided, repeated
or checked:

```python
# fan-out: a planner splits the job, eight researchers at a time, one writer
app.flow("survey", plan="planner", map="researcher", over="$.topics",
         reduce="writer", concurrency=8, token_budget=400_000)
# vote: three answers; the referee (or, without one, the plurality) decides
app.flow("answer", vote=["solver", "solver", "solver"], judge="referee")
# refine: draft, review, revise, until the editor passes it or three rounds pass
app.flow("polish", refine="writer", critic="editor", max_rounds=3)
# peers: every member can hand the conversation to every other
app.swarm("support", agents=["triage", "billing", "technical"], entry="triage")
```

One budget still bounds each whole tree, a list longer than `max_items` is
refused before any worker runs, and a gated tool cannot hide inside any of
them. [Swarms](https://slimboi34.github.io/web_cortex_framework/swarms/) has
the rules and the limits; `webcortex new myapp --template swarm` is a working
example.

**Sessions.** Post `{"input": "...", "session_id": "..."}` and the conversation
continues; the key includes the principal, so callers never see each other's
history, and anonymous callers, who share one identity, cannot open one. Long sessions are compacted, not truncated.

**Approvals that resume.** A gated tool suspends the run; a human decides at
`POST /_webcortex/approvals/{id}` with `{"approve": true|false, "note": "..."}`;
the run continues — including the rest of the turn it was interrupted in. A
denial is a tool error the model reads and reacts to.

**Budgets compose.** The outermost run's `token_budget` is shared by every
agent, behaviour and flow it calls. `usage.tree_tokens` reports the total.

## Token economy

The cost of an agent system is which model answers, how much context each call
carries, and how many calls are made. Each has a declaration.

```python
app.models(default="claude-opus-5-5", fast="claude-haiku-5-5",
           local="ollama/qwen3.5:9b")
app.provider("groq", base_url="https://api.groq.com/openai/v1", api_key_env="GROQ_API_KEY")
app.pricing("claude-opus-5-5", input_per_mtok=5, output_per_mtok=25)
```

- **Tiers, not models.** Judgement uses `default`; classification, extraction
  and routing use `fast`. Moving a workload to a cheaper or local model is one
  edit.
- **Two wire formats, chosen by prefix.** Anthropic Messages and OpenAI Chat
  Completions — which is what Ollama, vLLM, LM Studio, Groq and OpenRouter all
  speak. `ollama/qwen3.5:9b` needs no key. Deliberately not a universal LLM
  abstraction.
- **Prompt caching** on by default: the system prompt, context and tool
  definitions are cached across the steps of a run.
- **Bounded context.** `tool_result_limit` caps what the model sees of any
  tool result; `context_window` compacts older turns with the fast model when
  the *measured* input exceeds it.
- **A ledger.** `GET /_webcortex/usage` reports tokens by agent, behaviour,
  flow and model, and dollars where you declared prices — `null`, not zero,
  where you did not.

## Evidence: typed answers, traces, evals

New in 2.8: what an agent answered, what a run did, and whether it still does it.

```python
@dataclass
class Triage:
    category: Literal["bug", "billing", "other"]
    urgency: int

app.agent("triage", system="Classify the ticket.", output=Triage)
app.agent("local", model="ollama/qwen3.5:9b", options={"seed": 7, "keep_alive": "30m"})

app.eval("refund_goes_to_billing", target="front_desk", input="I was charged twice",
         expect={"path": ["front_desk", "billing"], "tools_called": ["lookup_invoice"],
                 "max_tokens": 6000})
```

- **Structured output.** `output=` is a dataclass, a `TypedDict` or a JSON Schema. The agent
  answers through a `final_answer` tool and the *runtime* validates it: a mismatch goes back
  to the model with the list of problems, twice, then the run fails with `WC318`. The result
  carries the object as `data`, and a flow hands it to the next step as an object.
  [docs](docs/structured-output.md)
- **Request options.** `options=` passes provider-specific fields straight into the request
  body (`seed`, `top_p`, `keep_alive`, `thinking`, …) per agent, per behaviour or per
  provider, without a keyword for each. `None` removes a field. Still not a universal LLM
  abstraction: nothing is interpreted or renamed. [docs](docs/request-options.md)
- **Traces.** Every agent, flow and behaviour run is a span tree: the run, each model call
  with its tokens, each tool call, nested runs under the call that started them. `webcortex
  trace`, `GET /_webcortex/traces`, the `webcortex_trace` MCP tool, and OTLP/HTTP export to
  the collector you already run. An incoming W3C `traceparent` is joined. Spans hold names,
  timings, token counts and error codes, never prompts or results. [docs](docs/tracing.md)
- **Evals with cassettes.** `webcortex eval --record` keeps the model's responses;
  afterwards evals replay them in-process with no key and no tokens, while your tools,
  scopes, handoffs, budgets and flows run for real. Change an agent's prompt, model, tools or
  options and its recording goes stale (`WC319`) instead of passing on old answers.
  [docs](docs/evals.md)

```
$ webcortex trace latest
  trace 7d1c…e02a  ok  2.41s  4 model call(s)  2 tool call(s)  1830 tokens
  agent front_desk  2.41s  completed
    └ chat default  0.61s  412 in / 38 out
    └ tool billing  1.52s
      └ agent billing  1.52s  completed
        └ chat default  0.58s  390 in / 41 out
        └ tool lookup_invoice  3ms
        └ chat default  0.90s  455 in / 96 out
    └ chat default  0.27s  362 in / 36 out
```

(The tree's shape is what the command prints; the timings and token counts above are an
illustration, not a measurement.)

## Context and memory

```python
app.context("policy", data={"refund_days": 30})
app.context("open_queue", sql="SELECT id, kind FROM tickets WHERE state='open' LIMIT 20")
app.context("my_orders", sql="SELECT * FROM orders WHERE customer = ?", params=["@principal"])

@app.context("account")
def account(req) -> dict: ...

notes = app.memory("notes", read_scopes=["read"], write_scopes=["write"])
app.agent("assistant", context=["policy", "my_orders"], memory="notes", ...)
```

A context provider is resolved when a run starts and injected into the system
prompt, bounded by `max_chars`. `@principal` binds to the human behind however
many agents deep the call is. A memory is four Rust-executed tools —
`remember`, `recall`, `search`, `forget` — keyed by that same principal, so an
agent writing on someone's behalf writes to that someone's memory and can never
read another's.

## The nine kinds of route

| Kind | Declared with | Runs in |
|---|---|---|
| Static | `app.static(...)` | Rust |
| Query | `app.query(...)`, `app.resource(...)`, `app.memory(...)` | Rust |
| Page | `app.page(...)` | Rust (minijinja) |
| Files | `app.static_files(...)` | Rust |
| Proxy | `app.proxy(...)` | Rust |
| Agent | `app.agent(...)` | Rust |
| Flow | `app.flow(...)` | Rust |
| Behaviour | `@app.behaviour(...)` | Python worker pool |
| Python | `@app.get(...)` | Python worker pool |

## Every route is a tool

Mark a route `tool=True` and it appears in MCP `tools/list`, with an input
schema derived from the handler's own type hints, and becomes a command of the
app's own agent CLI (`app.cli()`: one JSON line per call, stable exit codes,
`--yes` for destructive tools, `--dry-run`). The MCP server speaks 2026-07-28
and the older `initialize` handshake, over HTTP or stdio
(`webcortex mcp serve api.py --stdio`), with resources, prompts, progress and
cancellation; `webcortex mcp install` wires it into Claude Code, Claude
Desktop, Cursor or Codex without writing a key. Agents declared in the same
app call those tools **in-process** — a function call through the same
dispatcher the HTTP server uses, not a loopback request. A typo in `tools`,
`handoffs` or `context` fails at boot with a "did you mean" suggestion.

## What makes agents safe to deploy

Enforced by the runtime, not by your diligence:

**Delegated authority.** A run executes as `caller.delegate_to_agent(...)`,
whose scopes are *intersected* with the caller's — never unioned — and a
handoff intersects again. An anonymous caller cannot launch a privileged agent.

**Human approval gates.** Mark a route `approval="required"` and an agent asking
for it does not get it. An agent's run suspends until a human decides, then
resumes with the rest of its turn. Every other path a model could take is
refused: a direct MCP call is rejected, a behaviour (alone or in `gather`)
halts, and a flow that contains a gated tool does not boot. Resuming continues
the agent that hit the gate, not a supervisor that called it, so give gated
tools to the agents people call directly. The gate governs models, not people:
a caller holding the route's scopes can still call it over plain HTTP.

**Runtime-enforced budgets that compose.** `max_steps` per run;
`token_budget`, `max_tool_calls` (default 2000) and `max_seconds` for the run
and everything under it: a fan-out of fan-outs stops at the limit, however many
workers are in flight.

**Untrusted is data.** Results from open-world tools, and other agents' words
in a swarm, reach a model fenced with a nonce it cannot forge; every result is
cleaned of declared secrets and the app's model keys before a model sees it.

**Keys stay safe.** Model keys go only over `https://` (or to localhost),
provider redirects are never followed, and responses are capped (`WC111`).

**Your own model loop, same rules.** `app.agent_tools(...)` hands the app's
tools to an Anthropic or OpenAI SDK loop you run: `tool_schemas("anthropic")`,
then `execute_tool_calls(reply.content)` runs what the model asked for through
the same scopes, approval gate, audit and hygiene, with an allowlist,
read-only mode, a confirm callback for destructive tools and a call cap. See
[docs/your-ai-api.md](docs/your-ai-api.md).

**Scope-filtered tool lists.** `tools/list` shows only what *that caller* can
invoke.

**A full audit trail**, including refused calls, handoffs, compactions and
approval decisions, at `GET /_webcortex/audit`.

## Agents that see, machines that move

WebCortex embeds no vision model — it carries pixels to the model that has one,
and puts the guard rails a physical system needs around the tools that move it.

```python
from webcortex import HTTPError, Image, WebCortex

app = WebCortex("cell", start_halted=True)            # boots with the e-stop engaged

@app.get("/camera", tool=True, tool_name="camera", scopes=["observe"])
def camera() -> dict:
    frame = cam.read()                                 # an OpenCV / NumPy frame
    return {"frame": Image.from_array(frame, bgr=True), "exposure_ms": 8}

@app.post("/arm/move", tool=True, tool_name="move_arm", scopes=["operate"],
          actuator=True, approval="required")
def move(joint: str, degrees: float) -> dict:
    if not -90 <= degrees <= 90:
        raise HTTPError(422, "out of range")           # limits live in code, not prompts
    return arm.move(joint, degrees)

app.agent("operator", tools=["camera", "move_arm"], scopes=["observe", "operate"], max_images=3)
```

- **The agent sees the frame.** A tool that returns a `webcortex.Image` —
  anywhere in its result — hands the model the picture itself, over both wire
  formats (Anthropic and OpenAI-compatible, so local vision models too) and over
  MCP, where Claude Code and other clients receive it as image content. Agent
  endpoints also take `"images": [...]` with the input.
- **Frames do not become a token leak.** Images are lifted out before
  tool-result bounding, step records keep their size rather than their base64,
  and only the last `max_images` stay in context as pixels.
- **An emergency stop that cannot be routed around.** `actuator=True` routes
  refuse with `423` while halted — over HTTP, from an agent, a behaviour, a
  flow, MCP, or an approval granted after the stop. `webcortex halt` /
  `webcortex release`, or `POST /_webcortex/halt` and `/release`.
- **`webcortex new cell -t robotics`** scaffolds a simulated arm and camera with
  an inspector agent and an operator agent, gated, scoped and booting halted.
  Swap the `Cell` class for your driver — serial, ROS 2, Modbus, a vendor SDK.

See [Vision and robotics](docs/vision-and-robotics.md).

## The device hub: cameras in, insights out

WebCortex sits between devices and agents, and the Rust core does the work.
Cameras and sensors stream in, agents see what they send, and what the agents
conclude streams out to anyone subscribed.

```python
app.camera("dock", max_fps=10)                                   # pushed: browser, Pi, ESP32, curl
app.camera("lobby", source="http://192.168.1.40/snapshot.jpg")   # pulled: any IP camera
app.sensor("dock_env")                                           # telemetry only

app.agent("inspector", tools=["dock_snapshot", "dock_env_telemetry"], max_images=2)
app.watch("dock_watch", device="dock", agent="inspector", every=15,
          input="Anything unsafe at the dock?", max_runs_per_hour=120,
          webhook="https://ops.example.com/hooks/dock")
```

- **Connect anything.** WebSocket (`/devices/dock/ws`: binary messages are
  frames, text is telemetry), HTTP POST, or an IP camera's snapshot URL. Open
  `/devices/dock/connect` on a phone or laptop and its camera becomes the
  device.
- **No Python per frame.** Ring buffers, sniffing, per-device rate limits and
  broadcast fan-out all live in Rust.
- **Agents see it.** `dock_snapshot` is a tool that returns the live frame as
  an image the model sees, over MCP too.
- **Watchers are the middle of the hub.** When the picture changes, the agent
  looks, and its insight goes to every `/devices/dock/stream` subscriber, to a
  webhook, and to the audit log. Spend is capped per hour.
- **Agents over WebSocket.** Any agent route accepts a socket: send a turn,
  receive each step live, then the result.
- **A stdlib Python client** (`webcortex.client`): `DeviceConnection` for
  drivers, `subscribe()` for consumers, `AgentSocket` for services.

`webcortex new site -t hub` scaffolds it. See [The device hub](docs/device-hub.md).

## Security defaults

Deny-by-default throughout; relaxing something costs a line, tightening it costs
nothing. API keys are referenced by environment variable, hashed with SHA-256,
and compared in constant time. JWT (HS, RS, ES and EdDSA) with mandatory expiry,
and audience and issuer enforced whenever they are configured.
Per-principal token-bucket rate limiting. Security headers on every response.
CORS that refuses `*` with credentials *at boot*. Path traversal, symlink
escapes, and dotfiles refused by the static server. The control plane —
including approvals, usage and models — requires `webcortex:admin` once any
authentication is configured.

## The frontend, without the mess

Two clean paths sharing one data layer, chosen per route: **server-rendered
pages** executed in Rust (`app.page("/", "index.html", sql=..., bind="books")`),
where a template receives a data object and nothing else; and **a typed
TypeScript client** for SPA frontends, generated from the same route table by
`webcortex typegen`.

## AI-native development

`webcortex new` writes an `AGENTS.md` (read by Codex, Cursor and most agents) and a
`CLAUDE.md` that imports it, so the rules travel with the project; `webcortex context`
describes the running app for the model extending it; `webcortex mcp-config` prints the
one command that plugs the app into Claude Code, Claude Desktop or Cursor.

```
$ webcortex context                     # the app, described for a coding model
$ webcortex evolve "add reviews tied to books and a behaviour that summarises them" --model fast
$ webcortex check                       # boot-time validation, with hints
$ webcortex doctor                      # keys present? models resolve? port free? e-stop?
$ webcortex status                      # what the running app is doing, and what just failed
$ webcortex explain WC402               # what an error code means and what to do
```

Every failure carries a stable code and a hint — in HTTP error bodies, agent runs, MCP
tool errors and the CLI — and the live view at `/_webcortex/status` (also the
`webcortex_status` MCP tool) shows recent failures by code and request id, runs in
flight, spend and devices. On eighteen scripted broken scenarios, 2.5.0 gives a code and
a hint for 18/18 where 2.4.0 gave none; see
[benchmarks/diagnostics/RESULTS.md](benchmarks/diagnostics/RESULTS.md) and
[docs/diagnostics.md](docs/diagnostics.md).

The **context pack** is the app's shape — routes, tools and schemas, agents,
behaviours, flows, context, memory, models, security posture — derived from the
manifest in a few thousand tokens, plus a cheat sheet of the framework's API.
`evolve` feeds it to a model (with the app's own aliases, so `--model fast` can
be a local Ollama model) and prints a proposal to review. The loop is
*describe → propose → check → run*, and boot-time validation is what makes it
safe to repeat.

[`AGENTS.md`](AGENTS.md) is the machine-facing reference for tools that edit
this repository or write apps on it. [`scout/`](scout/) is a local-model
reviewer that leaves suggestions for the framework's own next iteration.

## Commands

```
webcortex new <name>      scaffold a project (api | fullstack | agent | behaviour | orchestration | swarm | robotics | hub | mcp | cli | tool-server)
webcortex dev             run with a startup report
webcortex check           validate; the route table, tools, agents, flows and public surface
webcortex security        what is reachable without a credential
webcortex tools           the agent tool manifest
webcortex context         the context pack, for an AI coding tool
webcortex mcp serve       the app as an MCP server: --stdio, or --http (= webcortex run)
webcortex mcp install     write an MCP client's config (claude-code, claude-desktop, cursor, codex)
webcortex mcp config      print it instead; list | call | read | prompt speak JSON-RPC to the app
webcortex cli <tool> …    every tool as a command for agents: one JSON line, stable exit codes
webcortex agents-md       the AGENTS.md block for the app's MCP server and CLI (--write)
webcortex mcp-config      the HTTP MCP client config and `claude mcp add` command for this app
webcortex evolve "…"      ask a model to propose an extension
webcortex typegen         generate a typed TypeScript client
webcortex openapi         the OpenAPI 3.1 document
webcortex sql             DDL for declared resources and memories
webcortex keygen          mint an API key
webcortex doctor          check the app is ready to run (exit 1 on a failure)
webcortex status          the running app's live view: requests, errors, runs, spend, devices
webcortex explain CODE    what an error code means; --list for all of them
webcortex trace [ID]      what a recent run did, as a span tree; `latest` for the newest
webcortex eval            run the declared evals; --record | --replay | --live
webcortex halt | release  the emergency stop for actuators
```

## Security

WebCortex has been through an adversarial review of its own controls — auth,
authorization, injection, traversal, SSRF, exhaustion, disclosure — plus stress
and soak testing. **Six issues were found and fixed**, each with a regression
test in `tests/test_pentest.py`:

| | Severity |
|---|---|
| Remote DoS + total auth failure via a JWT library panic | Critical |
| No panic boundary on the request path | High |
| Proxy path traversal usable as an SSRF primitive | High |
| Unbounded behaviour recursion exhausting the worker pool | High |
| Python tracebacks returned to clients | Medium |
| Client input faults reported as 500s | Low |

Soak: **1,786,805 requests, 0 errors, 0 panics**, memory at steady state.

[`SECURITY.md`](SECURITY.md) has the full report — including what was *not*
tested, the known limits, and what v2 added to the surface.

## Status

v2.11.0. Working and tested: the manifest IR, router, native ops (static /
query / proxy / page / files / flow), the free-threaded Python bridge,
authentication and scopes, rate limiting, CORS, security headers, graceful
shutdown, Behaviours with concurrent leaves, the agent runtime with handoffs,
sessions, resumable approval gates, composing budgets, tool-result bounding and
compaction, context providers, memory, flows and the swarm shapes (fan-out, vote,
refine, peers), two providers (Anthropic and
OpenAI-compatible, which covers local models), prompt caching, the spend
ledger, the audit trail, OpenAPI, the MCP server, TypeScript generation, the
context pack and `evolve`, images in and out of agent runs and MCP, actuators
and the emergency stop, the device hub (cameras, sensors, watchers, WebSocket
ingest and streams, agents over WebSocket), diagnostics (stable error codes
with hints on every failure, `webcortex doctor`, the live `/_webcortex/status`
view and its MCP tool), and, new in 2.8, structured agent output validated by
the runtime, provider request options, run traces with OTLP export, and evals
that replay recorded model responses. 2.9 is a hardening release from a
planned stress test of 2.8: 70 defects fixed or documented, three of them high
severity (see the [changelog](CHANGELOG.md) and the review in
[SECURITY.md](SECURITY.md)). 2.9.1 fixes what machine-driven testing of 2.9.0
found: about 1.2 million fuzzed requests, a differential test of the output
validator against `jsonschema`, and property and mutation tests. 2.10 moves the
per-request bridge into Rust, held byte-for-byte to the 2.9.1 Python by
differential tests: small Python routes now run within 1.1–1.5x of a native
route under load (2.9.1: 3.5–4.6x), free-threaded 3.14t is as fast as the GIL
build, and Python load no longer stalls native routes (measured in
[DESIGN.md](DESIGN.md#the-bridge-measured-2100)). 2.11 adds the agent surfaces
(MCP over HTTP and stdio, the agent CLI, standalone tool servers) and secure
use of your own AI API: `app.models_from_env()`, `app.agent_tools()`, whole-tree
tool-call and time limits, and a security review of the 2.10 swarms.
**3,181 tests** (491 Rust, including property tests, and 2,690 Python, including adversarial,
property, differential and mutation-killing suites, MCP interop, and offline end-to-end suites
that drive the whole agent stack over HTTP), clippy clean.

Not yet: Postgres, token-level SSE streaming, durable agent runs that survive a
restart. See [DESIGN.md](DESIGN.md) for the roadmap, honest risk grading, and —
just as importantly — what is deliberately **not** being built.

## For AI coding tools

[**AGENTS.md**](AGENTS.md) is the machine-facing reference: the complete API
surface with exact signatures and defaults, the binding and scope rules, the
constraints the runtime enforces, and the specific mistakes that are cheap to
make and expensive to debug. Claude Code, Cursor, Codex, Aider and Copilot
Workspace all read it by convention.

It is written to be correct rather than welcoming. Humans should start with the
[docs site](https://slimboi34.github.io/web_cortex_framework/) instead.

## Building from source

```bash
uv venv --python 3.13
uv pip install maturin pytest
.venv/bin/maturin develop --uv
.venv/bin/python -m pytest tests/
```

The free-threaded build is also supported and is the configuration the bridge was
designed around:

```bash
uv venv --python 3.14t
```

## License

Apache-2.0
