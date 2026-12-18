"""Project starters for `webcortex new`.

Nine shapes, because they are genuinely different applications rather than the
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
* **mcp** — an MCP server for AI agents: tools, a resource, a template, a
  prompt, a gated tool, `.mcp.json` and in-process MCP tests
* **cli** — a command-line tool for AI agents: `app.cli()` as a console
  script, JSON output, exit codes, `--yes` / `--dry-run`, and its tests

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
| `webcortex mcp serve api.py --stdio` | the app as an MCP server over stdio; `webcortex mcp install api.py --client claude-code` (or `claude-desktop`, `cursor`, `codex`) writes a client's config, with no key in it |
| `webcortex cli api.py <tool> --flag value` | call a tool from the shell: one JSON line off a terminal, stable exit codes, `--dry-run`, `--yes` for destructive tools |
| `webcortex mcp-config` | the HTTP MCP client configuration for this app, and the `claude mcp add` line |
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
- **Say whether a tool destroys anything.** `read_only=True` on reads, `destructive=False` on a
  tool that only adds; anything else is treated as destructive by MCP clients and the agent CLI
  (which then asks for `--yes`). `webcortex check` lists the undeclared ones.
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
    model="claude-opus-5-5",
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


def _script_name(name: str) -> str:
    """A console-script name for the project: lower case, letters, digits and '-'."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "app"


MCP_PYPROJECT = '''\
[project]
name = "{script}"
version = "0.1.0"
description = "{description}"
requires-python = ">=3.12"
dependencies = ["web-cortex-framework>={major_minor},<{next_minor}"]

[tool.pytest.ini_options]
testpaths = ["tests"]
'''


def _pin() -> dict:
    """``major_minor`` and ``next_minor`` of this WebCortex, for a dependency's bounds."""
    from . import __version__

    major, minor = (int(x) for x in __version__.split(".")[:2])
    return {"major_minor": f"{major}.{minor}", "next_minor": f"{major}.{minor + 1}"}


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

    if template == "mcp":
        from .cli import mcp_server_name

        return {**common,
                "README.md": MCP_README.format(name=md_name),
                "api.py": MCP_API.format(name=name, description=description),
                ".mcp.json": MCP_JSON.format(server=mcp_server_name(md_name)),
                "tests/test_mcp.py": MCP_TEST,
                "pyproject.toml": MCP_PYPROJECT.format(script=_script_name(md_name),
                                                       description=description.replace('"', "'"), **_pin()),
                "conftest.py": CONFTEST}

    if template == "tool-server":
        # A package that is its own command (src layout), no web app, no model key.
        script = _script_name(md_name)
        package = script.replace("-", "_") + "_tools"
        env = re.sub(r"[^A-Z0-9]+", "_", script.upper()).strip("_") or "APP"
        from . import __version__

        major, minor = (int(x) for x in __version__.split(".")[:2])
        fields = {"name": md_name, "py_name": name, "script": script, "package": package, "env": env,
                  # Already JSON-escaped (_py_literal): JSON's escapes are also a TOML basic string's.
                  "description": description,
                  "major_minor": f"{major}.{minor}", "next_minor": f"{major}.{minor + 1}"}
        return {
            ".gitignore": TOOL_SERVER_GITIGNORE,
            ".env.example": f"# The secrets this server reads (values never go in a client config).\n"
                            f"# Copy to a file only you can read (chmod 600) and pass --env-file.\n{env}_API_TOKEN=\n",
            "README.md": TOOL_SERVER_README.format(**fields),
            "AGENTS.md": AGENTS_MD.format(name=md_name) + "\n" + TOOL_SERVER_AGENTS.format(**fields),
            "CLAUDE.md": CLAUDE_MD,
            "pyproject.toml": TOOL_SERVER_PYPROJECT.format(**fields),
            f"src/{package}/__init__.py": TOOL_SERVER_INIT.format(**fields),
            f"src/{package}/server.py": TOOL_SERVER_PY.format(**fields),
            "tests/test_tools.py": TOOL_SERVER_TEST.format(**fields),
            ".github/workflows/publish.yml": TOOL_SERVER_WORKFLOW.format(**fields),
        }

    if template == "cli":
        script = _script_name(md_name)
        return {**common,
                "README.md": CLI_README.format(name=md_name, script=script),
                "AGENTS.md": common["AGENTS.md"] + "\n" + CLI_AGENTS_BLOCK.format(name=md_name, script=script),
                "api.py": CLI_API.format(name=name, description=description, script=script),
                "pyproject.toml": CLI_PYPROJECT.format(script=script, description=description.replace('"', "'"),
                                                       **_pin()),
                "tests/test_cli.py": CLI_TEST.format(script=script),
                "conftest.py": CONFTEST}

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
    model="claude-opus-5-5",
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

