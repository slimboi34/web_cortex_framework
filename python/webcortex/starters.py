"""Project starters for `webcortex new`.

Seven shapes, because they are genuinely different applications rather than the
same one with features toggled:

* **api**       — a JSON API plus an MCP tool surface
* **fullstack** — the above, plus server-rendered pages and static assets
* **agent**     — the above, plus an agent with a gated tool and an approval flow
* **behaviour** — the above, plus Behaviours: procedures whose control flow is
  real Python and whose leaves are model and tool calls
* **orchestration** — handoffs, flows, memory, context and a local model
* **robotics** — perception and actuation: a camera an agent can see through,
  gated actuators, and an emergency stop
* **hub** — the device hub: cameras and sensors stream in, an agent watches,
  insights stream out to subscribers and webhooks

Every starter boots with authentication, rate limiting, and security headers
already on. A starter that generates an insecure app teaches an insecure habit.
"""

from __future__ import annotations

import json
import re

BASE_GITIGNORE = """\
__pycache__/
*.db
.env
.venv/
client/
"""

ENV_EXAMPLE = """\
# Copy to .env and fill in. Never commit the real file.
# Each secret is empty on purpose: generate it with `webcortex keygen`, e.g.
#   WEBCORTEX_API_KEY=<the output of webcortex keygen>
# An empty key authenticates nobody, and `webcortex doctor` fails on each one the app uses until it is set.
WEBCORTEX_API_KEY=
WEBCORTEX_JWT_SECRET=
# Hosted models. Either is enough; a model name picks its provider by prefix.
# ANTHROPIC_API_KEY=sk-ant-...
# OPENAI_API_KEY=sk-...
# Local models need no key: ollama/<model> talks to OLLAMA_HOST.
# OLLAMA_HOST=http://127.0.0.1:11434
"""

AGENTS_MD = """\
# {name} — notes for coding agents

This is a [WebCortex](https://github.com/slimboi34/web_cortex_framework) app: a Python web
framework with a Rust core where every declaration is a REST route, an OpenAPI operation and
an MCP tool at once. Python declares; the Rust runtime executes what it can without waking
Python (queries, static responses, proxies, agent runs); typed Python handlers run on a
worker pool.

## Commands

| | |
|---|---|
| `webcortex context` | the whole app described for an AI coding tool: routes with their engine and scopes, tools with signatures, agents with budgets, security posture. **Run this before you start.** |
| `webcortex check` | validate the manifest and print the route table, tool list and security report as JSON. **Run this after every change**; a boot error is a bug. |
| `webcortex security` | what is reachable without a credential |
| `webcortex tools` | the agent tool manifest |
| `webcortex dev` | run it (`export WEBCORTEX_API_KEY=$(webcortex keygen)` first) |
| `webcortex mcp-config` | the MCP client configuration for this app, and the `claude mcp add` line |
| `webcortex doctor` | is it ready to run: core version, manifest, provider keys (never their values), security, e-stop, budgets, port. `--online` probes the model providers. Exit 1 on a failure. |
| `webcortex status` | what the **running** app is doing: requests per route, recent errors with codes and request ids, agent runs in flight and recent, spend, devices. Needs an admin key. |
| `webcortex explain WCnnn` | what an error code means and what to do about it |
| `webcortex trace [ID]` | what a recent agent, flow or behaviour run did, as a tree: each model call with its tokens, each tool call, nested runs. `latest` for the newest. Needs an admin key. |
| `webcortex eval` | run the declared evals (`app.eval(...)`) in-process; exit 1 when one fails. `--record` saves the model's responses to `evals/`, after which evals replay them with no key and no tokens. |
| `pytest` | the tests; `WEBCORTEX_FAKE_PROVIDER=1` runs agents against an offline provider |

## When something fails

Every error carries a stable `code` (`WC201`, `WC402`, …) and a `hint`: in an HTTP error body,
on an agent run that did not complete (and its failed steps), in an MCP tool error, and in a
CLI failure. Branch on the code, not the message; read the hint before guessing. Run
`webcortex doctor` first when the app will not start or a model call fails, and
`webcortex status` (or the `webcortex_status` MCP tool) to see what the running app did. In a
handler, raise `HTTPError(status, message, hint="…")` so callers get the same.

## The rules that matter most

- **Declare, don't compute.** A route whose work is data — a query, a static response, a
  proxy, an agent run — belongs in `app.query`, `app.static`, `app.proxy`, `app.agent`, so
  Rust serves it. Write a Python handler only when there is real logic; its type hints are the
  tool schema, so annotate every parameter.
- **`tool=True` makes a route an agent tool** with a schema derived from the route itself, so
  the two cannot drift. Give every route `scopes=[...]`; everything is deny-by-default.
- **Dangerous tools wait for a human.** `approval="required"` suspends an agent's run and is
  refused outright over MCP. Use it on anything destructive.
- **Hardware is `actuator=True`.** Anything that moves, switches or doses something is an
  actuator: it refuses with 423 while the emergency stop is engaged (`webcortex halt`), from
  every path. Pair it with `approval="required"`, and keep physical limits in code, not prompts.
- **Agents can see.** Return a `webcortex.Image` (`Image.from_array(frame, bgr=True)` for
  OpenCV) from a tool and the agent receives the picture; agent endpoints take `"images"`.
- **Cameras and sensors belong to the device hub.** `app.camera` / `app.sensor` / `app.watch`
  keep frames in Rust and give agents `<name>_snapshot` tools; do not write a Python route that
  stores frames. Device keys get only `devices:ingest`.
- **Ask for a shape, not for JSON.** `app.agent(..., output=SomeDataclass)` makes the runtime
  validate the answer against the schema and hand it back as `data`; do not parse prose, and
  do not ask for JSON in the system prompt.
- **Pin behaviour down with an eval.** When you add or change an agent, add an
  `app.eval(name, target=..., input=..., expect={{...}})` saying which tools it should call and
  where it should hand off, then `webcortex eval --record` and commit `evals/`. Changing a
  system prompt, a tool or a model makes the recording stale (`WC319`) on purpose: record
  again and read the diff.
- **Provider-specific settings go in `options=`** (`{{"seed": 7}}`, `{{"keep_alive": "30m"}}`),
  not in a new keyword or a wrapper around the provider.
- **Agents cannot exceed their caller.** Scopes intersect, budgets (`max_steps`,
  `token_budget`) are enforced by the runtime, and a flow shares one budget across its tree.
  Do not try to widen authority from inside an agent.
- **Keep it to one file** (`api.py`) unless it is genuinely large, and do not add a second web
  framework, an ORM, or a dependency for something the runtime already does (auth, rate
  limiting, CORS, security headers, OpenAPI, MCP, TypeScript generation, the ledger).

Everything else — every route, tool, agent and budget of this app — is in the output of
`webcortex context`.
"""

