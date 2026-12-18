"""The context pack: an application, described for a model.

An AI coding tool working on a WebCortex app should not have to read the
framework's source, the docs site and every file in the project to add a
route correctly. It needs the app's *shape* — what exists, what it is called,
what it accepts, who may call it — and the handful of framework signatures
that matter, in a few thousand tokens.

That is what `webcortex context` prints and what `webcortex evolve` feeds to
a model. The pack is derived from the manifest, so it cannot drift from the
code, and it is deliberately terse: every line here is re-sent on every turn
of whatever conversation it lands in.
"""

from __future__ import annotations

import json
from typing import Any

# The framework's surface, compressed. Kept here rather than in the docs so
# the model sees signatures that match the installed version.
CHEATSHEET = """\
## WebCortex 2 — how to extend this app

Declare, don't handle: anything expressible as data runs in Rust and is
automatically a REST route, an OpenAPI operation and an MCP tool.

app = WebCortex(name, *, database="sqlite://./app.db", templates=None, port=8000)

# security (deny by default; relaxing costs a line)
app.api_key("ENV_VAR", id="who", scopes=[...]);  app.jwt(secret_env="ENV_VAR")
app.anonymous_scopes(*scopes);  app.rate_limit(per_second=50, burst=100);  app.cors(*origins)

# routes — executed in Rust
app.resource("things", fields={"id": int, "name": str}, tools=True, read_scopes=[...], write_scopes=[...])
app.query("GET", "/x/{id}", "SELECT ... WHERE id = ?", params=["id"], returns="one|many|affected", tool=True, tool_name="...", scopes=[...])
app.static("GET", "/ping", {"ok": True});  app.static_files("/assets", "static")
app.upstream("name", base_url, bearer_env="ENV");  app.proxy("GET", "/p/{x}", upstream="name", rewrite="/y/{x}")
app.page("/", "index.html", sql="SELECT ...", bind="rows")

# routes — Python (parameters bind path -> query -> body; signature = tool schema)
@app.get("/things/{id}/summary", tool=True, scopes=["read"], approval="never|required")
def summary(id: int, style: str = "short") -> dict: '''Docstring = tool description.'''

# perception + hardware (no inference is embedded: pixels go to the model)
from webcortex import Image   # Image.from_array(frame, bgr=True) | from_bytes | from_path | from_pil | from_url
@app.get("/camera", tool=True)
def camera() -> dict: return {"frame": Image.from_array(cam.read(), bgr=True)}   # the agent SEES the frame
@app.post("/arm/move", tool=True, actuator=True, approval="required", scopes=["operate"])
def move(joint: int, degrees: float) -> dict: ...   # refuses while halted (POST /_webcortex/halt)
WebCortex(..., start_halted=True)   # boot with the e-stop engaged; `webcortex release` to arm

# device hub (Rust). Tools: <name>_snapshot, <name>_telemetry, <name>_insights
app.camera("dock", description="...", source=None|"http://cam/snapshot.jpg", max_fps=30, ingest_scopes=[...], read_scopes=[...])
app.sensor("line_temp", ingest_scopes=[...], read_scopes=[...])
app.watch("dock_watch", device="dock", agent="inspector", input="Anything unsafe?", every=10, scopes=[...],
          max_runs_per_hour=60, webhook="https://other.system/hook")   # insight -> subscribers + webhook
# POST /devices/<n>/frames|telemetry, WS /devices/<n>/ws|stream; client: webcortex.client DeviceConnection, subscribe, AgentSocket

# models: tiers and providers (prefix picks the wire format: ollama/, openai/, anthropic/, <provider>/)
app.models_from_env()   # 2.11: default/fast from ANTHROPIC_API_KEY | OPENAI_API_KEY(+OPENAI_BASE_URL) | OPENROUTER_API_KEY | OLLAMA_HOST
# keys go only to https:// or http://localhost (WC111); app.provider(..., allow_insecure=True) for a trusted network
app.models(default="claude-opus-5-5", fast="claude-haiku-5-5", local="ollama/qwen3.5:9b")
app.provider("groq", base_url="https://api.groq.com/openai/v1", api_key_env="GROQ_API_KEY")
app.pricing("claude-opus-5-5", input_per_mtok=..., output_per_mtok=...)

# context providers (resolved at run start; SQL may bind @principal)
app.context("catalogue", sql="SELECT ...", max_chars=4000);  app.context("policy", data={...})
@app.context("account")
def account(req) -> dict: ...

# memory: four Rust tools, keyed by the root principal
notes = app.memory("notes", scopes=["read"])   # notes_remember/recall/search/forget

# agents (every agent is a tool named after itself; endpoint takes {"input", "session_id"})
app.agent("name", model="default", system="...", tools=[...], handoffs=[...], context=[...], memory="notes",
          scopes=[...], expose_scopes=[...], max_steps=12, token_budget=100_000,
          context_window=None, tool_result_limit=16_384, compact_with="fast", cache=True, max_images=4)
# agent endpoint also takes "images": [{"media_type": "image/png", "data": "<b64>"} | {"url": "..."}]
# typed answers (2.8): output=<dataclass | TypedDict | {"type": "object", ...}> -> the agent answers through a
#   final_answer tool, the RUNTIME validates it (2 corrections, then failed/WC318), result["data"] is the object
app.agent("triage", system="...", output=Triage)
# provider request options (2.8): extra body fields; None removes one; model/messages/tools/tool_choice/system/stream are reserved
app.agent("local", model="ollama/qwen3.5:9b", options={"seed": 7, "keep_alive": "30m"})
app.request_options("openai", max_tokens=None, max_completion_tokens=8000)   # per provider; agents override

# behaviours: deterministic Python control flow, probabilistic leaves
@app.behaviour("name", tools=[...], context=[...], scopes=[...], max_steps=50, token_budget=None, model="default")
def name(ctx, input):
    rows = ctx.call("list_things", limit=50)                     # one tool, in-process
    many = ctx.gather(("get_things", {"id": 1}), ("get_things", {"id": 2}))   # concurrent
    v = ctx.ask("...", schema={...}, model="fast")               # forced structured output
    vs = ctx.ask_many([...prompts], schema={...}, model="fast")  # concurrent
    ctx.context("catalogue"); ctx.log("..."); ctx.halt("reason"); ctx.usage; ctx.trace; ctx.user

# flows: orchestration as data, executed in Rust (steps are any tools; one shared budget)
app.flow("report", pipeline=["researcher", "writer"], token_budget=200_000)
app.flow("audit", parallel=["a", "b"], merge="collect|merge")
app.flow("desk", route={"billing": "billing_agent", "tech": "tech_agent"}, default="general", classify_with="fast")
# step mapping: {"tool": "x", "input": {"id": "$.id", "q": "$input.query"}}  ($ = incoming, $input = original)
# swarm shapes (2.10); a critic answers {"passed": bool, "feedback": str}
app.flow("survey", plan="planner", map="researcher", over="$.topics", reduce="writer", concurrency=4, max_items=50, on_error="fail|skip")
app.flow("answer", vote=["a", "a", "b"], judge="referee")   # no judge: plurality
app.flow("polish", refine="writer", critic="editor", max_rounds=3)
app.swarm("support", agents=["triage", "billing"])   # peers

# whole-tree limits set by the root (agent/flow/behaviour): token_budget, max_tool_calls=2000 (WC407), max_seconds (WC408)
# your own SDK loop (2.11): same scopes/approval/audit/hygiene; gated tools never offered; destructive needs confirm=
with app.agent_tools(scopes=["read"], read_only=True, allow=None, confirm=None, max_tool_calls=200) as tools:
    tools.tool_schemas("anthropic" | "openai" | "mcp");  tools.execute_tool_calls(reply.content)   # -> tool_result blocks

Rules the runtime enforces: agent/behaviour/flow scopes are intersected with the caller's;
approval="required" tools suspend a run (resume via POST /_webcortex/approvals/{id});
max_steps and token_budget are hard limits; nesting is capped at 8; every step is audited;
actuator=True routes refuse with 423 while the emergency stop is engaged.
CLI: webcortex check | security | tools | context | evolve "…" | typegen | openapi | sql | dev | halt | release | eval | trace

# errors carry a code + hint: {"error": {"status", "message", "code": "WC201", "hint"}} (+ x-webcortex-error);
# runs that did not complete: {"status", "code", "hint"}; raise HTTPError(409, "msg", code="WC214", hint="...")
webcortex doctor [--online] | status [--url U] | explain WC402   # WC1 config 2 HTTP 3 agents 4 limits 5 devices 6 auth
# MCP tools webcortex_status / webcortex_explain / webcortex_trace
# offline: WEBCORTEX_FAKE_PROVIDER=1, agent input "fail:anthropic 529: overloaded"

# traces: run "trace_id" + header x-webcortex-trace; webcortex trace [ID|latest]; spans never hold prompts or results
app.tracing(otlp_endpoint="http://collector:4318", otlp_headers_env="OTLP_HEADERS", keep=200)

# evals (2.8): regression tests for agent behaviour, run in-process (no port)
app.eval("refund_goes_to_billing", target="front_desk", input="I was charged twice", scopes=[...],
         expect={"path": ["front_desk", "billing"], "tools_called": ["lookup_invoice"], "max_tokens": 6000})
# expect keys: status http_status code output_contains output_not_contains output_matches data tools_called
#   tools_not_called path max_steps max_tokens max_model_calls;  check=lambda result: ...
webcortex eval [--record | --replay | --live] [--only NAME] [--json]   # exit 1 when any fails
# --record writes evals/<name>.json; replays need no key or tokens; a changed agent makes it stale (WC319)
"""


