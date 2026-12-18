# Models and token economy

The cost of an agent system is decided by three things: which model answers
each call, how much context each call carries, and how many calls are
made. WebCortex gives each a declaration.

---

## Aliases: name the tier, not the model

```python
app.models(
    default="claude-opus-5-5",
    fast="claude-haiku-5-5",
    local="ollama/qwen3.5:9b",
)
```

Anywhere a model is named — `app.agent(model=...)`, `@app.behaviour(model=...)`,
`ctx.ask(model=...)`, a flow's `classify_with` — an alias resolves here. Both
`default` and `fast` have built-in values, so an app that never calls
`app.models` still works.

The habit this enables is the single largest token lever there is: **judgement
uses `default`, classification and extraction use `fast`**, and moving a
workload to a cheaper or local model is one edit.

```python
@app.behaviour("triage", tools=["list_tickets", "update_tickets"], model="fast")
def triage(ctx, input):
    tickets = ctx.call("list_tickets", limit=50)
    verdicts = ctx.ask_many(                               # fast model, 50 prompts, one wait
        [f"Classify: {t['body']}" for t in tickets],
        schema={"type": "object", "properties": {"urgent": {"type": "boolean"}}},
    )
    ...
```

---

## Providers: two wire formats, chosen by prefix

WebCortex is deliberately not a universal LLM abstraction. It speaks exactly
two wire formats, each implemented properly, and a model name picks one by
prefix:

| Name | Provider | Needs |
|---|---|---|
| `claude-*` or `anthropic/<model>` | Anthropic Messages | `ANTHROPIC_API_KEY` |
| `gpt-*` or `openai/<model>` | OpenAI Chat Completions | `OPENAI_API_KEY` |
| `ollama/<model>` | Ollama, over its OpenAI-compatible endpoint | nothing; `OLLAMA_HOST` to override `http://127.0.0.1:11434` |
| `<name>/<model>` | a provider you declared | as declared |

The OpenAI Chat Completions format is what Ollama, vLLM, LM Studio, Groq,
OpenRouter and OpenAI itself all speak, so one implementation covers local
models and most hosted ones:

```python
app.provider("groq", base_url="https://api.groq.com/openai/v1", api_key_env="GROQ_API_KEY")
app.provider("lab",  base_url="http://gpu-box:8000/v1")          # vLLM, no key
app.models(fast="groq/llama-3.3-70b-versatile", local="lab/qwen3.5:32b")
```

Internally every conversation is kept in one canonical shape (Anthropic's
content blocks); the OpenAI provider translates at its boundary in both
directions. Sessions, the audit trail and compaction never see a
provider-specific structure, and a session started on one model can continue
on another.

Anything a provider supports that has no keyword here (`seed`, `top_p`,
`keep_alive`, `response_format`, `thinking`, …) is passed through with
`options=` on an agent or behaviour, or `app.request_options(provider, ...)`
for every call to a provider. See [Request options](request-options.md).

A transient failure — a refused connection, or 408, 409, 429, 500, 502, 503,
504 or 529 — is retried twice, after 0.25 s and 0.5 s (or the provider's
`retry-after`, when it is 10 s or less), as the official SDKs do. A timeout
is not retried. What fails after that is reported with the provider's status
and its own words, even when the body is HTML from a proxy (WC304).

### Local models

```bash
ollama pull qwen3.5:9b
```

```python
app.models(fast="ollama/qwen3.5:9b")
```