CLAUDE_MD = "@AGENTS.md\n"

README = """\
# {name}

Built with [WebCortex](https://github.com/slimboi34/web_cortex_framework).

## Run

```bash
export WEBCORTEX_API_KEY=$(webcortex keygen)
webcortex doctor     # anything else to set first? other keys, model provider keys, the port
webcortex dev
```

- API: http://127.0.0.1:8000
- OpenAPI: http://127.0.0.1:8000/_webcortex/openapi.json
- MCP endpoint: http://127.0.0.1:8000/_webcortex/mcp

## Inspect

```bash
webcortex check      # routes, tools, and the public attack surface
webcortex security   # what is reachable without a credential
webcortex tools      # the agent tool manifest
webcortex typegen    # generate client/api.ts
webcortex status     # what the running app is doing (admin key)
webcortex trace      # what recent agent runs did, span by span (admin key)
webcortex eval       # run the declared evals, replaying recorded model responses
                     # (record them once with `webcortex eval --record` and a provider key)
```
"""

API = '''\
"""{name} — a JSON API that is also an MCP server."""

from webcortex import HTTPError, WebCortex

app = WebCortex(
    "{name}",
    description="{description}",
    database="sqlite://./{db}.db",
)

# --- Security -------------------------------------------------------------
# Configured up front deliberately: everything below is deny-by-default, and
# opening a route up is an explicit act.

app.api_key("WEBCORTEX_API_KEY", id="service", scopes=["read", "write", "webcortex:admin"])
app.rate_limit(per_second=50, burst=100)

# Reads are public; writes require the "write" scope.
app.anonymous_scopes("read")


# --- Data -----------------------------------------------------------------
# Five CRUD routes and five agent tools, all executed in Rust.

app.resource(
    "items",
    fields={{"id": int, "name": str, "note": str}},
    tools=True,
    read_scopes=["read"],
    write_scopes=["write"],
)


# --- Custom logic ---------------------------------------------------------


@app.get("/items/{{id}}/summary", tool=True, scopes=["read"])
def summarize(id: int, style: str = "short") -> dict:
    """Summarise an item. Demonstrates a typed Python handler."""
    if style not in ("short", "long"):
        raise HTTPError(422, "style must be 'short' or 'long'")
    return {{"id": id, "style": style, "summary": f"Item {{id}}"}}
'''

FULLSTACK_API = '''\
"""{name} — API, server-rendered pages, and an MCP tool surface."""

from webcortex import HTTPError, WebCortex

app = WebCortex(
    "{name}",
    description="{description}",
    database="sqlite://./{db}.db",
    templates="templates",
)

app.api_key("WEBCORTEX_API_KEY", id="service", scopes=["read", "write", "webcortex:admin"])
app.rate_limit(per_second=50, burst=100)
app.anonymous_scopes("read")

app.resource(
    "items",
    fields={{"id": int, "name": str, "note": str}},
    tools=True,
    read_scopes=["read"],
    write_scopes=["write"],
)

# --- Pages ----------------------------------------------------------------
# Rendered in Rust. A template receives a data object and nothing else — it has
# no database handle and cannot call Python — which is what stops this layer
# from turning into a second view layer.

app.page(
    "/",
    "index.html",
    sql="SELECT * FROM items ORDER BY id DESC LIMIT 20",
    bind="items",
)

app.page("/about", "about.html", data={{"title": "About"}})


@app.page_handler("/dashboard", "dashboard.html")
def dashboard() -> dict:
    """A page whose context needs real logic."""
    return {{"stats": {{"greeting": "Hello", "healthy": True}}}}


app.static_files("/assets", "static")


@app.get("/items/{{id}}/summary", tool=True, scopes=["read"])
def summarize(id: int, style: str = "short") -> dict:
    """Summarise an item."""
    if style not in ("short", "long"):
        raise HTTPError(422, "style must be 'short' or 'long'")
    return {{"id": id, "style": style, "summary": f"Item {{id}}"}}
'''

