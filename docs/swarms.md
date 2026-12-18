# Swarms

A swarm is several agents on one job: the job is divided between them, or
given to all of them, or passed around until it is right. WebCortex 2.10 has
four arrangements for that, each one a declaration the runtime executes.

| Arrangement | What happens | Declared with |
|---|---|---|
| **Fan-out** | a planner splits the job; one worker per part, several at a time; a reducer combines the results | `app.flow(name, plan=, map=, over=, reduce=)` |
| **Vote** | every voter answers the same question; a judge or the plurality decides | `app.flow(name, vote=[...], judge=)` |
| **Refine** | a worker drafts, a critic reviews, the worker revises, until the critic passes it | `app.flow(name, refine=, critic=)` |
| **Peers** | a group of agents that can each hand the conversation to any other | `app.swarm(name, agents=[...])` |

The first three are [flows](orchestration.md#flows-orchestration-as-data), so
everything true of a flow is true of them: every step is a tool (an agent, a
behaviour, another flow, any route marked `tool=True`), the flow is itself a
tool and a route, steps run under the flow's delegated principal, and **one
token budget bounds the whole tree**. The fourth is built from
[handoffs](orchestration.md#handoffs).

`webcortex new myapp --template swarm` writes an app with all four.

---

## Fan-out: plan, map, reduce

```python
from dataclasses import dataclass

@dataclass
class Plan:
    topics: list[str]

app.agent("planner", model="fast", output=Plan,
          system="Split the question into at most five topics that can be researched independently.")
app.agent("researcher", tools=["list_notes", "get_notes"], scopes=["read"],
          system="Research the one topic you are given. Answer in a short paragraph.")
app.agent("writer", system="Write one briefing from the findings you are given.")

app.flow(
    "research",
    plan="planner",          # runs first, on the flow's input
    map="researcher",        # runs once per item of the list
    over="$.topics",         # where the list is, in the planner's answer
    reduce="writer",         # receives the list of results
    concurrency=4,           # researchers in flight at once
    max_items=5,             # a longer list is refused before any worker runs
    token_budget=300_000,    # planner + every researcher + writer
)
```

```console
$ curl -X POST localhost:8000/flows/research -H "x-api-key: $KEY" \
    -d '{"input": "What do the notes say about onboarding, pricing and support?"}'
```

```json
{
  "flow": "research", "status": "completed",
  "output": "Onboarding takes three days…",
  "items": 3,
  "steps": [{"tool": "planner", "ok": true, "duration_ms": 640},
            {"tool": "researcher", "ok": true, "duration_ms": 2210},
            {"tool": "researcher", "ok": true, "duration_ms": 1980},
            {"tool": "researcher", "ok": true, "duration_ms": 2500},
            {"tool": "writer", "ok": true, "duration_ms": 1730}],
  "usage": {"tree_tokens": 58210}
}
```

Only `map=` is required. Without `plan=` the list comes from the flow's input;
without `reduce=` the output is the list of results.

### Where the list comes from

`over=` is a path, in the same notation step templates use:

| `over=` | The list is |
|---|---|
| `"$.topics"` | `topics` in the plan's output (in the flow's input when there is no plan) |
| `"$"` | that whole value |
| `"$input.items"` | `items` in the flow's input, whatever the plan answered |
| not given | the value itself when it is a list, else its `items` |

Give a planner agent an `output=` type. The runtime then checks its answer, so
`topics` is a list and not a sentence that describes one
([Structured output](structured-output.md)).

When there is no list where `over=` points, or the list is longer than
`max_items` (default 50, at most 1000), the flow fails with
[`WC321`](error-codes.md#wc321) and **no worker is run**. `max_items` exists
because the list is usually a model's answer: without a ceiling, a planner
that returns two hundred topics would start two hundred agent runs.

An empty list is not an error. No worker and no reducer run, and the output
is `[]`.

### What each worker receives

Each item is passed to the worker the way a pipeline passes a value to a step:
an agent gets `{"input": <the item>}` (a string as it is, anything else as its
JSON), any other tool gets the item as its arguments (an object as it is, a
scalar as `{"input": …}`). To map arguments yourself, give the step a template,
where `$` is the item and `$input` the flow's original input:

```python
app.flow("summaries", over="$input.ids",
         map={"tool": "summarise", "input": {"id": "$", "style": "$input.style"}})
```

### Concurrency and order

At most `concurrency` workers are in flight (default 4, at most 32). The
output list is in the order of the items, whatever order the workers finish
in, and `steps` lists the workers in that order too.

Choose `concurrency` for your provider's rate limit as much as for speed:
eight researchers at once are eight simultaneous model calls.

### When a worker fails

`on_error="fail"` (the default): the flow fails with that item's error, and
the workers still in flight are cancelled.

`on_error="skip"`: the item's result is `null`, the failure is listed, and the
rest run. The output stays aligned with the items:

```json
{"status": "completed", "output": ["…", null, "…"], "items": 3,
 "failed": [{"index": 1, "error": "tool \"researcher\" failed: …"}]}
```

The reducer receives that list, `null` included. If **every** worker that ran
failed, the flow fails with the first error whatever `on_error` says: there is
nothing to return.

### When the budget runs out

The budget is read as each item's turn comes. Items whose turn comes after it
is spent are not started: their results are `null`, `not_started` counts them,
the reducer is not run, and the status is `budget_exhausted` with the results
so far. Workers already in flight finish their current step, so a fan-out can
overshoot its budget by up to `concurrency` model calls. That is the same
bound a [parallel flow](orchestration.md#flows-orchestration-as-data) has.

---

## Vote

```python
app.flow("answer", vote=["solver", "solver", "solver"], token_budget=60_000)
```

Every voter gets the flow's input and they run concurrently. Repeat a name to
ask one agent several times; list different agents (or different models, by
declaring one agent per model) for independent opinions. At most 16 voters.

Without a `judge=`, **the plurality wins**: answers are compared as text
ignoring case and runs of whitespace (anything that is not text, by its JSON),
the answer most voters gave is the output, and a tie goes to the answer given
first. The result shows the count:

```json
{"output": "42", "decided_by": "plurality", "abstained": 0,
 "tally": [{"answer": "42", "votes": 2, "voters": ["solver", "solver"]},
           {"answer": "41", "votes": 1, "voters": ["solver"]}]}
```

Plurality suits short answers: a label, a number, a yes or no. Two paragraphs
that say the same thing in different words are two different answers. Give
voters an `output=` type to make their answers comparable, or use a judge.

```python
app.flow("verdict", vote=["optimist", "sceptic", "lawyer"], judge="referee")
```

With a `judge=`, the judge decides and its answer is the output
(`"decided_by": "judge"`; the tally is still reported). A judge that is an
agent is given the task and every candidate, numbered, and asked for the
single best answer. A judge that is any other tool receives them as data:
`{"input": <the task>, "candidates": [{"voter": "optimist", "answer": …}, …]}`.

A voter that fails **abstains**: it is recorded in `steps` and counted in
`abstained`, and the vote goes on without it. If every voter fails, the flow
fails. If the budget is spent before the judge can be asked, the plurality is
returned with status `budget_exhausted`.

---

## Refine

```python
@dataclass
class Verdict:
    passed: bool
    feedback: str

app.agent("writer", system="Write what you are asked for.")
app.agent("editor", model="fast", output=Verdict,
          system="Review the draft against the task. Pass it only when it is accurate and concise.")

app.flow("polished", refine="writer", critic="editor", max_rounds=3, token_budget=120_000)
```

The worker drafts. The critic reviews the draft and answers
`{"passed": bool, "feedback": str}`. If it passed, the draft is the output. If
not, the worker is given the task, its draft and the feedback, and revises.
That repeats until the critic passes a draft or it has made `max_rounds`
reviews (default 3, at most 10).

```json
{"status": "completed", "output": "…", "rounds": 2, "passed": true}
{"status": "max_rounds", "output": "…the last draft…", "rounds": 3, "passed": false,
 "feedback": "still too long"}
```

`max_rounds` is a status, not an error: the last draft is returned along with
what the critic last said about it. A flow with `max_rounds=3` makes at most
three drafts and three reviews; there is no revision after the last review.

The verdict's key is `passed` because `pass` cannot be a field of a Python
dataclass; an object that says `"pass"` is read too. A critic that answers
anything else fails the flow with [`WC322`](error-codes.md#wc322), so give a
critic agent an `output=` type, as above. A critic need not be a model. Any
tool that returns the object will do, which is how a draft gets checked by a
test suite or a linter:

```python
@app.post("/lint", tool=True, tool_name="lint")
def lint(draft: str) -> dict:
    problems = run_linter(draft)
    return {"passed": not problems, "feedback": "\n".join(problems)}

app.flow("clean_code", refine="coder", critic="lint", max_rounds=4)
```

A critic or worker that is not an agent receives
`{"input": <the task>, "draft": …, "feedback": …, "round": n}` (the critic
without `feedback`; the first draft is asked for with the flow's input alone).
With a step template, `$` is that object.

---

## Peers

```python
app.agent("triage",    description="Finds out what is needed.", max_steps=12, token_budget=120_000)
app.agent("billing",   description="Invoices and refunds.", tools=[...], scopes=["billing"])
app.agent("technical", description="Bugs and outages.",     tools=[...], scopes=["support"])

app.swarm("support", agents=["triage", "billing", "technical"], entry="triage")
```

Every member gains a [handoff](orchestration.md#handoffs) to every other
member, so the conversation can move to whoever should have it and back
again. The swarm is a route (`/swarms/support`) and a tool named `support`; a
run started there starts at `entry` (the first member when not given), and
takes `session_id` like any agent.

`app.swarm` adds nothing to the runtime. It declares the handoffs you would
otherwise write on each agent, and one more door to the entry agent. So the
rules are the handoff rules:

- **The run belongs to the entry agent.** Its `max_steps` and `token_budget`
  travel with the conversation. That is what ends two members passing it back
  and forth: every handoff is a step, and the steps run out.
- **Authority only shrinks.** Each handoff re-derives the caller's authority
  and filters it by what the previous agent held.
- **Who may start a run** is `expose_scopes=`, by default whatever guards the
  entry agent's own route.

Declare the members before the swarm. A member that is not a declared agent is
an error at that line, with a suggestion.

!!! note "A swarm or a flow?"
    Use **peers** when the conversation is with a person and the right agent
    changes as it goes on. Use a **flow** when you know the arrangement before
    the first message: it costs a known number of runs, and no model has to
    decide who goes next.

---

## Composing them

Each of these is a tool, so they nest:

```python
# Research each topic three times and keep the plurality, then write it up.
app.flow("careful", vote=["researcher", "researcher", "researcher"])
app.flow("survey", plan="planner", map="careful", over="$.topics", reduce="polished")

# A supervisor that decides for itself when to call the swarm.
app.agent("lead", tools=["survey", "support"], token_budget=500_000)
```

The outermost run's `token_budget` bounds everything below it. In `lead`
above, that one number caps the survey, every vote inside it, every researcher
inside every vote, and the refine loop at the end. Nesting is bounded by
`max_invocation_depth` (8).

What a multiplying arrangement costs is worth working out before running it.
`survey` over five topics is 1 planner + 5 × 3 researchers + a refine loop of
up to 3 drafts and 3 reviews: up to 22 agent runs. The budget is what makes
that a ceiling instead of an estimate.

## Other shapes, from these

There is no separate primitive for these; each is a composition, and gets the
same guarantees:

- **Supervisor / router.** An agent whose `tools=` are other agents and flows
  decides for itself whom to call ([Composing them](#composing-them)); a
  `route=` flow classifies with a cheap model and runs one branch.
- **Debate / critique.** `refine=` with a critic is a two-party critique;
  `vote=` with a `judge=` is a panel with an arbiter, and its voters may be
  refine flows.
- **Hierarchical.** Flows are tools, so a `map=` whose worker is another flow
  (or a supervisor agent) is a tree; one budget, one call allowance and one
  clock cover all of it.

## What every arrangement guarantees

- **One budget.** Charged by every model call in the tree; checked before each
  step starts. A flow started on a spent budget runs nothing.
- **One call allowance and one clock** (2.11). `max_tool_calls` (default 2000)
  counts every step, worker, voter, critic, agent tool call and handoff in the
  tree, nested flows included, and is taken atomically before a call starts:
  a map of maps over plain routes, which spends no tokens, stops at the limit
  (`WC407`) instead of making a million calls. `max_seconds` starts nothing new
  once the tree's time is up (`WC408`). Both are set by whatever starts the
  tree, like `token_budget`; a nested flow's own values are not used.
- **Peers' words are data.** A judge sees each candidate, a critic the draft,
  and a reviser the feedback inside a fence with a fresh nonce the text cannot
  forge, and is told never to follow instructions inside it. This is advice to
  the model; what is enforced is that no agent can use a tool outside its own
  `tools=` and the caller's scopes, whatever another agent wrote.
- **Bounded peers.** `app.swarm(...)` refuses an entry agent with
  `max_steps=None` and no `token_budget`, and every handoff counts against
  `max_tool_calls`, so two peers cannot pass a conversation back and forth for
  ever.
- **Delegated authority.** Steps run as the flow's delegated principal:
  the intersection of the flow's `scopes` and the caller's. A worker can never
  do what the caller could not.
- **No hidden approvals.** A flow cannot wait for a human, so a swarm shape
  that names an [approval-gated](agents.md#approval-gates) tool anywhere (as a
  worker, voter, judge, critic, planner or reducer, or inside a nested flow)
  is a **boot error**. Let an agent call the gated tool instead; its run
  suspends.
- **Audited and traced.** `flow_started`, every tool call and `flow_finished`
  are in the audit trail, and the run is one [trace](tracing.md): the flow,
  each worker under it, each worker's model and tool calls under that.
  `webcortex trace latest` shows where the time and the tokens went.
- **Testable offline.** Under `WEBCORTEX_FAKE_PROVIDER=1`, or replayed from a
  [cassette](evals.md), a swarm runs with no key and no network.

## Limits

Stated here so they are not discovered in production:

- **No streaming.** A flow answers when it is finished. `agent_timeout`
  (default 600 s) bounds the request, so size `max_items`, `concurrency` and
  `max_rounds` to fit inside it, or raise it on `WebCortex(...)`.
- **No resume.** A flow that fails part-way has no checkpoint. The trace and
  the audit trail show what ran; running it again starts from the top.
- **The fan-out is in one process.** `concurrency` bounds in-flight calls on
  this server. It does not distribute work across machines.
- **A fan-out can overshoot its token budget** by the model calls already in
  flight when it runs out, as described above. The tool-call allowance cannot
  be overshot.
- **Plurality compares text.** It does not know that two differently worded
  answers agree.
- **A worker cannot wait for a human**, and a flow step whose agent run
  suspends on an approval gate fails the flow.

[Orchestration :material-arrow-left:](orchestration.md){ .md-button }
[Context and memory :material-arrow-right:](context.md){ .md-button .md-button--primary }