app.models(default="claude-opus-5-5", fast="claude-haiku-5-5")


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

app.models(default="claude-opus-5-5", fast="claude-haiku-5-5")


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




CONFTEST = '''"""Puts the project root on sys.path, so the tests import api.py."""
'''

MCP_API = '''\
"""{name} — an MCP server for AI agents: tools, a resource, a template and a prompt.

Every tool is also an HTTP endpoint and an agent CLI command. Run it over stdio
(`webcortex mcp serve api.py --stdio`) for Claude Desktop, Claude Code, Cursor or
Codex, or over HTTP (`webcortex dev`, MCP at /_webcortex/mcp).
"""

from typing import TypedDict

from webcortex import HTTPError, WebCortex

app = WebCortex("{name}", description="{description}")

# A client's key reaches the MCP endpoint (webcortex:mcp) and the tools its
# other scopes allow, and nothing else. Purging needs a scope it does not have.
app.api_key("WEBCORTEX_API_KEY", id="agent", scopes=["webcortex:mcp", "notes:read", "notes:write"])
app.rate_limit(per_second=20, burst=40)
app.mcp(instructions="A small notes service. Search before you add.")

NOTES: dict[int, dict] = {{
    1: {{"id": 1, "title": "Invoice", "body": "Pay the March invoice."}},
    2: {{"id": 2, "title": "Lunch", "body": "Noon on Friday."}},
}}


class Note(TypedDict):
    id: int
    title: str
    body: str


@app.tool(read_only=True, scopes=["notes:read"], examples=[{{"query": "invoice", "limit": 5}}])
def search_notes(query: str, limit: int = 10) -> list[Note]:
    """Search note titles and bodies. Returns at most `limit` notes."""
    q = query.lower()
    return [n for n in NOTES.values() if q in n["title"].lower() or q in n["body"].lower()][:limit]


@app.get("/notes/{{id}}", tool=True, tool_name="get_note", scopes=["notes:read"],
         resource="notes://{{id}}", title="Get a note")
def get_note(id: int) -> Note:
    """Return one note by id."""
    if id not in NOTES:
        raise HTTPError(404, f"no note {{id}}")
    return NOTES[id]


@app.tool(destructive=False, scopes=["notes:write"], examples=[{{"title": "Call Sam", "body": "About the lease."}}])
def add_note(title: str, body: str) -> Note:
    """Create a note. Only adds; never changes or removes one."""
    nid = max(NOTES, default=0) + 1
    NOTES[nid] = {{"id": nid, "title": title, "body": body}}
    return NOTES[nid]


@app.delete("/notes/{{id}}", tool=True, tool_name="delete_note", scopes=["notes:write"])
def delete_note(id: int) -> dict:
    """Delete one note. Cannot be undone."""
    return {{"deleted": NOTES.pop(id, None) is not None}}


@app.tool(destructive=True, approval="required", scopes=["notes:purge"])
def purge_notes(confirm: bool = False) -> dict:
    """Delete every note. Gated: runs only when an agent asks and a human approves."""
    count = len(NOTES)
    NOTES.clear()
    return {{"purged": count}}


@app.mcp_resource("notes://recent", title="Recent notes", scopes=["notes:read"])
def recent() -> list[Note]:
    """The ten most recent notes."""
    return list(NOTES.values())[-10:]


@app.mcp_prompt(title="Summarise a note")
def summarise_note(id: str, style: str = "short") -> str:
    """Ask for a summary of one note."""
    return f"Read notes://{{id}} and summarise it in a {{style}} paragraph."


# Next step: an agent that uses these tools (it needs a model key; see the `agent` starter):
# app.agent("librarian", system="You keep the notes tidy.", tools=["search_notes", "add_note"],
#           scopes=["notes:read", "notes:write"], max_steps=8, token_budget=20_000)
'''