AGENT_API = '''\
"""{name} — an agent-native application.

Shows the three things that make WebCortex agents safe to point at production:
delegated authority, runtime-enforced budgets, and human approval gates.
"""

from webcortex import HTTPError, WebCortex

app = WebCortex(
    "{name}",
    description="{description}",
    database="sqlite://./{db}.db",
)

app.api_key("WEBCORTEX_API_KEY", id="service", scopes=["read", "write", "webcortex:admin"])
app.rate_limit(per_second=50, burst=100)
app.anonymous_scopes("read")

app.resource(
    "items",
    fields={{"id": int, "name": str, "note": str}},
    tools=True,
    read_scopes=["read"],
    write_scopes=["write"],
)


@app.get("/items/{{id}}/summary", tool=True, scopes=["read"])
def summarize(id: int) -> dict:
    """Summarise an item."""
    return {{"id": id, "summary": f"Item {{id}}"}}


# A destructive tool. `approval="required"` means an agent asking for this does
# not get it: the run suspends and records an approval request for a human.
@app.post("/items/purge", tool=True, scopes=["write"], approval="required")
def purge(confirm: bool = False) -> dict:
    """Delete every item. Gated behind human approval."""
    if not confirm:
        raise HTTPError(422, "purge requires confirm=true")
    return {{"purged": True}}


# The agent. Its `scopes` are intersected with whoever starts the run, so it can
# never hold more authority than its caller. `max_steps` and `token_budget` are
# enforced by the runtime rather than trusted to the model.
app.agent(
    "assistant",
    model="claude-opus-5",
    description="Answers questions about the catalogue.",
    system=(
        "You help users manage their items. Prefer read-only tools. "
        "Never purge without being explicitly asked."
    ),
    tools=["list_items", "get_items", "get_items_by_id_summary", "create_items_purge"],
    scopes=["read"],
    # Who may start a run. Separate from `scopes`, which is what the run may do.
    # Not "read": anonymous callers hold that, and a run spends tokens.
    expose_scopes=["write"],
    max_steps=8,
    token_budget=50_000,
    expose_at="/ask",
)
'''

INDEX_HTML = """\
{% extends "base.html" %}
{% block content %}
  <h1>Items</h1>
  {% if items %}
    <ul class="items">
      {% for item in items %}
        <li><strong>{{ item.name }}</strong> — {{ item.note }}</li>
      {% endfor %}
    </ul>
  {% else %}
    <p class="empty">No items yet. Create one:</p>
    <pre>curl -X POST localhost:8000/items \\
  -H 'x-api-key: $WEBCORTEX_API_KEY' \\
  -H 'content-type: application/json' \\
  -d '{"name":"First","note":"hello"}'</pre>
  {% endif %}
{% endblock %}
"""

BASE_HTML = """\
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>{% block title %}WebCortex{% endblock %}</title>
    <link rel="stylesheet" href="/assets/style.css" />
  </head>
  <body>
    <nav>
      <a href="/">Home</a>
      <a href="/dashboard">Dashboard</a>
      <a href="/about">About</a>
      {% if user.authenticated %}<span class="user">{{ user.id }}</span>{% endif %}
    </nav>
    <main>{% block content %}{% endblock %}</main>
  </body>
</html>
"""

ABOUT_HTML = """\
{% extends "base.html" %}
{% block title %}{{ data.title }}{% endblock %}
{% block content %}
  <h1>{{ data.title }}</h1>
  <p>Rendered in Rust, from a constant declared in <code>api.py</code>.</p>
{% endblock %}
"""

DASHBOARD_HTML = """\
{% extends "base.html" %}
{% block content %}
  <h1>{{ data.stats.greeting }}</h1>
  <p>Status: {% if data.stats.healthy %}healthy{% else %}degraded{% endif %}</p>
{% endblock %}
"""

STYLE_CSS = """\
:root { color-scheme: light dark; --fg: #111; --bg: #fff; --muted: #666; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #eee; --bg: #111; --muted: #999; }
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 0; background: var(--bg); color: var(--fg);
  font: 16px/1.6 ui-sans-serif, system-ui, -apple-system, sans-serif;
}
nav {
  display: flex; gap: 1rem; align-items: center;
  padding: 1rem 2rem; border-bottom: 1px solid color-mix(in srgb, var(--fg) 15%, transparent);
}
nav a { color: inherit; text-decoration: none; font-weight: 500; }
nav a:hover { text-decoration: underline; }
nav .user { margin-left: auto; color: var(--muted); font-size: 0.875rem; }
main { max-width: 52rem; margin: 0 auto; padding: 2rem; }
h1 { font-size: 1.75rem; margin-top: 0; }
.items { list-style: none; padding: 0; }
.items li { padding: 0.75rem 0; border-bottom: 1px solid color-mix(in srgb, var(--fg) 10%, transparent); }
.empty { color: var(--muted); }
pre {
  background: color-mix(in srgb, var(--fg) 6%, transparent);
  padding: 1rem; border-radius: 8px; overflow-x: auto; font-size: 0.875rem;
}
"""


def _py_literal(text: str) -> str:
    """``text`` escaped for the inside of a double-quoted Python string (and
    of a triple-quoted docstring): a quote, a backslash or a newline in a
    project name or description must not turn api.py into a SyntaxError."""
    return json.dumps(text, ensure_ascii=False)[1:-1]


def _db_name(name: str) -> str:
    """A file name for the starter's SQLite database: the project name with
    anything that is not safe in a path or a URL replaced."""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("._-")
    return slug or "app"