def build(app: Any) -> str:
    """Render the pack as Markdown."""
    m = app.manifest()
    sec = app.security_report()
    lines: list[str] = []
    add = lines.append

    add(f"# {m['name']} — WebCortex context pack")
    if m.get("description"):
        add(m["description"])
    add("")
    meta = [f"version {m['version']}"]
    meta.append(f"database {m['database']['url']}" if m.get("database") else "no database")
    if m.get("templates"):
        meta.append(f"templates in {m['templates']['dir']}/")
    meta.append(f"control plane at {m['server']['control_prefix']}")
    add("; ".join(meta) + ".")
    add("")

    # --- Security -------------------------------------------------------
    add("## Security")
    posture = []
    posture.append("auth: " + (", ".join(
        f"{k} (env {env}, scopes {spec['scopes']})"
        for env, spec in m["auth"]["api_keys"].items() for k in [spec["id"]]
    ) if m["auth"]["api_keys"] else "NONE"))
    if m["auth"].get("jwt"):
        posture.append(f"jwt via {m['auth']['jwt']['secret_env']}")
    if m["auth"]["anonymous_scopes"]:
        posture.append(f"anonymous scopes {m['auth']['anonymous_scopes']}")
    posture.append("rate-limited" if sec["rate_limited"] else "no rate limit")
    posture.append(f"cors {sec['cors_origins']}" if sec["cors_enabled"] else "no cors")
    add("- " + "; ".join(posture))
    add(f"- public routes ({len(sec['public_routes'])}): " + (", ".join(sec["public_routes"][:12]) + (" …" if len(sec["public_routes"]) > 12 else "")))
    if sec["gated_tools"]:
        add(f"- approval-gated tools: {', '.join(sec['gated_tools'])}")
    if sec.get("actuators"):
        add(f"- actuators (refuse while halted): {', '.join(a['name'] for a in sec['actuators'])}"
            + ("; boots halted" if sec.get("start_halted") else ""))
    for warning in sec.get("actuator_warnings", []):
        add(f"- ⚠ {warning}")
    if sec.get("devices"):
        add(f"- devices: {', '.join(d['name'] + ' (' + d['kind'] + ')' for d in sec['devices'])}")
    for w in sec.get("watchers", []):
        add(f"- watcher {w['name']}: {w['device']} → agent {w['agent']} every {w['every_secs']:g}s, "
            f"max {w['max_runs_per_hour']} runs/hour" + (f", webhook {w['webhook']}" if w["webhook"] else ""))
    add("")

    # --- Routes ---------------------------------------------------------
    routes = m["routes"]
    native = sum(1 for r in routes if r["op"]["kind"] != "python")
    add(f"## Routes ({len(routes)}, {native} served in Rust)")
    add("| Method | Path | Engine | Tool | Scopes |")
    add("|---|---|---|---|---|")
    for r in routes:
        tool = r["tool"]["name"] or (_derive_tool_name(r["method"], r["path"]) if r["tool"]["expose"] else "")
        add(f"| {r['method']} | {r['path']} | {r['op']['kind']} | {tool} | {' '.join(r['scopes']) or '-'} |")
    add("")

    # --- Tools ----------------------------------------------------------
    tools = [r for r in routes if r["tool"]["expose"]]
    add(f"## Tools ({len(tools)})")
    for r in tools:
        name = r["tool"]["name"] or _derive_tool_name(r["method"], r["path"])
        desc = (r.get("description") or r.get("summary") or "").strip().split("\n", 1)[0]
        args = _args(r.get("input_schema"))
        gate = " [approval required]" if r.get("approval") == "required" else ""
        add(f"- `{name}({args})` — {desc}{gate}")
    add("")

    # --- Agent surfaces ---------------------------------------------------
    add("## Agent surfaces")
    add(f"- `webcortex mcp serve api.py --stdio`, or HTTP `{app.control_prefix}/mcp` (key needs `webcortex:mcp`); "
        "`webcortex cli api.py <tool> --flag value` (JSON off a terminal; exit 5 needs --yes, 9 approval).")
    needs_yes = [t["tool"]["name"] or _derive_tool_name(t["method"], t["path"]) for t in tools
                 if not t["tool"].get("read_only") and t["tool"].get("destructive") is not False]
    if needs_yes:
        shown = ", ".join(needs_yes[:8]) + (f" +{len(needs_yes) - 8}" if len(needs_yes) > 8 else "")
        add(f"- Need --yes: {shown}")
    extras = [r["uri"] for r in m.get("mcp_resources") or []] + [p["name"] + "()" for p in m.get("mcp_prompts") or []]
    if extras:
        add("- Resources/prompts: " + ", ".join(extras))
    add("")

    # --- Agents ---------------------------------------------------------
    if m["agents"]:
        add(f"## Agents ({len(m['agents'])})")
        for a in m["agents"]:
            bits = [f"model={a['model']}", f"tools={a['tools']}"]
            if a.get("handoffs"):
                bits.append(f"handoffs={a['handoffs']}")
            if a.get("context"):
                bits.append(f"context={a['context']}")
            bits.append(f"scopes={a['scopes']}")
            bits.append(f"max_steps={a['max_steps']}")
            if a.get("token_budget"):
                bits.append(f"token_budget={a['token_budget']}")
            pol = a.get("policy") or {}
            if pol.get("max_context_tokens"):
                bits.append(f"context_window={pol['max_context_tokens']}")
            if a.get("output_schema"):
                bits.append(f"output={{{_args(a['output_schema'])}}}")
            if a.get("options"):
                bits.append(f"options={a['options']}")
            add(f"- **{a['name']}** — {a.get('description') or '(no description)'}")
            add(f"  {'; '.join(bits)}")
            if a.get("system"):
                add(f"  system: {_short(a['system'], 160)}")
        add("")

    # --- Behaviours -----------------------------------------------------
    if m["behaviours"]:
        add(f"## Behaviours ({len(m['behaviours'])})")
        for b in m["behaviours"]:
            desc = (b.get("description") or "").strip().split("\n", 1)[0]
            add(f"- **{b['name']}** — {desc or '(no description)'}")
            bits = [f"tools={b['tools']}", f"max_steps={b['max_steps']}", f"model={b['model']}"]
            if b.get("context"):
                bits.append(f"context={b['context']}")
            if b.get("token_budget"):
                bits.append(f"token_budget={b['token_budget']}")
            if b.get("options"):
                bits.append(f"options={b['options']}")
            add(f"  {'; '.join(bits)}; input: {_args(b.get('input_schema'))}")
        add("")

    # --- Flows ----------------------------------------------------------
    if m.get("flows"):
        add(f"## Flows ({len(m['flows'])})")
        for f in m["flows"]:
            k = f["kind"]
            if k["kind"] == "pipeline":
                shape = " → ".join(s["tool"] for s in k["steps"])
            elif k["kind"] == "parallel":
                shape = f"parallel [{', '.join(s['tool'] for s in k['branches'])}] merge={k['merge']}"
            elif k["kind"] == "map":
                shape = f"map {k['worker']['tool']} over {k.get('over') or 'the list'}"
                if k.get("plan"):
                    shape = f"plan {k['plan']['tool']} → {shape}"
                if k.get("reduce"):
                    shape += f" → reduce {k['reduce']['tool']}"
                shape += f" (concurrency={k['concurrency']}, max_items={k['max_items']}, on_error={k['on_error']})"
            elif k["kind"] == "vote":
                shape = f"vote [{', '.join(s['tool'] for s in k['voters'])}]"
                shape += f" judge={k['judge']['tool']}" if k.get("judge") else " (plurality)"
            elif k["kind"] == "refine":
                shape = f"refine {k['worker']['tool']} with critic {k['critic']['tool']} (max_rounds={k['max_rounds']})"
            else:
                routes_ = ", ".join(f"{label}→{s['tool']}" for label, s in k["routes"].items())
                shape = f"route {{{routes_}}}"
                if k.get("default"):
                    shape += f" default={k['default']['tool']}"
                shape += f" classify_with={k.get('classify_with') or 'fast'}"
            budget = f"; token_budget={f['token_budget']}" if f.get("token_budget") else ""
            add(f"- **{f['name']}** — {f.get('description') or shape}")
            add(f"  {shape}; scopes={f['scopes']}{budget}")
        add("")

    # --- Swarms ---------------------------------------------------------
    swarms = sec.get("swarms") or []
    if swarms:
        add(f"## Swarms ({len(swarms)})")
        for sw in swarms:
            add(f"- **{sw['name']}** — peers {', '.join(sw['agents'])}; starts at {sw['entry']}; "
                f"expose_scopes={sw['scopes']}")
        add("")

    # --- Context providers ---------------------------------------------
    if m.get("contexts"):
        add(f"## Context providers ({len(m['contexts'])})")
        for c in m["contexts"]:
            add(f"- **{c['name']}** ({c['source']['kind']}, max {c['max_chars']} chars) — {c.get('description') or ''}")
        add("")

    # --- Memory ---------------------------------------------------------
    mems = getattr(app, "_memories", [])
    if mems:
        add("## Memory")
        for mem in mems:
            add(f"- **{mem['name']}** → tools {mem['tools']} (table {mem['table']}, per root principal)")
        add("")

    # --- Models ---------------------------------------------------------
    models = m.get("models") or {}
    if models.get("aliases") or models.get("providers") or models.get("pricing") or models.get("options"):
        add("## Models")
        if models.get("aliases"):
            add("- aliases: " + ", ".join(f"{k}={v}" for k, v in models["aliases"].items()))
        if models.get("providers"):
            add("- providers: " + ", ".join(f"{k}→{v['base_url']}" for k, v in models["providers"].items()))
        if models.get("pricing"):
            add("- priced: " + ", ".join(models["pricing"]))
        if models.get("options"):
            add("- options: " + "; ".join(f"{k} {v}" for k, v in models["options"].items()))
        add("")

    # --- Evals ----------------------------------------------------------
    cases = getattr(app, "_evals", [])
    if cases:
        add(f"## Evals ({len(cases)}; run with `webcortex eval`)")
        for c in cases:
            expects = ", ".join(c.expect) + (", check()" if c.check else "") or "completes"
            add(f"- **{c.name}** → {c.target}: {c.description or expects}")
        add("")

    tracing = m.get("tracing") or {}
    if not tracing.get("enabled", True):
        add("Tracing is off (app.tracing(enabled=False)): run results carry no trace_id.")
        add("")

    add(CHEATSHEET.rstrip())
    return "\n".join(lines) + "\n"