MCP_TEST = '''\
"""The MCP surface, tested in-process: no port, the real MCP handler."""

from webcortex.testing import MCPTestClient

from api import app


def test_tools_are_listed_by_scope():
    with MCPTestClient(app, scopes=["notes:read"]) as mcp:
        names = [t["name"] for t in mcp.list_tools()]
        assert "search_notes" in names and "add_note" not in names
    with MCPTestClient(app) as anonymous:
        assert anonymous.list_tools() == []


def test_a_tool_call_returns_structured_content():
    with MCPTestClient(app, scopes=["notes:read"]) as mcp:
        res = mcp.call("search_notes", query="invoice")
        assert not res.is_error and res.data[0]["title"] == "Invoice"


def test_the_approval_gate_holds():
    with MCPTestClient(app, scopes=["notes:read", "notes:write", "notes:purge"]) as mcp:
        assert mcp.call("purge_notes", confirm=True).error_code == "WC309"


def test_the_resource_and_the_template():
    with MCPTestClient(app, scopes=["notes:read"]) as mcp:
        assert "Invoice" in mcp.read("notes://recent").text
        assert '"id": 2' in mcp.read("notes://2").text


def test_the_prompt():
    with MCPTestClient(app) as mcp:
        prompt = mcp.get_prompt("summarise_note", id="1", style="long")
        assert "notes://1" in prompt.text and "long" in prompt.text
'''

MCP_JSON = '''\
{{
  "mcpServers": {{
    "{server}": {{
      "type": "stdio",
      "command": "webcortex",
      "args": ["mcp", "serve", "api.py", "--stdio"],
      "env": {{"WEBCORTEX_API_KEY": "${{WEBCORTEX_API_KEY:-}}"}}
    }}
  }}
}}
'''

MCP_README = """\
# {name}

An MCP server built with [WebCortex](https://github.com/slimboi34/web_cortex_framework): every
tool is also an HTTP endpoint and an agent CLI command.

## Use it from an MCP client

```bash
export WEBCORTEX_API_KEY=$(webcortex keygen)
webcortex mcp serve api.py --stdio           # what a client launches
webcortex mcp install api.py --client claude-code --stdio --yes   # .mcp.json, absolute paths
webcortex mcp install api.py --client claude-desktop --yes        # or cursor, codex
```

`.mcp.json` is already here for Claude Code, launching `webcortex` from your PATH. The key is
referenced, never written: `WEBCORTEX_API_KEY` from your environment.

Over HTTP: `webcortex dev`, then point a client at http://127.0.0.1:8000/_webcortex/mcp with the
key in `x-api-key`.

## Try it

```bash
webcortex mcp list api.py --scopes notes:read
webcortex mcp call search_notes api.py --scopes notes:read --args '{{"query": "invoice"}}'
webcortex cli api.py search_notes --query invoice --scopes notes:read
pytest
```
"""