def files_for(template: str, name: str, description: str) -> dict[str, str]:
    """Return `{relative_path: contents}` for a starter."""
    if template not in TEMPLATES:
        raise ValueError(
            f"unknown starter {template!r}; choose one of: {', '.join(TEMPLATES)}"
        )
    md_name = name
    db = _db_name(name)
    name, description = _py_literal(name), _py_literal(description)

    common = {
        ".gitignore": BASE_GITIGNORE,
        ".env.example": ENV_EXAMPLE,
        "README.md": README.format(name=md_name),
        # The rules travel with the project: AGENTS.md is what Codex, Cursor and most agents
        # read; CLAUDE.md imports it with Claude Code's @file syntax.
        "AGENTS.md": AGENTS_MD.format(name=md_name),
        "CLAUDE.md": CLAUDE_MD,
    }

    if template == "api":
        return {**common, "api.py": API.format(name=name, description=description, db=db)}

    if template == "agent":
        return {**common, "api.py": AGENT_API.format(name=name, description=description, db=db)}

    if template == "behaviour":
        return {**common, "api.py": BEHAVIOUR_API.format(name=name, description=description, db=db)}

    if template == "orchestration":
        return {**common, "api.py": ORCHESTRATION_API.format(name=name, description=description, db=db)}

    if template == "swarm":
        return {**common, "api.py": SWARM_API.format(name=name, description=description, db=db)}

    if template == "robotics":
        return {**common, "api.py": ROBOTICS_API.format(name=name, description=description, db=db)}

    if template == "hub":
        return {**common, "api.py": HUB_API.format(name=name, description=description, db=db)}

    return {
        **common,
        "api.py": FULLSTACK_API.format(name=name, description=description, db=db),
        "templates/base.html": BASE_HTML,
        "templates/index.html": INDEX_HTML,
        "templates/about.html": ABOUT_HTML,
        "templates/dashboard.html": DASHBOARD_HTML,
        "static/style.css": STYLE_CSS,
    }


BEHAVIOUR_API = '''\
"""{name} — an application built around Behaviours.

A "skill" written as a prompt is a suggestion: the model reads it and may
ignore it, and "if X then Y" fails silently when it does.

A Behaviour inverts that. The loops and branches below are real Python that
always runs; only the leaves — `ctx.ask(...)` — are probabilistic. You get a
procedure with deterministic structure and probabilistic steps, rather than a
probabilistic procedure.
"""

from webcortex import WebCortex

app = WebCortex(
    "{name}",
    description="{description}",
    database="sqlite://./{db}.db",
)

app.api_key("WEBCORTEX_API_KEY", id="service", scopes=["read", "write", "webcortex:admin"])
app.rate_limit(per_second=50, burst=100)
app.anonymous_scopes("read")

app.resource(
    "tickets",
    fields={{"id": int, "body": str, "urgency": int, "state": str}},
    tools=True,
    read_scopes=["read"],
    write_scopes=["write"],
)


@app.behaviour(
    "triage",
    description="Classify every open ticket and escalate the urgent ones.",
    tools=["list_tickets", "update_tickets"],
    scopes=["read", "write"],
    max_steps=100,
    token_budget=100_000,
)
def triage(ctx, input):
    """Walk the open tickets, ask the model to grade each, act on the grade."""
    threshold = input.get("threshold", 7)
    tickets = ctx.call("list_tickets", limit=50)

    escalated, routine = [], []

    for ticket in tickets:                          # a real loop
        if ticket["state"] != "open":               # a real branch
            continue

        # A leaf. `schema` forces the shape, so the branch below switches on a
        # real value rather than on parsed prose.
        verdict = ctx.ask(
            f"Grade this support ticket.\\n\\n{{ticket['body']}}",
            schema={{
                "type": "object",
                "properties": {{
                    "urgency": {{"type": "integer", "minimum": 1, "maximum": 10}},
                    "category": {{"enum": ["bug", "billing", "question", "other"]}},
                    "reason": {{"type": "string"}},
                }},
                "required": ["urgency", "category", "reason"],
            }},
        )

        if verdict["urgency"] >= threshold:
            escalated.append(ticket["id"])
            state = "escalated"
        else:
            routine.append(ticket["id"])
            state = "triaged"

        ctx.call(
            "update_tickets",
            id=ticket["id"],
            body=ticket["body"],
            urgency=verdict["urgency"],
            state=state,
        )

    ctx.log(f"escalated {{len(escalated)}}, routed {{len(routine)}}")
    return {{
        "escalated": escalated,
        "routine": routine,
        "usage": ctx.usage,
    }}


@app.behaviour(
    "daily_report",
    description="Summarise the queue. Composes with triage.",
    tools=["triage", "list_tickets"],
    scopes=["read", "write"],
)
def daily_report(ctx, input):
    """Behaviours compose: one can call another, budgets and scopes intact."""
    result = ctx.call("triage", threshold=input.get("threshold", 7))
    remaining = ctx.call("list_tickets", limit=50)

    summary = ctx.ask(
        "Write two sentences summarising this queue for a standup: "
        f"{{len(remaining)}} tickets, {{len(result['escalated'])}} escalated."
    )
    return {{"summary": summary, "triage": result}}


# An agent can invoke a Behaviour like any other tool, which is how you give a
# conversational agent a procedure it is not free to improvise around.
app.agent(
    "supervisor",
    model="claude-opus-5",
    description="Runs the queue.",
    system="You supervise a support queue. Use the triage behaviour rather than "
           "grading tickets yourself.",
    tools=["triage", "daily_report", "list_tickets"],
    scopes=["read", "write"],
    expose_scopes=["write"],
    max_steps=8,
    token_budget=100_000,
    expose_at="/ask",
)
'''