def _args(schema: dict | None) -> str:
    if not schema or not isinstance(schema, dict):
        return ""
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    out = []
    for name, spec in props.items():
        typ = _type_of(spec)
        out.append(f"{name}: {typ}" if name in required else f"{name}?: {typ}")
    return ", ".join(out)


def _type_of(spec: Any, depth: int = 0) -> str:
    if not isinstance(spec, dict) or depth > 6:
        return "any"
    null = "|null" if spec.get("nullable") else ""
    if "enum" in spec:
        values = spec["enum"]
        shown = "|".join(json.dumps(v) for v in values[:6]) + ("|…" if len(values) > 6 else "")
        return shown + (null if None not in values else "")
    options = spec.get("anyOf") or spec.get("oneOf")
    if isinstance(options, list) and options:
        return "|".join(_type_of(o, depth + 1) for o in options) + null
    t = spec.get("type")
    if t == "array":
        if isinstance(spec.get("prefixItems"), list):
            return "[" + ", ".join(_type_of(i, depth + 1) for i in spec["prefixItems"]) + "]" + null
        return f"{_type_of(spec.get('items'), depth + 1)}[]{null}"
    if t == "object" and spec.get("properties"):
        return "{" + _args(spec) + "}" + null
    if isinstance(t, list):
        return "|".join(t)
    return (t or "any") + null


def _short(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def _derive_tool_name(method: str, path: str) -> str:
    verb = {"GET": "get", "POST": "create", "PUT": "update", "PATCH": "update", "DELETE": "delete"}.get(method, method.lower())
    parts = [verb]
    for seg in path.split("/"):
        if not seg:
            continue
        if seg.startswith("{") and seg.endswith("}"):
            parts += ["by", _tool_word(seg[1:-1].lstrip("*"))]
        else:
            parts.append(_tool_word(seg))
    return "_".join(parts)


def _tool_word(seg: str) -> str:
    """Mirrors `manifest::tool_word`: only characters every provider accepts."""
    return "".join(c if (c.isascii() and c.isalnum()) or c == "_" else "_" for c in seg)