CLI_API = '''\
"""{name} — a command-line tool for AI agents (and people), built on WebCortex.

`{script} <tool> --flag value` runs a tool in this process; `--url` runs it on
the served app. Off a terminal every command prints one JSON line and exits with
a stable code. The same tools are an MCP server: `{script} mcp serve --stdio`.
"""

from typing import TypedDict

from webcortex import HTTPError, WebCortex

app = WebCortex("{name}", description="{description}")
app.api_key("WEBCORTEX_API_KEY", id="agent", scopes=["webcortex:mcp", "tasks:read", "tasks:write"])
app.rate_limit(per_second=20, burst=40)

TASKS: dict[int, dict] = {{1: {{"id": 1, "title": "Write the report", "done": False}}}}


class Task(TypedDict):
    id: int
    title: str
    done: bool


@app.tool(read_only=True, scopes=["tasks:read"], examples=[{{"done": False}}])
def list_tasks(done: bool | None = None) -> list[Task]:
    """List tasks, optionally only the done (or not done) ones."""
    return [t for t in TASKS.values() if done is None or t["done"] == done]


@app.tool(destructive=False, scopes=["tasks:write"], examples=[{{"title": "Book the venue"}}])
def add_task(title: str) -> Task:
    """Add a task."""
    tid = max(TASKS, default=0) + 1
    TASKS[tid] = {{"id": tid, "title": title, "done": False}}
    return TASKS[tid]


@app.tool(destructive=False, idempotent=True, scopes=["tasks:write"], examples=[{{"id": 1}}])
def complete_task(id: int) -> Task:
    """Mark a task done."""
    if id not in TASKS:
        raise HTTPError(404, f"no task {{id}}")
    TASKS[id]["done"] = True
    return TASKS[id]


@app.tool(destructive=True, scopes=["tasks:write"], examples=[{{"id": 1}}])
def delete_task(id: int) -> dict:
    """Delete a task. Cannot be undone, so the CLI asks for --yes."""
    return {{"deleted": TASKS.pop(id, None) is not None}}


def main() -> None:
    from webcortex.agentcli import seal_stdout

    code = app.cli(prog="{script}")
    seal_stdout()  # stdout carried the envelope: nothing else may follow it
    raise SystemExit(code)


if __name__ == "__main__":
    main()
'''

CLI_TEST = '''\
"""The agent CLI, driven the way an agent would: JSON out, exit codes, --yes, --dry-run, stdin."""

import io
import json
import sys

from api import app

GRANT = ["--scopes", "tasks:read,tasks:write"]


def run(capsys, *argv):
    code = app.cli([*argv, *GRANT], prog="{script}")
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1, "one JSON line"
    return code, json.loads(out)


def test_a_tool_runs_and_prints_one_json_line(capsys):
    code, doc = run(capsys, "list_tasks")
    assert code == 0 and doc["ok"] is True and doc["result"][0]["title"] == "Write the report"


def test_usage_errors_are_exit_2_with_a_hint(capsys):
    code, doc = run(capsys, "add_task", "--titel", "x")
    assert code == 2 and doc["error"]["code"] == "WC110" and "--title" in doc["error"]["hint"]


def test_not_found_is_exit_3(capsys):
    code, doc = run(capsys, "complete_task", "--id", "999")
    assert code == 3 and doc["error"]["code"] == "WC207"


def test_a_destructive_tool_needs_yes(capsys):
    code, doc = run(capsys, "delete_task", "--id", "1")
    assert code == 5 and doc["error"]["code"] == "WC327"
    code, doc = run(capsys, "delete_task", "--id", "1", "--dry-run")
    assert code == 0 and doc["dry_run"] is True and doc["would_run"] is True
    code, doc = run(capsys, "delete_task", "--id", "1", "--yes")
    assert code == 0 and doc["result"] == {{"deleted": True}}


def test_arguments_from_stdin(capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({{"title": "From stdin"}})))
    code, doc = run(capsys, "add_task", "--input", "-")
    assert code == 0 and doc["result"]["title"] == "From stdin"


def test_the_manifest_lists_every_command(capsys):
    code, doc = run(capsys, "manifest")
    manifest = doc["result"]
    assert {{c["name"] for c in manifest["commands"]}} >= {{"list_tasks", "add_task", "complete_task", "delete_task"}}
    assert manifest["exit_codes"]["5"].startswith("confirmation")
'''

CLI_PYPROJECT = '''\
[project]
name = "{script}"
version = "0.1.0"
description = "{description}"
requires-python = ">=3.12"
dependencies = ["web-cortex-framework>={major_minor},<{next_minor}"]

[project.scripts]
{script} = "api:main"

[build-system]
requires = ["setuptools>=69"]
build-backend = "setuptools.build_meta"

[tool.setuptools]
py-modules = ["api"]
'''

CLI_README = """\
# {name}

A command-line tool for AI agents, built with [WebCortex](https://github.com/slimboi34/web_cortex_framework).

```bash
pip install -e .
export WEBCORTEX_API_KEY=$(webcortex keygen)
{script} list
{script} add_task --title "Book the venue"
echo '{{"title": "From a pipe"}}' | {script} add_task --input -
{script} delete_task --id 1 --dry-run
{script} delete_task --id 1 --yes
{script} mcp serve --stdio            # the same tools as an MCP server
{script} agents-md --write            # refresh the block in AGENTS.md
```

Off a terminal every command prints one JSON line (`{{"ok": true, "result": ...}}` or
`{{"ok": false, "error": {{"code", "message", "hint"}}}}`) and exits with a stable code: 0 ok,
2 usage, 3 not found, 4 not permitted, 5 needs `--yes`, 9 needs approval. See
`{script} --help` and docs/agent-cli.md in WebCortex.
"""