ORCHESTRATION_API = '''\
"""{name} — a multi-agent application.

Everything an orchestration needs, declared in one file and executed by the
runtime: a front desk that hands conversations to specialists, a memory each
caller owns, context the agents start with, a pipeline and a router built from
agents as steps, and a behaviour that fans work out concurrently. Budgets are
shared across the whole tree, so the bill is bounded by what you declare.
"""

from webcortex import WebCortex

app = WebCortex(
    "{name}",
    description="{description}",
    database="sqlite://./{db}.db",
)

app.api_key("WEBCORTEX_API_KEY", id="service", scopes=["read", "write", "webcortex:admin"])
app.rate_limit(per_second=50, burst=100)
app.anonymous_scopes("read")

# --- Models -----------------------------------------------------------------
# Name tiers once. Classification leaves use "fast"; judgement uses "default".
# Point "fast" at a local model to do the cheap work for free:
#     app.models(fast="ollama/qwen3.5:9b")

app.models(default="claude-opus-5", fast="claude-haiku-4-5-20251001")


# --- Data -------------------------------------------------------------------

app.resource(
    "tickets",
    fields={{"id": int, "customer": str, "body": str, "kind": str, "state": str}},
    tools=True,
    read_scopes=["read"],
    write_scopes=["write"],
)


# --- Context: what an agent knows at step one --------------------------------
# Resolved when a run starts, injected into the system prompt, bounded in size.

app.context(
    "policy",
    data={{"refund_window_days": 30, "auto_refund_limit_usd": 500, "escalate_to": "ops@example.com"}},
    description="Support policy the agents must follow.",
)
app.context(
    "open_queue",
    sql="SELECT id, customer, kind, state FROM tickets WHERE state = 'open' ORDER BY id DESC LIMIT 20",
    description="The newest open tickets.",
)


# --- Memory: a durable, per-caller scratchpad -------------------------------
# Four tools, executed in Rust, keyed by whoever is really asking.

app.memory("notes", read_scopes=["read"], write_scopes=["write"])


# --- Specialists ------------------------------------------------------------

app.agent(
    "billing",
    description="Handles invoices, refunds and payment questions.",
    system="You are the billing specialist. Apply the policy exactly.",
    tools=["list_tickets", "get_tickets", "update_tickets"],
    context=["policy"],
    scopes=["read", "write"],
    max_steps=10,
    token_budget=60_000,
)

app.agent(
    "technical",
    description="Handles bugs, outages and how-to questions.",
    system="You are the technical specialist. Be precise and cite ticket ids.",
    tools=["list_tickets", "get_tickets", "update_tickets"],
    context=["open_queue"],
    scopes=["read", "write"],
    max_steps=10,
    token_budget=60_000,
)


# --- The front desk: hands off, remembers, stays inside one budget -----------
# `handoffs` become transfer_to_* tools. The conversation, the budget and the
# caller's authority carry over — and authority can only shrink.

app.agent(
    "front_desk",
    description="First contact. Routes to a specialist or answers directly.",
    system=(
        "You are the front desk. Greet briefly, find out what the customer needs, "
        "and hand off to billing or technical when the request is clearly theirs."
    ),
    tools=["list_tickets", "create_tickets"],
    handoffs=["billing", "technical"],
    memory="notes",
    context=["policy"],
    scopes=["read", "write"],
    expose_scopes=["read"],
    max_steps=12,
    token_budget=120_000,     # caps the whole run, including any handoff
    context_window=60_000,    # older turns are summarised past this
    expose_at="/ask",
)


# --- Flows: orchestration as data -------------------------------------------

# A cheap model picks the specialist; no front desk in the loop.
app.flow(
    "desk",
    description="Route a message straight to the right specialist.",
    route={{"billing": "billing", "technical": "technical"}},
    default="front_desk",
    classify_with="fast",
    scopes=["read", "write"],
    token_budget=80_000,
)

# Two agents in sequence, sharing one budget: the writer gets the researcher's answer.
app.flow(
    "briefing",
    description="Research the queue, then write a two-paragraph summary.",
    pipeline=["technical", "billing"],
    scopes=["read", "write"],
    token_budget=100_000,
)


# --- A behaviour that fans out ---------------------------------------------
# The loop and the branch are Python; only the leaves are probabilistic, and
# the leaves run concurrently.

@app.behaviour(
    "triage",
    description="Classify every open ticket at once and mark the urgent ones.",
    tools=["list_tickets", "update_tickets"],
    context=["policy"],
    scopes=["read", "write"],
    max_steps=200,
    token_budget=150_000,
    model="fast",
)
def triage(ctx, input):
    tickets = [t for t in ctx.call("list_tickets", limit=50) if t["state"] == "open"]
    if not tickets:
        ctx.halt("no open tickets")

    policy = ctx.context("policy")
    verdicts = ctx.ask_many(                     # fifty prompts, one wait
        [f"Policy: {{policy}}\\n\\nClassify this ticket:\\n{{t['body']}}" for t in tickets],
        schema={{
            "type": "object",
            "properties": {{
                "kind": {{"enum": ["billing", "technical", "other"]}},
                "urgent": {{"type": "boolean"}},
            }},
            "required": ["kind", "urgent"],
        }},
    )

    updates = [
        ("update_tickets", {{
            "id": t["id"], "customer": t["customer"], "body": t["body"],
            "kind": v["kind"], "state": "urgent" if v["urgent"] else "triaged",
        }})
        for t, v in zip(tickets, verdicts)
    ]
    ctx.gather(*updates)                         # fifty writes, one wait
    return {{
        "triaged": len(tickets),
        "urgent": sum(1 for v in verdicts if v["urgent"]),
        "usage": ctx.usage,
    }}


# --- Evals: what this app must keep doing -----------------------------------
# An eval that asks a model needs a recording before it can pass. Once, with a
# provider key set (ANTHROPIC_API_KEY for the models above):
#     webcortex eval --record     # asks the model, saves its answers in evals/
# and commit evals/. From then on `webcortex eval` replays them: no key, no
# tokens, the same answer every time, with the tools and handoffs running for
# real (`webcortex eval --replay` in CI). Until it is recorded, the eval fails
# and says how to record it. Change an agent's prompt or tools and its
# recording goes stale (WC319): record again and read the diff.

app.eval(
    "refunds_reach_billing",
    target="front_desk",
    input="I was charged twice for my subscription and want a refund.",
    scopes=["read", "write"],
    expect={{"path": ["front_desk", "billing"], "max_tokens": 120_000}},
    description="a refund request is handed to the billing specialist",
)
'''