That is the whole setup. Structured output (`ctx.ask(schema=...)`, flow
routing) is requested through a forced tool call, which hosted providers
honour (the newest Claude models are asked instead; see
[Claude models](#claude-models)); smaller local models often answer in text
instead, so the runtime recovers JSON from prose and code fences before
reporting a failure. In
practice a 9B model is a dependable classifier, and running fifty
classification leaves on it costs nothing.

Most current local models think before they answer, and through Ollama they
do so by default: a 4B model takes 20 to 50 seconds per call and sometimes
spends its whole `max_tokens` deliberating. Tell it not to:

```python
app.agent("monitor", model="ollama/qwen3.5:4b", reasoning="none", max_tokens=200, ...)
```

`reasoning` takes `none`, `low`, `medium` or `high` and is sent as
`reasoning_effort` on the OpenAI wire format (Ollama, vLLM, LM Studio, OpenAI
itself). With `none`, the same 4B model answers a yes-or-no question about a
camera frame in about a second. The Anthropic provider ignores the setting.

An app that declares agents but sets no hosted key still boots; a run that
needs a missing key fails with a message naming the variable, and everything
else keeps serving.

---

## Claude models

The current lineup, by its Claude API IDs (verified against the Claude docs' models overview,
November 2026):

| Model | ID | Notes |
|---|---|---|
| Claude Fable 5.2 | `claude-fable-5-2` | demanding reasoning and long-horizon agentic work |
| Claude Opus 5.5 | `claude-opus-5-5` | the default recommendation for most workloads |
| Claude Sonnet 5.5 | `claude-sonnet-5-5` | speed and intelligence |
| Claude Haiku 5.5 | `claude-haiku-5-5` | high-volume classification, extraction and routing |

Claude Mythos 5.2 and 5.1 (`claude-mythos-5-2`, `claude-mythos-5-1`) are limited availability.
Earlier models keep working by their IDs (`claude-opus-5`, `claude-sonnet-5`, `claude-haiku-4-5`,
…). Since 2.11 the built-in tiers are `default = claude-opus-5-5` and `fast = claude-haiku-5-5`
(through 2.10 they were `claude-opus-5` and `claude-haiku-4-5`); name them in `app.models(...)`
to pin others. WebCortex keeps no model list beyond the one fact below, and no prices.

**Forced tool use.** Opus 5.5, Sonnet 5.5, Fable 5.1/5.2 and Mythos 5.1/5.2 refuse a forced
`tool_choice` with a 400. Structured output (`output=`, `ctx.ask(schema=...)`, a flow's
classifier) forces a tool, so on those models the runtime asks instead: `tool_choice: auto`, an
instruction, `strict: true` when the schema allows it, one more ask if the model answers in text,
then `WC329`. A model that answers a forced call with that 400 and is not on the list is retried
unforced and remembered. See [Structured output](structured-output.md#models-that-refuse-forced-tool-use).

**Sampling parameters.** Opus 4.7 and later, Sonnet 5 and later, Fable and Mythos accept only the
default sampling: `temperature`, `top_p` and `top_k` are a 400 on every call. `webcortex check`
warns (`model.sampling_rejected`) when an agent or behaviour sets one for such a model.

### Refusals and server-side fallback

The Fable, Opus 5/5.5, Sonnet 5.5 and Haiku 5.5 models can decline a request: an HTTP 200 with
`stop_reason: "refusal"` and a `stop_details.category` (`cyber`, `bio`, `frontier_llm`,
`reasoning_extraction`, `general_harms`). The runtime never takes a refusal for an answer: an
agent run fails with `WC328` and the category in its last step's error, `ctx.ask` raises
(`e.code == "WC328"`, `e.category`), and a refused flow classifier fails the flow. Its tokens are
still charged.

On the Claude API the request can be retried on a recommended model by the API itself. That
needs a beta header and a body field, which an agent sends with `betas=` and `options=`:

```python
app.agent(
    "desk",
    model="claude-opus-5-5",
    betas=["server-side-fallback-2026-07-01"],
    options={"fallbacks": "default"},
)
```

`fallbacks: "default"` lets the API pick the fallback by refusal category; the explicit form is
`options={"fallbacks": [{"model": "claude-opus-4-8"}]}`. The answer then comes from the fallback
model; the ledger still files the call under the model the agent named, and every attempt in
`usage.iterations`, the declined one included, is charged to the budget. The `fallback` block the
API puts in the content is replayed where it appeared, as the API requires. Haiku 5.5 has no
server-side fallback.

`betas` is a list of beta names sent as the `anthropic-beta` header, for any Anthropic beta (a
compaction or task-budget beta works the same way, with its body fields in `options`). It is
refused at boot on an agent whose model another provider serves, each name must be `[a-z0-9-]`
(so no value can break out of the header), it is part of a cassette's fingerprint, and
`GET /_webcortex/agents` lists it.

### The API version

The Anthropic provider sends `anthropic-version: 2023-06-01`. API version `2026-10-21` exists;
WebCortex reads its responses the same way, but it refuses `temperature`, `top_p` and `top_k` on
every model, even at their defaults, so moving the default would turn every app that sets
`temperature=` into a stream of 400s. It is opt-in:

```bash
export WEBCORTEX_ANTHROPIC_VERSION=2026-10-21     # the built-in provider
```

```python
app.provider("gw", base_url="https://gateway.example", kind="anthropic",
             api_key_env="GW_KEY", api_version="2026-10-21")   # one declared provider
```

A declared provider without `api_version` follows the environment variable. A value that is not
`YYYY-MM-DD` is refused: at declaration for `api_version=`, and on every call (`WC101`, and by
`webcortex doctor`) for the variable. Under `2026-10-21` a call that would send a sampling
parameter fails before it is sent, with `WC101` naming the agent. Its other Messages changes (no
`document` block in an assistant turn, no `citations` on user text) concern blocks WebCortex
never writes.

---

## Prompt caching

On Anthropic, `cache=True` (the default on every agent) marks the system
prompt and the tool definitions as cacheable. Both are identical on every step
of a run, which is exactly the shape caching rewards: from the second step on,
that part of the input is billed at the cache-read rate rather than the input
rate. Context providers ride along, because they are part of the system
prompt.

The usage record separates the kinds:

```json
{"input_tokens": 1204, "cache_read_tokens": 18410, "cache_write_tokens": 0,
 "output_tokens": 611, "steps": 6, "tool_calls": 4}
```

On OpenAI-compatible endpoints the runtime reports `cached_tokens` where the
server provides them; nothing is requested, because nothing needs to be.

---

## Budgets

Every model-backed thing has a `token_budget`, enforced by the runtime before
each call — and in v2 the budget of the outermost run is **shared by
everything it calls**:

```python
app.agent("editor", tools=["researcher", "writer"], token_budget=100_000)
app.flow("briefing", pipeline=["researcher", "writer"], token_budget=150_000)
```

A run that exhausts its own budget or the tree's stops with
`budget_exhausted`; the result reports both `usage.total_tokens` (this run)
and `usage.tree_tokens` (everything under it). See
[Budgets compose](orchestration.md#budgets-compose).

Behaviours can read their spend mid-run and adapt:

```python
if ctx.usage["tree_tokens"] > 80_000:
    model = "fast"
```

---

## Concurrency: fewer waits, not fewer tokens

`ctx.ask_many` and `ctx.gather` do not reduce tokens — every prompt is still
sent — but they collapse a loop of round trips into one wait, which is the
difference between a triage that takes a minute and one that takes three
seconds. On a free-threaded interpreter the leaves run genuinely in parallel;
on any build the model calls are concurrent, because they are I/O.

```python
verdicts = ctx.ask_many(prompts, schema=..., model="fast", concurrency=8)
rows     = ctx.gather(("get_orders", {"id": 1}), ("get_orders", {"id": 2}))
```

Each item is one step, so `max_steps` still bounds the total.

---

## The ledger

Every provider call is charged to an in-process ledger, keyed by what made it
and which model answered:

```console
$ curl localhost:8000/_webcortex/usage -H "x-api-key: $ADMIN"
```

```json
{
  "runs": 41,
  "totals": {"calls": 188, "input_tokens": 412300, "output_tokens": 58211,
             "cache_read_tokens": 1203400, "cache_write_tokens": 21000},
  "by_model": {"claude-opus-5": {...}, "ollama/qwen3.5:9b": {...}},
  "by_caller": {"agent:front_desk": {...}, "behaviour:triage": {...}, "flow:desk": {...}},
  "estimated_cost_usd": null,
  "priced_cost_usd": 3.18,
  "unpriced_models": ["ollama/qwen3.5:9b"]
}
```

Cost is computed only from prices you declare, because prices change and a
stale number is worse than none:

```python
app.pricing("claude-opus-5", input_per_mtok=5, output_per_mtok=25,
            cache_read_per_mtok=0.5, cache_write_per_mtok=6.25)
```

`estimated_cost_usd` is a number only when every model that spent anything
has a price; otherwise it is `null` and `priced_cost_usd` shows the part that
could be computed. A local model with no declared price is unpriced, not free
— declare `input_per_mtok=0` if that is what you mean.

The ledger is bounded, resets on restart, and answers "what is this app
spending, right now, on what" without a metrics pipeline. Ship the audit log
for history.

---

## A cost checklist

- [ ] Leaves that classify, extract or route use `model="fast"` — ideally a
      local model.
- [ ] Every agent, behaviour and flow has a `token_budget`; the outermost one
      is what you would be willing to pay per request.
- [ ] `tool_result_limit` is set below the default for agents that call
      `list_*` tools.
- [ ] Long-running or session-backed agents have a `context_window`.
- [ ] Context providers use `LIMIT` and a small `max_chars`.
- [ ] `webcortex check` shows the tools each agent actually needs — no more.
- [ ] Prices are declared, so `/usage` reports dollars.

[AI-native development :material-arrow-right:](ai-development.md){ .md-button .md-button--primary }