CLI_AGENTS_BLOCK = """\
<!-- webcortex:agent-surfaces:start -->
## Agent surfaces: {name}

This app is an MCP server and a command-line tool for agents. Refresh this block with
`{script} agents-md --write`.

### MCP

- stdio: `{script} mcp serve --stdio` (identity: `WEBCORTEX_API_KEY`, else `--scopes a,b`, else anonymous)
- HTTP: `webcortex dev`, then `http://127.0.0.1:8000/_webcortex/mcp` (send the API key; it needs `webcortex:mcp`)

### CLI

- `{script} list` · `{script} describe <tool>` · `{script} schema <tool>` · `{script} manifest`
- `{script} <tool> --flag value`; `--input '{{...}}'`, `--input @file.json` or `--input -` for the whole argument object.
- Output: one JSON line off a terminal: `{{"ok": true, "result": ...}}` or `{{"ok": false, "error": {{"code", "message", "hint"}}}}`.
- `--dry-run` checks scopes, gates and arguments without running anything.
- Exit codes: 0 success; 1 the tool ran and failed; 2 usage or invalid arguments; 3 not found; 4 not authenticated or not permitted; 5 confirmation required; 6 rate limited; 7 unavailable; 8 the app could not be loaded; 9 human approval required; 10 halted; 130 interrupted.

### Commands

- `list_tasks`: List tasks, optionally only the done (or not done) ones.
  `{script} list_tasks --no-done`
- `add_task`: Add a task.
  `{script} add_task --title 'Book the venue'`
- `complete_task`: Mark a task done.
  `{script} complete_task --id 1`
- `delete_task`: Delete a task. (needs `--yes`)
  `{script} delete_task --id 1 --yes`

### What in-process mode cannot do

Without `--url` the app runs in this process: actuators are refused (exit 10), approvals cannot be granted, and rate limits and sessions last one invocation. Use `--url` for the served app.
<!-- webcortex:agent-surfaces:end -->
"""


TOOL_SERVER_PY = '''\
"""{py_name}: tools for the {py_name} API, as an MCP server and a command line for agents.

    {script} mcp serve                                 # stdio: what an MCP client launches
    {script} list_issues --state open                  # the same tools from a shell
    {script} mcp install --client claude-code --write  # a pinned, secret-free client entry
    {script} doctor

Everything dangerous goes through a declared helper: the upstream (one origin, no redirects, the
token sent there only), the notes folder (relative names, no links), the secret (never printed).
Strict mode (the default) refuses what this file does not declare. Run `{script} check` style
lints with `webcortex check src/{package}/server.py`.
"""

from typing import TypedDict

from webcortex import ToolServer

app = ToolServer("{script}", instructions="Tools for the {py_name} issue tracker.")
token = app.secret("{env}_API_TOKEN")
api = app.upstream("{script}", "https://api.example.com/v1", bearer=token)
notes = app.files("notes", "~/{script}-notes")


class Issue(TypedDict):
    id: int
    title: str
    state: str


@app.tool(read_only=True, open_world=True, examples=[{{"state": "open"}}])
def list_issues(state: str = "open") -> list[Issue]:
    """Issues in the tracker with this state, newest first."""
    return api.get("/issues", params={{"state": state}}).json()


@app.tool(read_only=True, open_world=True)
def get_issue(issue_id: int) -> Issue:
    """One issue by id."""
    return api.get("/issues/{{id}}", id=issue_id).json()


@app.tool(destructive=True, open_world=True)
def delete_issue(issue_id: int) -> dict:
    """Delete an issue for good. The command line asks for --yes."""
    api.delete("/issues/{{id}}", id=issue_id)
    return {{"deleted": issue_id}}


@app.tool(read_only=True)
def read_note(name: str) -> str:
    """Read a note (a relative name) from the notes folder."""
    return notes.read_text(name)


main = app.main
'''