ROBOTICS_API = '''\
"""{name} — an agent that can see, and a machine it may only move with permission.

A simulated work cell: a two-joint arm, a gripper and a camera. Swap the
`Cell` class for your driver (serial, ROS 2, a PLC over Modbus, a vendor SDK)
and every route, tool, gate and the emergency stop stay exactly as they are.

What WebCortex adds around the hardware:

* **The agent sees.** `camera_snapshot` returns a `webcortex.Image`; an agent
  calling it receives the frame itself, not a description of one. Only the
  last `max_images` frames stay in context, so watching is not a token leak.
* **Moving is gated.** Every actuator is `approval="required"`: a run that
  wants to move suspends until a human approves that exact call.
* **There is an emergency stop.** `actuator=True` routes refuse with 423 while
  halted — over HTTP, from an agent, a behaviour, a flow or MCP. The app
  boots halted (`start_halted=True`); `webcortex release` arms it and
  `webcortex halt` stops it.
* **Authority is scoped.** Looking needs `observe`; moving needs `operate`.
"""

import math
import threading
import time

from webcortex import HTTPError, Image, WebCortex

app = WebCortex(
    "{name}",
    description="{description}",
    database="sqlite://./{db}.db",
    start_halted=True,
)

app.api_key("WEBCORTEX_API_KEY", id="operator", scopes=["observe", "operate", "webcortex:admin"])
app.api_key("WEBCORTEX_VIEWER_KEY", id="viewer", scopes=["observe"])
app.rate_limit(per_second=20, burst=40)


# ---------------------------------------------------------------------------
# The hardware. Replace this class with your driver.
# ---------------------------------------------------------------------------

LIMITS = {{"shoulder": (-90.0, 90.0), "elbow": (0.0, 135.0)}}


class Cell:
    """A simulated arm and camera. Thread-safe, as a real driver must be."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.joints = {{"shoulder": 0.0, "elbow": 45.0}}
        self.gripper_closed = False

    def move(self, joint: str, degrees: float) -> dict:
        with self.lock:
            self.joints[joint] = degrees
            return dict(self.joints)

    def grip(self, closed: bool) -> bool:
        with self.lock:
            self.gripper_closed = closed
            return closed

    def state(self) -> dict:
        with self.lock:
            return {{"joints": dict(self.joints), "gripper_closed": self.gripper_closed}}

    def frame(self, width: int = 96, height: int = 72) -> list:
        """Render the arm as rows of RGB pixels. A real camera returns a NumPy array."""
        state = self.state()
        shoulder, elbow = state["joints"]["shoulder"], state["joints"]["elbow"]
        rows = [[(235, 235, 228)] * width for _ in range(height)]

        def dot(x: float, y: float, colour: tuple, r: int = 1) -> None:
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    px, py = int(x) + dx, int(y) + dy
                    if 0 <= px < width and 0 <= py < height:
                        rows[py][px] = colour

        bx, by = width / 2, height - 6
        a1 = math.radians(90 - shoulder)
        ex, ey = bx + 26 * math.cos(a1), by - 26 * math.sin(a1)
        a2 = a1 - math.radians(elbow)
        tx, ty = ex + 20 * math.cos(a2), ey - 20 * math.sin(a2)
        for x0, y0, x1, y1, colour in ((bx, by, ex, ey, (40, 70, 160)), (ex, ey, tx, ty, (40, 140, 90))):
            for i in range(41):
                dot(x0 + (x1 - x0) * i / 40, y0 + (y1 - y0) * i / 40, colour)
        dot(tx, ty, (200, 40, 40) if state["gripper_closed"] else (240, 170, 30), r=2)
        return rows


cell = Cell()


# ---------------------------------------------------------------------------
# Perception: read-only tools an agent may call freely.
# ---------------------------------------------------------------------------

@app.get("/camera/snapshot", tool=True, tool_name="camera_snapshot", scopes=["observe"])
def camera_snapshot() -> dict:
    """Take a picture of the work cell. You receive the picture itself."""
    return {{"frame": Image.from_array(cell.frame()), "taken_at": time.time()}}


@app.get("/robot/state", tool=True, tool_name="robot_state", scopes=["observe"])
def robot_state() -> dict:
    """Joint angles in degrees, their limits, and whether the gripper is closed."""
    return {{**cell.state(), "limits": LIMITS}}


# ---------------------------------------------------------------------------
# Actuation: gated, scoped, and stopped by the emergency stop.
# ---------------------------------------------------------------------------

@app.post("/robot/joints/{{joint}}", tool=True, tool_name="move_joint", scopes=["operate"],
          actuator=True, approval="required")
def move_joint(joint: str, degrees: float) -> dict:
    """Move one joint (shoulder or elbow) to an absolute angle in degrees."""
    if joint not in LIMITS:
        raise HTTPError(404, f"no joint {{joint!r}}; joints: {{', '.join(LIMITS)}}")
    low, high = LIMITS[joint]
    if not low <= degrees <= high:
        # Limits are enforced here, in code, not trusted to a prompt.
        raise HTTPError(422, f"{{joint}} must stay within [{{low}}, {{high}}] degrees")
    return {{"joints": cell.move(joint, degrees)}}


@app.post("/robot/gripper", tool=True, tool_name="set_gripper", scopes=["operate"],
          actuator=True, approval="required")
def set_gripper(closed: bool) -> dict:
    """Open or close the gripper."""
    return {{"gripper_closed": cell.grip(closed)}}


# ---------------------------------------------------------------------------
# What the agents record: an inspection log, served entirely in Rust.
# ---------------------------------------------------------------------------

app.resource(
    "inspections",
    fields={{"id": int, "verdict": str, "notes": str}},
    tools=True,
    read_scopes=["observe"],
    write_scopes=["observe"],
)

app.context("cell_rules", data={{
    "joint_limits_degrees": LIMITS,
    "rules": [
        "Look before you move: take a snapshot first.",
        "Move one joint at a time and look again after each move.",
        "If anything in the frame is unexpected, stop and report instead of moving.",
    ],
}})


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------

app.agent(
    "inspector",
    model="default",
    description="Looks at the work cell and records what it sees. Never moves anything.",
    system="You inspect a robot work cell from camera images. Describe only what is "
           "visible, and record each inspection with create_inspections.",
    tools=["camera_snapshot", "robot_state", "create_inspections", "list_inspections"],
    context=["cell_rules"],
    scopes=["observe"],
    max_steps=8,
    token_budget=60_000,
    max_images=2,
)

app.agent(
    "operator",
    model="default",
    description="Plans and performs arm moves. Every move waits for human approval.",
    system="You operate a two-joint arm. Check the state and look at the cell before and "
           "after each move. Respect the joint limits.",
    tools=["robot_state", "camera_snapshot", "move_joint", "set_gripper"],
    handoffs=["inspector"],
    context=["cell_rules"],
    scopes=["observe", "operate"],
    max_steps=16,
    token_budget=120_000,
    max_images=3,
)
'''


