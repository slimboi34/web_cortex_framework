# Secure agents with your own AI API

WebCortex runs agents for you (`app.agent`, `@app.behaviour`, `app.flow`, `app.swarm`), and it
can also hand its tools to a model loop you run yourself with the official Anthropic or OpenAI
SDK. Either way the same rules hold: the caller's scopes, the approval gate, the audit log,
result hygiene, and limits on what one request may spend. This page is the short path to both,
and the list of what is enforced (2.11).

## One line to a model API

```python
app = WebCortex("desk")
app.models_from_env()
```

`models_from_env()` points the `default` and `fast` tiers at the first API the environment has
a key for:

| Set | Tiers |
|---|---|
| `ANTHROPIC_API_KEY` | `claude-opus-5-5` and `claude-haiku-5-5` (or `WEBCORTEX_MODEL` / `WEBCORTEX_FAST_MODEL`) |
| `OPENAI_API_KEY` (+ `OPENAI_BASE_URL` for any OpenAI-compatible API) | `openai/$WEBCORTEX_MODEL` |
| `OPENROUTER_API_KEY` | `openrouter/$WEBCORTEX_MODEL` (declares the `openrouter` provider) |
| `OLLAMA_HOST` | `ollama/$WEBCORTEX_MODEL`, no key |

It returns what it chose (`{"provider", "default", "fast", "key_env"}`) and never a key: keys
stay in the environment and are read by the runtime when a call is made. WebCortex keeps no
list of other providers' model names, so outside Claude `WEBCORTEX_MODEL` is required.

**Keys travel only over TLS.** A base URL must be `https://`, or `http://` to this machine
(`localhost`, `127.0.0.1`, `::1`, for a local Ollama, vLLM or LM Studio). A key that would go
over plain http to another host is refused, at declaration and again when the runtime builds
its providers: `WC111`. `app.provider(..., allow_insecure=True)` lifts that for a network you
trust; a keyless endpoint (an Ollama on your LAN) needs nothing. Provider requests also never
follow redirects (a 3xx is an error naming the status), responses are read up to 32 MiB, an
upstream error message is cut to 500 characters, and a key an upstream quotes back is masked.
The values of `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and every declared provider's
`api_key_env` are registered with the result hygiene, so a tool that echoes its environment
cannot hand one to a model, a trace or a caller.

## Your SDK loop, this app's checks

```python
from anthropic import Anthropic

client = Anthropic()  # your key, your client
with app.agent_tools(scopes=["read"], read_only=True) as tools:
    messages = [{"role": "user", "content": "What changed in note 3?"}]
    while True:
        reply = client.messages.create(
            model="claude-opus-5-5", max_tokens=4096,
            system=tools.system_note or None,
            tools=tools.tool_schemas("anthropic"), messages=messages,
        )
        messages.append({"role": "assistant", "content": reply.content})
        if reply.stop_reason != "tool_use":
            break
        messages.append({"role": "user", "content": tools.execute_tool_calls(reply.content)})
```

With the OpenAI SDK, `tools.tool_schemas("openai")` gives `{"type": "function", ...}` entries,
and `tools.execute_tool_calls(message)` takes the assistant message (its `tool_calls`) and
returns one `{"role": "tool", "tool_call_id", "content"}` per call. `"mcp"` gives the MCP shapes.
Calls may be dicts or SDK objects. One call at a time: `tools.execute_tool_call(block)`.

`app.tool_schemas(format, **kw)` and `app.execute_tool_call(call, **kw)` are the same thing
without the `with` block: the tool set for those keywords is built once and kept.

### What `agent_tools` enforces

Every call runs through the app built in this process, the path the MCP server and the agent
CLI use:

- **Who is calling.** `scopes=[...]` (an explicit grant), or `key=` / `token=` checked by the
  app's own authenticator. Tools outside the caller's scopes are not offered and not run. The
  environment is never read for this.
- **Least privilege.** `allow=[names]` is an allowlist; `read_only=True` offers only tools
  marked read-only. Operator built-ins (`webcortex_status` …) are offered only when named.
- **Approval.** An approval-gated tool is never offered and is refused (`WC314`): nothing here
  can approve it. Gated tools run only from an agent run a human approves.
- **Destructive tools.** A tool that is destructive (or not declared either way) runs only when
  `confirm(name, arguments)` returns true; without `confirm=` it is refused (`WC327`).
- **A cap.** `max_tool_calls` (default 200) per tool set (`WC407`).
- **Arguments.** Not an object: refused (`WC317`).
- **Results.** Declared secrets and model keys masked, invisible characters removed, output
  schemas checked (`WC326`), size caps applied. A result from an open-world or `untrusted=` tool
  is fenced, `[untrusted content from <tool>: begin <nonce>] … [end <nonce>]`, with a nonce the
  content cannot forge; `tools.system_note` is a line for your system prompt saying what the
  fence means.
- **Audit and rate limits** as for MCP.

A refused or failed call is a result with `is_error` and a coded error, never an exception: the
model reads it and can do something else.

## Agents WebCortex runs

`app.agent(...)` is least-privilege by construction: `tools=[...]` is its allowlist, `scopes` is
what it may use (intersected with the caller's), `approval="required"` tools suspend the run for
a human, `max_steps` bounds model turns and `token_budget` tokens. 2.11 adds:

- **Whole-tree limits**, set by whatever starts the tree (an agent, a flow or a behaviour), as
  `token_budget` is: `max_tool_calls` (default 2000) counts every flow step, agent tool call,
  handoff and `ctx.call` in the tree together (`WC407`); `max_seconds` stops anything new from
  starting once the tree's time is up (`WC408`). A run that hits one ends `budget_exhausted` with
  the code that says which.
- **Untrusted results fenced for the model** in the agent loop too, as MCP fences them, and the
  agent told what the fence means.
- **Hygiene in the loop.** A tool result is cleaned before it reaches the provider or the run's
  steps, as on every surface.

Per-user rate limits apply to agent routes as to every route: `app.rate_limit(...)` buckets by
principal (by IP for anonymous callers), and an agent WebSocket charges each turn.

## Injection hygiene

What the runtime guarantees and what it only advises:

| | Guaranteed | Advised to the model |
|---|---|---|
| A tool result cannot widen permissions | yes: scopes are the caller's ∩ the agent's, checked on every call | |
| A tool result cannot approve a gated tool | yes: only `POST /_webcortex/approvals/{id}` approves | |
| A peer's output cannot give another agent tools | yes: each agent has its own `tools=` | |
| Open-world results are data | | the fence and the note |
| A voter's, drafter's or critic's words are data to the next agent | | each is fenced in the judge, critic and reviser prompts |
| Structured output matches its schema | yes: `output=` is validated by the runtime (`WC318`) | |

## Testing it offline

- `WEBCORTEX_FAKE_PROVIDER=1` answers every model call deterministically, for tests.
- `app.eval(...)` with `webcortex eval --record` then replays recorded responses: no key, no
  tokens, the tools still run for real ([Evals](evals.md)).
- `webcortex.testing.MCPTestClient` and `app.agent_tools(...)` run in-process with no port and
  no model: a test can feed `execute_tool_calls` the blocks a model would have sent.