TOOL_SERVER_INIT = '''\
"""{py_name} tools: an MCP server and an agent CLI built with WebCortex."""
'''

TOOL_SERVER_TEST = '''\
"""The tools against a fake upstream: no network, no real token."""

import json

import pytest

from webcortex.testing import FakeUpstream, MCPTestClient

from {package} import server

TOKEN = "test-token-0123456789abcdef"
ISSUE = {{"id": 7, "title": "Printer on fire", "state": "open"}}


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("{env}_API_TOKEN", TOKEN)
    server.token.reload()
    routes = {{"GET /v1/issues": [ISSUE], "GET /v1/issues/7": ISSUE, "DELETE /v1/issues/7": (204, None)}}
    with FakeUpstream(routes) as up:
        monkeypatch.setattr(server, "api", server.api.replace(up.url + "/v1", allow_private=True, allow_http=True))
        yield up


def test_list_and_get_send_the_token_only_to_the_api(fake):
    with MCPTestClient(server.app) as mcp:
        assert mcp.call("list_issues", state="open").data == [ISSUE]
        assert mcp.call("get_issue", issue_id=7).data == ISSUE
    assert fake.requests[-1]["headers"]["authorization"] == f"Bearer {{TOKEN}}"
    assert fake.requests[0]["query"] == {{"state": ["open"]}}


def test_results_from_the_api_are_marked_untrusted(fake):
    with MCPTestClient(server.app) as mcp:
        assert mcp.call("get_issue", issue_id=7).raw["_meta"]["webcortex/untrusted"] is True


def test_the_command_line(fake, capsys):
    assert server.app.cli(["get_issue", "--issue-id", "7"], prog="{script}") == 0
    assert json.loads(capsys.readouterr().out)["result"] == ISSUE
    assert server.app.cli(["delete-issue", "--issue-id", "7"], prog="{script}") == 5, "destructive: needs --yes"
    capsys.readouterr()
    assert server.app.cli(["delete-issue", "--issue-id", "7", "--yes"], prog="{script}") == 0


def test_a_note_outside_the_folder_is_refused():
    with MCPTestClient(server.app) as mcp:
        assert mcp.call("read_note", name="../../etc/passwd").error_code == "WC707"


def test_the_token_never_leaves_in_a_result(fake):
    fake.routes["GET /v1/issues/8"] = {{"id": 8, "title": TOKEN, "state": "open"}}
    with MCPTestClient(server.app) as mcp:
        assert TOKEN not in json.dumps(mcp.call("get_issue", issue_id=8).raw)


def test_the_security_lints_pass():
    from webcortex.lint import lint_app

    assert lint_app(server.app)["problems"] == []
'''

TOOL_SERVER_PYPROJECT = '''\
[project]
name = "{script}-tools"
version = "0.1.0"
description = "{description}"
readme = "README.md"
requires-python = ">=3.12"
dependencies = ["web-cortex-framework>={major_minor},<{next_minor}"]

[project.scripts]
{script} = "{package}.server:main"

[project.optional-dependencies]
dev = ["pytest>=8"]

[build-system]
requires = ["setuptools>=69"]
build-backend = "setuptools.build_meta"

[tool.setuptools.packages.find]
where = ["src"]

[tool.pytest.ini_options]
pythonpath = ["src"]
'''