HUB_API = '''\
"""{name} — a hub between cameras, sensors and AI agents.

Devices stream in; agents look; what they conclude streams out to whoever
subscribes and to any other system you point a webhook at.

    phone / Pi / IP camera ──frames──▶  hub (Rust)  ──tool──▶  agent sees the frame
    sensor ─────────telemetry──────▶   │                        │
                                       ◀────── insight ─────────┘
    dashboards, services  ◀──WebSocket stream── frames, telemetry, insights
    another system        ◀──webhook POST────── insights

Try it:

    export WEBCORTEX_API_KEY=$(webcortex keygen)
    webcortex dev
    open http://127.0.0.1:8000/devices/dock/connect   # this laptop's camera becomes "dock"
    open http://127.0.0.1:8000/devices/dock/view      # watch it, and what the agent says

No Python runs per frame: frames, telemetry, fan-out and the watcher loop all
live in the Rust core. Python is only the declarations below.
"""

import os

from webcortex import WebCortex

app = WebCortex(
    "{name}",
    description="{description}",
)

# One key for you; give each device its own ingest-only key, and each consumer a
# read-only one, so a stolen camera key cannot read anything back.
app.api_key("WEBCORTEX_API_KEY", id="operator",
            scopes=["devices:ingest", "devices:read", "ask", "webcortex:admin"])
app.api_key("WEBCORTEX_DEVICE_KEY", id="device", scopes=["devices:ingest"])
app.api_key("WEBCORTEX_READER_KEY", id="reader", scopes=["devices:read"])
app.rate_limit(per_second=100, burst=200)

# A camera something pushes to: a browser (/devices/dock/connect), a Raspberry Pi
# (webcortex.client.DeviceConnection), or curl -X POST --data-binary @frame.jpg.
app.camera("dock", description="the loading dock", max_fps=10)

# An IP camera is pulled instead: give its snapshot URL.
# app.camera("lobby", source="http://192.168.1.40/snapshot.jpg", bearer_env="LOBBY_CAM_TOKEN")

# Telemetry only: a thermometer, an IMU, a PLC's registers.
app.sensor("dock_env", description="temperature and humidity at the dock")

app.agent(
    "inspector",
    model="default",
    description="Looks at the dock and reports anything unsafe or unusual.",
    system="You watch a loading dock through a camera. Report hazards (blocked exits, "
           "people near moving vehicles, spills) in one or two sentences. If nothing is "
           "wrong, say 'all clear'.",
    tools=["dock_snapshot", "dock_env_telemetry", "dock_insights"],
    scopes=["devices:read"],
    expose_scopes=["ask"],
    max_steps=6,
    token_budget=40_000,
    max_images=2,
)

# The middle of the hub: every 15 seconds, if the picture changed, the inspector
# looks; its answer goes to /devices/dock/stream subscribers and to the webhook.
# max_runs_per_hour is the spend ceiling: at most 120 x token_budget per hour.
app.watch(
    "dock_watch",
    device="dock",
    agent="inspector",
    input="Anything unsafe or unusual at the dock right now?",
    every=15,
    scopes=["devices:read"],
    max_runs_per_hour=120,
    webhook=os.environ.get("DOCK_WEBHOOK_URL") or None,
)
'''