TOOL_SERVER_README = """\
# {name} tools

An MCP server and an agent command line for the {name} API, built with
[WebCortex](https://github.com/slimboi34/web_cortex_framework)'s `ToolServer`. One package, its own
command: `{script}`.

## Run it

```bash
pip install -e ".[dev]"            # or: uv pip install -e ".[dev]"
export {env}_API_TOKEN=...          # the API token; never written into a config
{script} doctor                     # secrets, the notes folder, strict mode, the lock
{script} list_issues --state open   # a tool from the shell
{script} mcp serve                  # stdio, what an MCP client launches
pytest
```

## Install it in an MCP client

```bash
{script} mcp install --client claude-code --write      # .mcp.json in this project
{script} mcp install --client claude-desktop --write   # names an --env-file to create (chmod 600)
{script} mcp config --client cursor,vscode,codex,gemini,windsurf,goose,agent-sdk,json
```

Once published, entries are pinned: `uvx --from {script}-tools==0.1.0 {script} mcp serve`. Until
then they run your local command by path (a WC733 warning says so). The token is referenced by
name (`${{{env}_API_TOKEN}}`), never written.

Over HTTP, with a token the client sends as `Authorization: Bearer ...`:

```bash
export {env}_MCP_TOKEN=$(webcortex keygen)
{script} mcp serve --http --port 8765 --token-env {env}_MCP_TOKEN
```

## What it may reach

| Capability | Declared in `server.py` |
|---|---|
| network | `https://api.example.com` only (`app.upstream`); no redirects; private addresses refused |
| files | `~/{script}-notes`, read-only (`app.files`) |
| programs | none |
| secrets | `{env}_API_TOKEN` (by name) |

`{script} manifest` prints the same declaration. Strict mode refuses anything else during a tool
call; it is a tripwire, not a sandbox: for isolation run the server in a container or under the
OS sandbox your platform offers.

## Before you publish

```bash
webcortex check src/{package}/server.py   # security lints (exit 1 on a problem)
{script} mcp pin --write                  # tools.lock: review changed tool definitions in PRs
{script} mcp verify
```

`.github/workflows/publish.yml` runs the tests, `webcortex check` and `mcp verify`, builds with a
pinned `uv build` in a job without the PyPI token, and publishes from a job that runs no build
tooling (PyPI trusted publishing: no token in the repository).
"""

TOOL_SERVER_AGENTS = """\
## Tool server rules

This package is a WebCortex `ToolServer`: an MCP server and an agent CLI (`{script}`) for one
API. Rules for extending it:

- Reach the API through the declared upstream (`api.get("/path/{{id}}", id=...)`), never with
  urllib, requests or httpx; files through `notes` (or another `app.files(...)`), never `open()`;
  programs through `app.program("name").run(...)`, never `subprocess` with a shell.
- Secrets: `app.secret("NAME")` and `.reveal()` where needed. Never `os.environ` for a credential,
  never a literal.
- Declare `read_only=True` or `destructive=True` on every tool, and `open_world=True` on a tool
  whose results come from the API.
- Descriptions are plain words for a person and a model: no orders to the model, no hidden text.
- Never print to stdout: over stdio it is the protocol. Log to stderr.
- After a change: `pytest`, `webcortex check src/{package}/server.py` (must exit 0), then
  `{script} mcp pin --write` and commit `tools.lock`.
"""

TOOL_SERVER_WORKFLOW = """\
name: publish

on:
  release:
    types: [published]
  pull_request:

permissions:
  contents: read

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      - uses: actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97  # v7.0.0
        with:
          python-version: "3.13"
      - run: python -m pip install -e ".[dev]"
      - run: pytest
      - run: webcortex check src/{package}/server.py
      - run: {script} mcp verify
  # The build runs in a job of its own, without id-token: a build backend or one of its
  # dependencies cannot mint a PyPI token. Only the publish job, which runs no build tooling,
  # may ask for one. uv is pinned to one version.
  build:
    if: github.event_name == 'release'
    needs: test
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      - uses: astral-sh/setup-uv@1db35dd8eee11c5894872e0b383ae6c406cf738d  # v10.4.0
        with:
          version: "0.13.9"
      - run: uv build
      - uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9  # v7.0.2
        with:
          name: dist
          path: dist/
          if-no-files-found: error
  publish:
    if: github.event_name == 'release'
    needs: build
    runs-on: ubuntu-latest
    environment: pypi
    permissions:
      id-token: write   # PyPI trusted publishing: no token stored in the repository
    steps:
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333  # v8.0.2
        with:
          name: dist
          path: dist/
      - uses: pypa/gh-action-pypi-publish@dc37677b2e1c63e2034f94d8a5b11f265b73ba33  # v1.14.2
"""

TOOL_SERVER_GITIGNORE = """\
__pycache__/
*.egg-info/
dist/
build/
.venv/
.env
*.env
"""


TEMPLATES = ("api", "fullstack", "agent", "behaviour", "orchestration", "swarm", "robotics", "hub", "mcp", "cli",
             "tool-server")