SWARM_API = '''\
"""{name} — a swarm of agents.

The four ways several agents work on one job, each declared as data and run by
the runtime: a planner that splits a question and a fan-out of researchers
over the parts, a vote between independent answers, a writer revised until an
editor passes the draft, and a group of peers that pass a conversation between
them. One token budget bounds each whole tree, every agent acts with no more
authority than the caller has, and every step is audited and traced.
"""

from dataclasses import dataclass

from webcortex import WebCortex

app = WebCortex(
    "{name}",
    description="{description}",
    database="sqlite://./{db}.db",
)

app.api_key("WEBCORTEX_API_KEY", id="service", scopes=["read", "write", "webcortex:admin"])
app.rate_limit(per_second=50, burst=100)

# --- Models -----------------------------------------------------------------
# Name tiers once. Planning and reviewing are cheap work: they use "fast".
# Point "fast" at a local model to do them for free:
#     app.models(fast="ollama/qwen3.5:9b")

app.models(default="claude-opus-5", fast="claude-haiku-4-5-20251001")


# --- Data the swarm reads ---------------------------------------------------

app.resource(
    "notes",
    fields={{"id": int, "topic": str, "body": str}},
    tools=True,
    read_scopes=["read"],
    write_scopes=["write"],
)


# --- The agents -------------------------------------------------------------
# A typed answer (output=) is checked by the runtime, so the planner's list is
# a real list and the editor's verdict a real boolean.

@dataclass
class Plan:
    topics: list[str]


@dataclass
class Verdict:
    passed: bool
    feedback: str


app.agent(
    "planner",
    description="Splits a question into independent topics.",
    system="Split the question into at most five topics that can be researched independently.",
    model="fast",
    output=Plan,
)

app.agent(
    "researcher",
    description="Researches one topic in the notes.",
    system="Research the one topic you are given. Use the notes. Answer in a short paragraph and cite note ids.",
    tools=["list_notes", "get_notes"],
    scopes=["read"],
    max_steps=6,
)

app.agent(
    "writer",
    description="Writes a briefing from findings.",
    system="Write a clear briefing from the material you are given. Do not add facts that are not in it.",
)

app.agent(
    "editor",
    description="Reviews a draft against its task.",
    system="Review the draft against the task. Pass it only when it is accurate, complete and concise.",
    model="fast",
    output=Verdict,
)


# --- Fan-out: plan, research the parts at once, write it up ------------------
# `over` names the list in the planner's answer. Four researchers run at a
# time; a topic whose researcher fails is skipped and listed under "failed".

app.flow(
    "research",
    description="Split a question, research every part concurrently, write one briefing.",
    plan="planner",
    map="researcher",
    over="$.topics",
    reduce="writer",
    concurrency=4,
    max_items=5,
    on_error="skip",
    scopes=["read"],
    token_budget=300_000,      # the planner, every researcher and the writer together
)


# --- Vote: three independent answers, one referee ----------------------------

app.flow(
    "second_opinion",
    description="Ask three researchers the same question; the writer settles it.",
    vote=["researcher", "researcher", "researcher"],
    judge="writer",
    scopes=["read"],
    token_budget=150_000,
)


# --- Refine: draft, review, revise ------------------------------------------
# Ends when the editor passes the draft, or after three reviews with the last
# draft and status "max_rounds".

app.flow(
    "polished",
    description="Write, then revise until the editor passes the draft.",
    refine="writer",
    critic="editor",
    max_rounds=3,
    scopes=["read"],
    token_budget=120_000,
)


# --- Peers: any member can take the conversation -----------------------------
# Every member gets a handoff to every other. The run's steps and budget are
# the entry agent's, which is what ends a conversation passed back and forth.

app.agent(
    "concierge",
    description="First contact. Finds out what is needed.",
    system="Find out what the person needs. Hand off to the researcher for questions about the notes, "
           "and to the writer when they want something written.",
    scopes=["read"],
    max_steps=12,
    token_budget=120_000,
)

app.swarm("desk", agents=["concierge", "researcher", "writer"], entry="concierge")


# --- Evals: what this app must keep doing -----------------------------------
# An eval that asks a model needs a recording before it can pass. Once, with a
# provider key set (ANTHROPIC_API_KEY for the models above):
#     webcortex eval --record     # asks the models, saves their answers in evals/
# and commit evals/. From then on `webcortex eval` replays them with no key and
# no tokens. Until it is recorded, the eval fails and says how to record it.

app.eval(
    "research_stays_in_budget",
    target="research",
    input="What do the notes say about onboarding, pricing and support?",
    scopes=["read"],
    expect={{"status": "completed", "max_tokens": 300_000}},
    description="a three-part question is planned, researched and written inside the budget",
)
'''


TEMPLATES = ("api", "fullstack", "agent", "behaviour", "orchestration", "swarm", "robotics", "hub")

