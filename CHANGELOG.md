# Changelog

Notable changes per release. Versions follow [semantic versioning](https://semver.org); before 2.0, minor
bumps could contain breaking changes.

## [2.11.1] — 2026-12-28

Fixes for Windows, found while running the shared code's full suite there for the first time.
Nothing changes on macOS or Linux.

### Fixed

- **`webcortex new` wrote starters that didn't run on Windows.** Files were written in the
  system code page (cp1252), so an `api.py` holding an em dash failed with
  `SyntaxError: (unicode error) 'utf-8' codec can't decode byte 0x97`. Starters, the
  TypeScript client (`webcortex typegen`) and `webcortex evolve --out` are now written as UTF-8.
  To repair an app made by an earlier version, save its files as UTF-8 or run `webcortex new`
  again.
- **`app.files(...)` couldn't list a folder on Windows.** `list()`, and `exists()` or
  `resolve()` on a folder, were refused with "Permission denied" (Windows can't open a
  directory). The guard core is shared with Jongo 0.9.0, byte for byte (`core_sha256` in
  `tests/agent_security_vectors.json`).

### Known limits

- With an SQLite older than 3.41, a tool server's read-only SQLite connection refuses
  `SELECT * FROM pragma_table_info(...)`; `PRAGMA table_info(...)` works.

## [2.11.0] — 2026-12-18

2.11.0 releases three lines of work that were built beside 2.10.0 (swarms) and had not shipped,
plus a security review of 2.10.0 and a way to drive WebCortex with your own AI API:

- **Your AI API, securely** (new): `app.models_from_env()` in one line; `app.agent_tools()`,
  `tool_schemas(format=)` and `execute_tool_call()` to hand this app's tools to an Anthropic or
  OpenAI SDK loop you run, through the same checks as MCP; whole-tree `max_tool_calls` and
  `max_seconds` beside `token_budget`; untrusted results fenced and cleaned in the agent loop.
- **Agent surfaces**: MCP 2026-07-28 and the `initialize` handshake over HTTP and stdio, the
  agent CLI, `webcortex mcp list|call|config|install`, starters `-t mcp|cli|tool-server`, and
  secure standalone tool servers (`ToolServer`) sharing a guard core with Jongo.
- **The native bridge**: the per-request path between Rust and Python handlers in Rust;
  measured in its own session, small Python routes ran within 1.1–1.5x of a native route
  (2.9.1: 3.5–4.6x). Figures and method below.

### Upgrade notes

Read these first; each changes what an existing app does.

1. **Every request tree has a tool-call allowance**, `max_tool_calls=2000` by default, set on
   the agent, flow or behaviour that starts the tree: every flow step, agent tool call, handoff
   and behaviour `ctx.call` in it counts (`WC407`). A run that reaches it ends
   `budget_exhausted`. Pass a larger number, or `max_tool_calls=None` for none.
2. **A model key is never sent over plain http to another host.** `app.provider(...,
   api_key_env=...)` with an `http://` base URL that is not localhost raises `WC111` (pass
   `allow_insecure=True` for a network you trust), and an `ANTHROPIC_BASE_URL` or
   `OPENAI_BASE_URL` like that makes the provider answer every call with `WC111`. `http://`
   to localhost, 127.0.0.1 and ::1 is unchanged, and so is a keyless endpoint.
3. **Model providers no longer follow redirects** (a 3xx is a `WC304` error naming the status)
   and read at most 32 MiB of a response (`WC305`). Point the base URL at the final address.
4. **The built-in tiers moved** to `claude-opus-5-5` (`default`) and `claude-haiku-5-5`
   (`fast`). Cassettes recorded against a built-in tier go stale once (`WC319`).
5. **What an agent's model sees of a tool result changed** in two ways: it is cleaned as every
   surface cleans it (declared secrets and the app's model keys masked, invisible characters
   removed), and a result from an open-world or `untrusted=` tool is fenced, with a line in the
   system prompt saying what the fence means. Cassettes of agents with such tools go stale once.
6. **A swarm's judge, critic and reviser prompts fence the other agents' words** (candidates,
   drafts, feedback). Cassettes of vote and refine flows with agent judges or critics go stale
   once.
7. **`app.swarm(...)` refuses an entry agent with `max_steps=None` and no `token_budget`.**
8. Codes `WC326`–`WC330` are the agent-surface codes numbered `WC321`–`WC325` on the unreleased
   2.11 branch; 2.10.0's `WC321` and `WC322` (swarms) keep their meaning.
9. The agent-surface changes listed under "Agent surfaces" below (items 18 to 22 there change
   what existing tools return over MCP and the CLI).

### Security

From an adversarial review of the 2.10.0 swarm code and the provider path, each with a
regression test:

- **High: unbounded fan-out amplification.** A map whose worker is a map (or a flow whose steps
  are flows) multiplied calls up to `max_items` per level (1,000 x 1,000 at two levels), and
  plain-route workers spend no tokens, so `token_budget` never stopped it; `concurrency` bounded
  only one level. Every call in a tree is now taken from one allowance, atomically, before it
  starts (`WC407`). Tests: `flow.rs` `a_fan_out_of_fan_outs_stops_at_the_tree_tool_call_limit`,
  `agent.rs` `concurrent_workers_cannot_take_more_calls_than_the_limit`.
- **High: the Anthropic key could follow a redirect.** Provider clients followed redirects;
  reqwest drops `Authorization` on a cross-host redirect but not `x-api-key`, so an Anthropic
  base URL (or gateway) answering 307 sent the key and the prompt to the new host. Redirects are
  no longer followed. Test: `provider.rs`
  `a_redirect_is_not_followed_so_the_key_never_leaves_the_configured_host`.
- **Medium: keys in plaintext.** A key was sent to any `http://` base URL. Now `WC111` unless the
  host is this machine (or `allow_insecure=True`). Tests: `provider.rs`
  `a_key_goes_only_over_https_or_to_this_machine`, `test_2_11_your_ai_api.py`.
- **Medium: unbounded provider responses.** A provider's body was buffered whole. Now 32 MiB,
  checked against `Content-Length` and while reading. Test: `an_oversized_body_is_refused_unread`.
- **Medium: one model turn could make any number of tool calls.** `max_steps` counts model turns;
  a response holding 2,000 `tool_use` blocks ran them all. Now bounded by `max_tool_calls`. Test:
  `a_model_that_asks_for_too_many_calls_in_one_turn_stops_at_the_tree_limit`.
- **Medium: peers that never stop.** Swarm peers pass a conversation with handoffs, which were
  not counted anywhere; with an entry agent of `max_steps=None` and no budget, two peers could
  hand off until the route timed out. Handoffs now count against `max_tool_calls`, and such a
  swarm is refused at declaration.
- **Medium: tool results reached models uncleaned.** The agent loop sent tool results to the
  provider without the hygiene every MCP and CLI result gets, and without the untrusted fence.
  Test: `an_untrusted_result_is_fenced_and_cleaned_before_the_model_sees_it`.
- **Low: a worker's output could address the next agent as instructions.** Candidates, drafts
  and feedback are fenced with a nonce in the judge, critic and reviser prompts (advice to the
  model; the enforced boundary, unchanged, is that each agent has only its own `tools=` and the
  caller's scopes).
- **Low: key and credential leakage into errors.** A key an upstream quoted back is masked, an
  upstream error message is cut to 500 characters, a connection error no longer prints the URL
  (which may hold userinfo), and the app's model keys are registered with the result hygiene,
  so traces, status and run results cannot carry one. Tests: `hardening_tests` in `provider.rs`,
  `test_a_declared_secret_never_reaches_the_model`.
- Budget accounting across threads was already exact for tokens (a saturating CAS, tested by
  `concurrent_runs_on_one_shared_budget_charge_every_token_exactly`); the token budget can still
  be overshot by model calls already in flight (documented), the call allowance cannot.
- `cargo audit` is clean with the documented exceptions in `.cargo/audit.toml`; `pip-audit`
  is clean for the docs toolchain.

### Added

- `app.models_from_env(*, environ=None) -> dict`: `default`/`fast` from `ANTHROPIC_API_KEY`,
  `OPENAI_API_KEY` (+ `OPENAI_BASE_URL`), `OPENROUTER_API_KEY` or `OLLAMA_HOST`, with
  `WEBCORTEX_MODEL` / `WEBCORTEX_FAST_MODEL`; returns what it chose, never a key.
- `app.agent_tools(*, scopes=None, key=None, token=None, allow=None, read_only=False,
  confirm=None, max_tool_calls=200) -> AgentTools` (`webcortex.agenttools`), with
  `tool_schemas(format="anthropic"|"openai"|"mcp")`, `execute_tool_call(call, *, format=None)`,
  `execute_tool_calls(calls)`, `names` and `system_note`; and the shortcuts
  `app.tool_schemas(format, **kw)` and `app.execute_tool_call(call, **kw)`. Every call goes
  through the in-process app (scopes, approval gate, output schemas, hygiene, audit, rate
  limit); gated tools are never offered, destructive ones need `confirm=`.
- `max_tool_calls` and `max_seconds` on `app.agent`, `@app.behaviour` and `app.flow`.
- `app.provider(..., allow_insecure=False)`.
- `WC111` (model endpoint refused), `WC407` (tool-call limit), `WC408` (time limit).
- docs/your-ai-api.md; "Other shapes" in docs/swarms.md (supervisor, router, debate,
  hierarchical, as compositions).

### Tests

`tests/test_2_11_your_ai_api.py` (17), Rust `agent.rs` `limits_tests` (5), `provider.rs`
`hardening_tests` (6) and two `flow.rs` tests. Locally on CPython 3.13: 2,690 Python passed
(1 xfail; 2,691 with the ported guard test), 478 webcortex-core and 13 webcortex-py Rust tests, clippy `-D warnings` clean on both
crates, `mkdocs build --strict`, `cargo audit` and `pip-audit` clean. The realtime stress tests
now run under a 120 s per-test timeout (`pytest-timeout`, in CI and the `dev` extra) that dumps
every thread's stack, so a hang fails fast and names the test.

### Fixed

Found by the first CI runs of the merged branch (the agent-surface work had never run on CI):

- The extension did not link on Windows with CPython 3.12 (`_Py_IsFinalizing` is not exported by
  python312.dll); on that target an `atexit` hook now marks interpreter exit.
- `webcortex run` failed to boot (`WC101`) on a Windows cp1252 console because the banner prints
  `⚠`, `→` and `≤`; the CLIs now replace characters the console cannot encode.
- Strict mode refused a declared `app.program(...)` on Linux with CPython 3.13+, where
  `subprocess.Popen` starts the child through `os.posix_spawn`. Fixed in the shared guard core
  (`guard/_core.py`, synced byte for byte from Jongo 0.9.0's release branch, with
  `tests/agent_security_vectors.json`'s `core_sha256`); Jongo's regression test
  `test_a_declared_program_may_be_started_by_popen_through_posix_spawn` is ported.
- `tests/test_stress_realtime.py::test_a_reconnect_storm_releases_every_subscription` failed on
  slow macOS runners (the v2.10.0 release run). Not a leak: every storm subscription is released
  before the loop ends. The test read its baseline while the previous test's stalled viewers on
  the same device were still being released, so the count later fell below it. Both tests now
  wait for the device's subscriber count to settle. A re-run of that job then hung until the
  15-minute job limit with no log left; eight concurrent local runs of the module (44 tests each)
  did not reproduce it, so the module now has the per-test timeout above, and the raw WebSocket
  connects in it a 10 s socket timeout (was 30 s, inside 60-iteration loops).

### Agent surfaces

**Agent surfaces.** One declaration is now three surfaces: a route, agent, behaviour or flow
with `tool=True` is an HTTP endpoint, an MCP tool and an agent CLI command, and every new door
goes through one choke point in the runtime (`surface.rs`), where the approval gate, scopes, the
actuator rule, per-op timeouts, output validation and the audit record are written once. The
MCP server speaks the current revision (2026-07-28) and the older `initialize` handshake, over
HTTP and now stdio, with resources, prompts, pagination, progress and cancellation; an MCP
client no longer needs an admin key; and every app gets a command line an AI agent can drive.
Built on the native bridge below, whose hot path it leaves unchanged.

#### Changed

Changed comes first: items 18 to 22 change what an existing app's tools return over MCP and the CLI.

1. The newest MCP revision is 2026-07-28; an `initialize` asking for an unknown revision is
   answered with 2025-11-25 (was 2025-06-18).
2. `destructiveHint` follows one rule (declared; read-only no; actuator or DELETE yes; an agent,
   behaviour or flow by what it can reach) and is omitted when undeclared, so clients assume
   `true`. Through 2.10 it was `true` only for actuators, so every DELETE route said `false`.
3. Tool descriptors gain `title`, `outputSchema` (wrapped like `structuredContent` before
   2026-07-28) and `_meta` (`webcortex/approval`, `actuator`, `op`, `destructive`, `examples`);
   `requiresApproval` and `actuator` inside `annotations` are deprecated.
4. A tool result that does not match its declared output schema is a WC326 error over MCP and
   the CLI; `app.mcp(output_schemas=False)` restores the old behaviour.
5. `tools/list` is paginated above `page_size` (default 200).
6. `/mcp` accepts `webcortex:mcp` as well as `webcortex:admin`.
7. `GET` and `DELETE` on `/mcp` answer 405 with `Allow: POST` (GET was a 200 info document).
8. Agent, behaviour and flow tools called over MCP get `agent_timeout`; every MCP tool call now
   has a time limit (`request_timeout` for the rest).
9. A legacy JSON-RPC batch costs one rate-limit token per `tools/call` in it.
10. `webcortex mcp-config` prints a reference to `WEBCORTEX_API_KEY`, not the key
    (`--show-secrets` prints the old output).
11. A failing MCP tool's `structuredContent.error` carries the route's own `message` (no longer
    the whole response body) and gains `status`, and `retry_after` / `trace_id` when they apply.
12. MCP tool calls are recorded in the audit trail (`tool_called` / `tool_refused`, with the
    `surface` they came through).
13. `webcortex check` exits 1 when an agent-surface problem is an error (a destructive tool
    callable with no credential while auth is on, an input schema that is not an object, an
    unresolved `$ref`).
14. CRUD tools from `app.resource(..., tools=True)` declare `destructive` (create no; update and
    delete yes).
15. The built-in tiers are `default = claude-opus-5-5` and `fast = claude-haiku-5-5` (2.10:
    `claude-opus-5` and `claude-haiku-4-5-20251001`). A cassette recorded against a built-in
    tier fingerprints the concrete name, so it goes stale once (WC319); record it again, or
    name the old models in `app.models(...)`.
16. The Anthropic provider still sends `anthropic-version: 2023-06-01`. `2026-10-21` is opt-in,
    because it refuses `temperature`, `top_p` and `top_k` on every model (WebCortex sends
    `temperature` whenever an app sets it); under it such a call fails before it is sent,
    with WC101. Every other request and response field WebCortex uses is unaffected.
17. An unhandled exception in a Python handler is still `WC002` with the message `internal error`,
    and its error object now names the exception's built-in class (`"type": "KeyError"`; an app's own exception class is reported as its nearest built-in base), on the HTTP route,
    over MCP (`structuredContent.error`) and in the agent CLI's envelope. A failing surface error
    also carries `capability` and `retryable` when the handler's error body sets them.
18. **Every tool on the agent surfaces (MCP over HTTP and stdio, the CLI, the test client) now has
    an output cap and a concurrency cap**: a result over `tool_max_output` (1 MiB) is `WC716`
    rather than sent, and more than `tool_max_concurrent` (8) calls at once get `WC717`
    (retryable). Raise them on `WebCortex(...)` or per tool (`max_output=`). Plain HTTP routes are
    unaffected.
19. **Results, resources, prompts and errors on the agent surfaces are cleaned**: declared secret
    values become `[secret:NAME]`, credential-shaped text `[redacted]`, and invisible characters
    (the Unicode tag block, bidi controls, zero-width characters, C0/C1 controls but newline and
    tab) are removed; descriptions and titles lose the same characters. A tool that echoes control
    characters back gets them back without them.
20. Results of `open_world` tools, and every resource, carry `_meta["webcortex/untrusted"]` (and
    `"untrusted": true` in the CLI envelope); `truncated` likewise when a tool opted in to it.
21. A loopback-bound `ToolServer` (or an app with `allowed_hosts`) refuses a `Host` that does not
    name this machine with 403 `WC731`; a `ToolServer` serves only MCP and health over HTTP.

22. `app.upstream(...)` returns the upstream's handle (it returned `None`), and `headers=` values
    may be `app.secret(...)` (sent, never published: the manifest lists the header names).

#### Added

- **MCP 2026-07-28**, served beside the handshake revisions (2025-11-25, 2025-06-18,
  2025-03-26, 2024-11-05) on one endpoint, decided per message: `server/discover`, the version
  and client capabilities in `_meta`, `resultType`, serverInfo and cache hints (`ttlMs`,
  `cacheScope`) on results, `MCP-Protocol-Version` / `Mcp-Method` / `Mcp-Name` header checks
  (`-32020`, WC221), `-32022` with the supported list (WC220), 404 for an unknown method.
- **MCP over stdio**: `webcortex mcp serve api.py --stdio` (and `<script> mcp serve --stdio`).
  Handlers' `print()` cannot reach the protocol stream; identity from `WEBCORTEX_API_KEY` /
  `WEBCORTEX_TOKEN` (a refused credential stops the server, WC603), else `--scopes`, else
  anonymous; concurrent requests; `notifications/cancelled`; `--cwd`.
- **Resources, templates and prompts**: `@app.mcp_resource(uri, ...)` (fixed URIs and RFC 6570
  level-1 templates), `resource="notes://{id}"` on a GET route, `@app.mcp_prompt(...)`;
  `resources/list`, `resources/templates/list`, `resources/read`, `prompts/list`, `prompts/get`.
- **`@app.tool(...)`**, sugar for `@app.post("/tools/<name>", tool=True, ...)`, and route keywords
  `title`, `destructive`, `open_world`, `examples` (also on agents, behaviours and flows).
- **`app.mcp(instructions=, page_size=200, builtins=True, output_schemas=True, mount=None)`**.
- **Pagination** of every list method (cursors bound to what the caller can see).
- **Progress and cancellation**: `params._meta.progressToken` gets `notifications/progress` from
  agent steps, `ctx.progress(done, total=None, message="")` in behaviours, and flow steps; over
  HTTP as Server-Sent Events (when the client accepts them), over stdio as lines. Closing the
  stream, stdio `notifications/cancelled`, or a legacy HTTP `notifications/cancelled` from the
  same authenticated caller stops the run.
- **`webcortex:mcp`**: the scope that reaches the MCP endpoint and nothing else on the control
  plane. `app.mcp(mount="/mcp")` serves the endpoint at a second path.
- **Output validation**: a tool with a declared output schema has its result checked before it
  is sent; a mismatch is **WC326** and the value is not sent.
- **`webcortex mcp config | install | list | call | read | prompt`**: client configuration for
  Claude Code, Claude Desktop, Cursor and Codex (a reference to `WEBCORTEX_API_KEY`, never the
  key; merges, backs up, refuses to clobber without `--force`, writes off a terminal only with
  `--yes`; a file target becomes an absolute path with `--cwd`, a module of an installed package
  is passed by name), and JSON-RPC from the command line, in-process or `--url`.
- **The agent CLI**: `app.cli()` and `webcortex cli [target] ...`: every tool a command, flags
  from its schema, `--input '{...}' | @file | -`, one JSON line off a terminal, stable exit codes
  0–10 and 130, `--yes` for destructive tools, `--dry-run`, `describe`, `schema`, `manifest`,
  `agents-md --write`, and `--url` with the same output and exit codes. The conventions are shared
  with Jongo's generated CLIs. [docs/agent-cli.md](docs/agent-cli.md).
- **`webcortex.testing.MCPTestClient`**, in-process MCP for tests, on `_core.LocalApp`.
- **`webcortex new -t mcp`** and **`-t cli`** starters, and **`-t tool-server`**: a src-layout
  package that is its own command (`[project.scripts]`, `web-cortex-framework>=2.11,<2.12`), an
  upstream, a secret and a file root through the guard, tests against
  **`webcortex.testing.FakeUpstream`** (a fake API on 127.0.0.1 with a request log; point an
  upstream at it with `Upstream.replace`, tests only), `tools.lock`, README and AGENTS.md rules,
  and a publish workflow with commit-pinned actions and trusted publishing. No model key needed.
  The `mcp` and `cli` starters now pin the framework (`>=2.11,<2.12`), the `mcp` starter has a
  `pyproject.toml`, and its librarian agent became a commented next step. [Tool servers](docs/tool-servers.md).
- **`webcortex check`** reports `agent_surface` problems (undescribed or undeclared-destructive
  tools, destructive tools callable with no credential, schemas that are not objects or whose
  `$ref` does not resolve, CLI flag collisions, an MCP endpoint no key can reach); **`doctor`**
  adds `mcp.surface` and `cli.surface`, and with `--online` asks the running app which revisions
  it speaks; the **context pack** gains an "Agent surfaces" section.
- **`webcortex.guard`**, the guard core for tool servers, byte-identical with Jongo's
  (`guard/_core.py`, stdlib only, its sha256 pinned by `tests/test_guard_sync.py`): outbound HTTP
  to declared origins only (resolved once, every address classified, connected to the vetted
  address, no redirects unless asked, credentials dropped on an origin change, one deadline,
  response and inflation caps, no proxy variables, TLS always verified); file roots opened one
  component at a time with `O_NOFOLLOW` (regular files only, size caps, read-only unless
  declared); declared programs run from an argument list with a rebuilt environment and a
  process-group kill; secrets by name that never print; the shared conformance vectors
  (`tests/agent_security_vectors.json`).
- **`ToolServer` and capability declarations**: `ToolServer(name, instructions=...)` is a
  package that is its own MCP server and agent CLI for another system (`main = app.main` as the
  console script; version from the owning distribution; built-in tools off; strict mode on).
  Every app gains `app.secret(NAME)`, `app.upstream(...)` returning a guarded handle (`bearer=`,
  `redirects=`, `allow_private=`, `allow_http=`, `ca_file=`), `app.files(name, path, write=,
  max_bytes=, symlinks=, create=)`, `app.program(name, path=None)` and `app.capabilities(strict=)`;
  per-tool `timeout`, `max_output`, `on_overflow`, `untrusted` and `audit_args`; and
  `WebCortex(allowed_hosts=, tool_max_output=, tool_max_concurrent=, audit=)`. The manifest gains
  `capabilities`, `secrets` (names only), `audit`, `package` and the per-route and server limits.
  Guard refusals are WC700–WC722 (plus WC106, WC203, WC204, WC210 and WC217 where they already
  meant the same thing), with `capability` and `retryable` in the error and the shared contract's
  exit statuses.
- **`<prog> mcp serve | config | install | pin | verify`** in every generated CLI (shared contract
  10.2): stdio by default; `--http` serves MCP only, with the Host check, and needs `--token-env VAR`
  (sent as `Authorization: Bearer`) or `--no-token` on a loopback bind (WC730 otherwise);
  `--read-only`, `--tools`, `--audit-log`, `--env-file` (0600 or refused, WC714), `--expect-digest`;
  a missing required secret refuses to start (WC106). `config`/`install` use the shared install
  emitters (claude-code, claude-desktop, cursor, codex, vscode, gemini, windsurf, goose, agent-sdk,
  json) with a pinned `uvx`/`pipx` launcher; `pin`/`verify` keep `tools.lock`. The manifest gains
  `package`, `capabilities`, `limits`, per-command `untrusted`/`timeout`/`max_output` and
  `mcp.launchers`.
- **Security lints in `webcortex check`** (WC740-WC753), from the guard's rule engine shared with
  Jongo, over the files that hold tools: problems (shell, SQL from strings, eval/pickle, stdout in a
  tool module, token passthrough) fail the check; the rest warn; `# guard: allow WC741 <reason>` is
  listed, not hidden. **`doctor` for a tool server** (and the `<prog> doctor` built-in): secrets,
  roots, programs, upstreams, strict mode, the audit log (WC754), the lock and the pin.
- **Strict mode** (`app.capabilities(strict=True)`, the default on a `ToolServer`): during each tool
  call a PEP 578 audit hook refuses a connection, a program or a file write the app does not declare,
  even when the code bypasses the helpers (WC719); a refusal the tool swallows still fails the call.
  It is a tripwire, not a sandbox: ctypes, a C extension or a child process can step around it, and
  the Rust proxy client is not watched (it is vetted by its own resolver). Threads a tool starts
  carry the call's scope. What it covers is listed in docs/tool-servers.md.
- **The audit log**: `WebCortex(audit=PATH)` / `--audit-log` / `WEBCORTEX_AUDIT_LOG` writes one
  JSON line per tool call, resource read and prompt get on an agent surface (the shared contract's
  `"audit": 1` record: surface, principal, target, argument digest and keys, outcome, code,
  capability, duration, output size; values only with `audit_args="redacted"`), 0600, append-only;
  results carry `_meta["webcortex/audit_id"]`.
- **Proxy tools take their path parameters** (`get_issue --id 7`), each one encoded segment; on a
  `ToolServer` each upstream resolves through a resolver that refuses private and metadata addresses
  (WC702) unless `allow_private=True`, and upstream headers may carry secrets.
- **Boot refusals**: a resource or prompt over an approval-gated route, a bad or overlapping
  resource URI, the reserved `webcortex://` scheme, a prompt argument that is not `str`, a mount
  that collides with a route.
- Error codes **WC109** (client config not written), **WC110** (CLI usage), **WC220**, **WC221**,
  **WC326**, **WC327** (confirmation required), **WC507** (actuators run only in the served app).
- The `interop` extra (`mcp>=2.0`), test-only: `tests/test_mcp_interop.py` drives the server
  with the official Python SDK over stdio and Streamable HTTP in both eras.
- **The current Claude API** ([docs/models.md](docs/models.md#claude-models)):
  - **Structured output on models that refuse forced tool use.** Claude Opus 5.5, Sonnet 5.5,
    Fable 5.1/5.2 and Mythos 5.1/5.2 answer a forced `tool_choice` with a 400, which broke
    `output=`, `ctx.ask(schema=...)` and flow routing on them. The Anthropic provider now asks
    instead: `tool_choice: auto`, an instruction in a second system block, and `strict: true`
    on the tool when its schema is inside the strict subset (dataclass and `TypedDict` outputs
    usually are). An answer in text is asked for once more, then fails with **WC329**; prose is
    never taken for structured output on such a call. A model not on the list that gives the
    same 400 is retried unforced and remembered for the process. Other models are forced as
    before, with the same request body.
  - **Refusals** (`stop_reason: "refusal"`) are **WC328**, carrying `stop_details.category`: an
    agent run fails (nothing the model sent with it is kept in the session), `ctx.ask` raises with `code` and
    `category`, a flow answers 502. Never an answer, never structured output.
    `model_context_window_exceeded` is cut off like `max_tokens`, as **WC330**.
  - **`betas=[...]` on `app.agent`**, sent as `anthropic-beta`: for server-side refusal
    fallback (`betas=["server-side-fallback-2026-07-01"], options={"fallbacks": "default"}`),
    compaction or task budgets. Anthropic models only (boot error otherwise), `[a-z0-9-]`
    tokens, part of a cassette's fingerprint when set, listed by `GET /_webcortex/agents`.
  - **The API version is configurable**: `WEBCORTEX_ANTHROPIC_VERSION`, or
    `app.provider(..., kind="anthropic", api_version=...)`; validated as `YYYY-MM-DD`.
  - `webcortex check` warns (`model.sampling_rejected`) when an agent or behaviour sets
    `temperature`, `top_p` or `top_k` for a Claude model that refuses them.
  - `usage.iterations` (fallback and compaction attempts) is summed, so every billed attempt
    is charged to the budget.

#### Security

- **Review round 4 follow-up.**
  - A new tool-server connection is spared from eviction for 500 ms while an older
    unauthenticated one exists.
  - A loopback peer holds 32 connections (`max_connections_per_loopback_peer`).
  - What the built-in server withstands is documented with measurements.
  - `--url` with spaces or control characters is WC110.
  - Text full of `&` is cleaned at plain speed.
- **Review round 4.**
  - A non-JSON upstream body with non-ASCII text no longer panics, and a stdio request always
    gets an answer.
  - Lazy tool results are evaluated inside the call's scope.
  - Only read-only or idempotent tools are retryable after a timeout.
  - A tool server cuts connections that don't authenticate within 5 s, and evicts the oldest
    unauthenticated one when it runs out of places.
  - Masks never split a JSON escape, HTML references without `;` and invisible-holding secrets
    are matched, and the mixed-encoding pass is lazy (shared core, Jongo 6860e8e, and Rust).
  - `\r` releases the stream hold, and logging extras are scrubbed.
  - The CLI's saved stdout is close-on-exec and above 1024.
  - Health is 503 for 3 s before a stuck exit.
  - The `--url` event-stream cap holds inside one line.
  - `--host LOCALHOST`, a malformed `--url` (WC110) and the `--no-token` warning text are fixed.
- **Review round 3, shared guard (Jongo 78dc776, re-synced byte for byte).**
  - Strict ATTACH, VACUUM INTO and `sqlite3.connect` refuse every URI form.
  - A cross-origin 307/308 with a body is refused.
  - The wrapped-base64 scan is linear, in Python and in Rust.
  - The lint catches keyword SQL and execute aliases, and `webcortex check` notes that it is a
    best-effort aid, not a proof.
- **Review round 3, WebCortex items.**
  - The per-peer connection cap keys IPv6 peers by /64.
  - The standalone redacting stream holds a partial line until its newline, 8 KiB or exit, even
    across `flush()`.
  - The docs list exactly what is not redacted.
  - A console-script CLI keeps descriptor 1 on stderr after printing its envelope, so a tool
    module's atexit handler can't forge a second one.
- **Review round 2, shared guard (Jongo 08e3c70, re-synced byte for byte).**
  - sqlite: an ATTACH or VACUUM INTO whose filename is an expression is denied.
  - The invisible set is every Default_Ignorable_Code_Point.
  - A cross-origin redirect keeps only safelisted headers.
  - Dot-and-blank path values are refused.
  - Root writes are capped through `seek()` and `truncate()`.
  - A program's argv[0] is the path found.
  - The redactor also matches MIME/PEM base64, HTML references and double percent-encoding.
  - The lints catch more evasions, and the tripwire closes more bypasses and documents the rest.
  - Rust's hygiene, redactor and proxy path rule follow the same vectors.
- **Review round 2.**
  - A tool server caps connections per peer (8, loopback included) and cuts a connection that has
    not sent its headers after 5 s.
  - Standalone, a tool's `print()` and writes to `sys.__stdout__`/`sys.__stderr__` are redacted
    over HTTP as well as over stdio and the CLI.
  - Output caps are measured on the bytes sent: the text block JSON-escaped plus the structured
    copy, for tools, resources and prompts.
  - An untrusted resource's error is marked in `error.data`.
  - The Rust proxy refuses path values that are only dots and spaces once invisible characters
    are gone.
  - The tool-server starter's actions are pinned to the same verified commits as Jongo's.
- **Review round 1, D4/D8 on WebCortex.**
  - `mcp serve --http --scopes a,b` now caps every principal (it was ignored over HTTP).
  - A tool running in the CLI's process can no longer forge the stdout envelope: descriptor 1
    points at stderr during the call.
  - Errors from `open_world` tools are marked untrusted (MCP `_meta`, a top-level `"untrusted"`,
    and the CLI envelope); successful untrusted results gain the top-level field too.
  - The tool-server starter's publish workflow builds with a pinned `uv build` in a job without
    `id-token`; only the publish job, which runs no build tooling, can request it.
  - Audit records of a body that outlived its timeout carry `"final"` (the shared core,
    Jongo 57c66ee).
- **Review round 1, shared guard (Jongo 6850327, re-synced byte for byte).** The tripwire covers
  reverse lookups, binds, `os.chdir`, `dir_fd` paths, `sqlite3`, raw `fork_exec` and native
  libraries, and threads started in a call carry its scope. `app.files` refuses hard-linked files
  unless `hardlinks=True` (WC708), holds the root open and caps open streams. Dot-segment path
  variables are refused (WC722). There are new lints WC755 (a model's value before `--` in a
  program's arguments) and WC756 (an unparsable file), and installs write through no symlinked
  directory. In Rust, the invisible set is the canonical D1 set, the redactor matches the shared
  vectors (forms, JSON-safe masks, timings), and proxy path values are encoded exactly as Python's
  `quote(safe="")` (`@`, `:`, `=` and the rest now percent-encoded).
- **Review round 1, tool execution.** A timed-out tool body keeps its concurrency slot until it
  returns (Python cannot be stopped), so `tool_max_concurrent` bounds running code. The WC203
  answer says it may still be running and is retryable only for read-only or idempotent tools.
  The audit log records `timeout_still_running`, then `finished_after_timeout`. A standalone
  server whose every slot stays stuck for `stuck_grace` (60 s; `ToolServer(stuck_grace=)`)
  reports 503 from health and exits with status 7. Prompts get the output cap, and prompts and
  resource reads take a slot. Sync-generator tools run inside strict mode and the deadline.
  `--text` marks untrusted results, and `--raw` notes them on stderr.
- **Review round 1, result hygiene.** Declared secrets are also masked as hex, lower-case
  percent-encoding, JSON `\u` escapes and base64 at any offset (a Basic credential); invisible
  characters are stripped before secrets are looked for; binary resources are scrubbed; a secret
  reloaded at run time (`reload()`, a rotated `NAME_FILE`) is masked from then on; a result that is
  not strict JSON (NaN, a lone surrogate) is read leniently and cleaned; standalone, tool code's
  stderr and log records pass the redactor; the error `"type"` names only built-in exception
  classes; repeated `"://"` no longer makes cleaning slow.
- **Review round 1, network.** `--host [::1]` no longer turns the Host check off (and `::1`,
  `localhost` start); a tool server bound beyond loopback without a token refuses to start
  (WC730) however it is started (`webcortex run`, `app.run()`, `WEBCORTEX_HOST`, not only
  `mcp serve --http`); proxy tools refuse undeclared arguments (WC206) instead of forwarding them
  as query parameters with the server's credential; `.` path values are refused; a tool server caps
  connections at 64, closes refused ones at once and allows 10 s for headers; remote `--url`
  ignores proxy variables, refuses plain http to another machine with a credential unless
  `--insecure-http`, never echoes the URL's password or query, and caps answers at 64 MiB;
  a tool server's unauthenticated health is `{"ok": true}`; the Rust address classifier treats `::a.b.c.d` and
  `::ffff:0:a.b.c.d` as reserved and 169.254.170.23 as metadata. SECURITY.md lists each with its
  repro.
- **Log output cannot stop a server.** Every log line was written on the thread that produced
  it, and a refused request writes one: a server whose stdout or stderr was a pipe nobody read
  stopped answering anyone after a few hundred unauthenticated requests (found by the raw-socket
  fuzz of `mcp serve --http`). Lines now go to a writer thread through a bounded queue, dropped
  and counted (`dropped N log lines`) when it is full; lines a caller without a credential can
  cause (Host and origin refusals, failed credentials, rate limits, errors answered to an
  unauthenticated caller, failed accepts, unhandled handler exceptions logged from Python) have a
  budget per kind, 20 at once then one a second, with what was held back reported inline
  (`suppressed=N`) and every 5 s (`suppressed N similar log lines`). An audit log written to `-`
  goes through the same writer; a file keeps every record.
- **A redirect never carries a credential.** The agent CLI's `--url` mode, `webcortex mcp list |
  call | read | prompt --url`, and the operator commands that send the admin key (`webcortex
  status`, `trace`, `halt`, `release`, `doctor` against a running app) used `urllib`'s default
  opener, which follows a 3xx to any host and copies `x-api-key` and `Authorization` across: a
  server, or anything on the path to it, could hand the credential to a third party with one
  `Location` header. A redirect is now WC108, naming the origin it pointed at (exit 7 from the
  agent CLI), and nothing is sent there. The operator commands had done this since 2.2 (`halt`,
  `release`) and 2.5 (`status`, `doctor`).
- **Tracebacks are logged without credentials.** The log line for an unhandled exception in a
  handler, behaviour or encoder printed the exception text as raised, and client libraries put
  the token they sent in their messages (`?api_key=...`, `Authorization: Bearer ...`,
  `https://user:password@...`). The traceback now goes through the guard's shared redactor
  (`REDACTOR.scrub`, the same one Jongo uses): declared secret values become `[secret:NAME]`,
  those shapes `[redacted]` (a URL password `***`), before it is written and before it is
  returned under `WEBCORTEX_DEBUG_ERRORS=1`.

#### Known limits

- No OAuth resource-server mode: clients authenticate with an API key or a bearer JWT.
- No progress from plain Python tools; only agents, behaviours and flows report it.
- Cancellation stops a run at its next model or tool call; a synchronous Python handler already
  running finishes, and its result is discarded.
- A legacy (handshake-era) client's `notifications/cancelled` over HTTP is honoured only from an
  authenticated caller; an anonymous one is stopped by closing the connection.
- No dynamic resource lists (no runtime data in names or titles).
- In-process surfaces (stdio, the CLI without `--url`, the test client) cannot run actuators or
  grant approvals, and rate limits and sessions last one process; `--timeout` applies to `--url`
  only (in-process calls keep the app's own limits).
- Claude Desktop does not expand `${VAR}` in its config: add the key to the entry's `env`
  yourself, or use `--scopes`.
- An app with no authentication answers a request that carries an API key with 401 (WC603), as
  every route does; the official SDK reports that as a generic HTTP error.
- Typed parameters are still converted, not validated (`strict_params` deferred).
- The audit log does not yet list the requests a tool made through an `app.upstream(...)` handle
  (the shared record's optional `upstream` list): the handle runs in Python and the record is
  written by the runtime, which do not share the call's id yet.
- An integer outside the 64-bit range in a JSON argument or body crosses the Rust core as a
  float (serde_json without arbitrary precision), on every surface; send such values as strings.
- The Windows code paths (stdio OS handles, closed pipes) are covered by a new CI job and were
  not run locally.
- Which Claude models refuse forced tool use, and which reject sampling parameters, is a list
  in `provider.rs` taken from the Claude docs (November 2026); a later model that refuses
  forcing costs one 400 per process before it is learned. The strict-schema check is a
  conservative reading of the documented subset, and the API's complexity limits for strict
  tools are undocumented: a schema it refuses is resent without `strict`.
- With server-side fallback, the ledger and the step record still name the model the agent
  asked for, not the fallback that answered.
- The new Claude API behaviour was tested against a local stand-in for `/v1/messages`, not the
  live API.

#### Tests

Standalone tool servers: `test_standalone_adversarial.py` runs every case of the shared plan's 8.2
against the `tool-server` starter installed with its console script (injected and invisible text,
redirects with the token, `--url` remote mode, a raw fd-1 write, a 50 MB result, a 30 s upstream, a
secret in an exception versus stdout, stderr and the audit log, the Host/Origin matrix, the
tripwire, pinned and idempotent install entries, `--expect-digest`); it found a deadlock in the
shared core's tripwire (fixed in both projects). `test_parity_standalone.py` runs the CLI script
shared with Jongo against the starter and matches Jongo's golden transcript on every exit status,
`ok`, `untrusted`, error meaning, `capability` and `retryable`. The generated CLI accepts the
hyphenated command form (`get-issue` for `get_issue`), as Jongo's does.
`test_standalone_http_fuzz.py` sends seeded raw requests to `mcp serve --http` (Host spellings,
a duplicate Host, absolute-form targets, h2c upgrades, credential variants): the tool runs only
with the token and a Host naming this machine, every error body has a code, and the server
survives. It found that a server whose output is a pipe nobody reads stops answering after a
few hundred refused requests (one log line each); fixed (Security), with
`test_log_backpressure.py` as the regression test.
`test_definitions_lock.py` covers the digest, the lock and the manifest's `definitions`.
From Jongo with the shared files: `test_guard_redos.py` (every pattern in the shared files, and
the traceback scrub, linear on adversarial input) and `test_mutation_killers_guard.py`; the
vectors add `redaction_time` and `redaction_long`. `test_guard_mapping_killers.py` kills the
mutants of `guard/__init__.py` that survived a mutation pass (the status of each refusal, checked
against the error catalogue, hints, `retryable`, `retry_after`, `replace()` outside tests).

New: `test_agent_surfaces_api.py`, `test_mcp_protocol.py`, `test_mcp_reach.py`,
`test_mcp_testclient.py`, `test_mcp_stdio.py`, `test_mcp_progress.py`, `test_mcp_cli.py`,
`test_agent_cli.py`, `test_agent_surfaces_check.py`, `test_mcp_interop.py`; Rust unit tests in
`surface.rs`, `mcp/era.rs`, `mcp/page.rs`, `mcp/stdio.rs` and `manifest.rs`, and an MCP property
in `proptest_fuzz.rs`. Python: 1,391 passed on 3.13 (1,191 at 2.10.0), and the 196 agent-surface tests on 3.14t.
Rust: 388 in webcortex-core (327 unit, 61 integration and doc) and 13 in webcortex-py. clippy
`-D warnings`, `cargo audit` and `mkdocs build --strict` are clean. The 2.10.0 bridge files are
untouched, and its differential tests pass.

The Claude API work adds `test_2_11_claude_api.py` (10 tests, through a local stand-in for
`/v1/messages` that answers a forced call to an unforceable model with the API's 400) and 24
Rust tests in `provider.rs` (wire-level, against a local upstream), `agent.rs`, `flow.rs`,
`replay.rs`, `manifest.rs` and `surface.rs`: webcortex-core is at 412 (351 unit), and the
Python suite gains 10 (1,346 → 1,356 passed locally on 3.13, without the `interop` extra).

### The native bridge

The per-request bridge between the Rust runtime and Python handlers is native. In 2.9.1 a
trivial Python route spent about 2.5 µs running Python and about 13 µs on the hand-off around
it: a tokio thread attached to the interpreter, built the request as dicts, and called a
Python dispatcher, whose pool thread bound the parameters and encoded the result in Python.
Now the runtime queues the request without touching the interpreter, and a pool thread binds,
calls, encodes and completes it in Rust. Everything a value-dependent rule decides is still the
Python code that defined it in 2.9.1 (`_fallback`, `jsonable`, `schema._coerce` for an
annotation that does not resolve at boot, every error path), and the results are held to 2.9.1
byte for byte by differential tests against a frozen copy of the 2.9.1 bridge. No public API,
decorator, manifest field, WC code or message changes.

#### Performance

Measured with `benchmarks/bridge/` (release builds, `ab -k -n 20000`, five interleaved rounds
with the published 2.9.1 wheel in the same session, 10-core arm64 Mac); the full table is in
DESIGN.md §2, "The bridge, measured".

- **Small synchronous Python routes run within 1.1–1.5x of a native route** at concurrency 32
  (2.9.1: 3.5–4.6x): 49.5k → 156.5k req/s for a small dict, 36.9k → 139.8k with six typed
  parameters, 37.0k → 155.8k with a JSON body bound to four parameters (CPython 3.13). At
  concurrency 1 a small-dict route answers in 34.7 µs (41.7 µs).
- **Free-threaded 3.14t is as fast as the GIL build**: the same routes went from 6–18k req/s
  to 111–149k. Part of this ships alone as the first commit of the series (each runtime thread
  keeps one interpreter thread state instead of creating and destroying one per call).
- **Python load no longer stalls native routes**: with a heavy Python route loaded at
  concurrency 32, a native route kept 82% of its throughput on 3.13 (2.9.1: 14%). On 3.14t it
  kept 57% (2.9.1: 7%), the rest being CPU taken by Python threads that really run in parallel.
- `async def` routes gain less (1.7x at concurrency 32; 5% at concurrency 1), since the
  event-loop wake dominates; a route returning 100 dicts gains about 2x.
- The standing claim that native routes run "roughly 1.7–2x" the Python bridge is withdrawn:
  this session measured 3.5–4.6x for 2.9.1 at concurrency 32.

#### Changed

- **`Request` is a native class** (`webcortex._core.Request`, still `webcortex.Request` and
  `webcortex._bridge.Request`, now with `__module__ == "webcortex"`). `Request(raw_dict)`
  behaves exactly as before, it can be subclassed, and `_raw` still reads the request dict. For
  the runtime's own requests, `params`, `query`, `headers`, `user`, `scopes` and `body` become
  Python objects on first access (and are kept, so identity and changes behave as before); a
  typed handler that takes no `Request` gets none at all.
- **Tracebacks for errors raised while binding parameters, encoding a result or dispatching no
  longer show `_bridge.py` frames** (nor the `sync_handler`/`call` wrapper frames of
  `_bind_handler`), and on 3.14 an error raised from a `_fallback` hook while encoding no
  longer carries `json`'s "when serializing …" notes. Visible in the log, and to a client only
  with `WEBCORTEX_DEBUG_ERRORS`.
- **Annotations of dataclass and `TypedDict` parameters are read once**, when the `Dispatcher`
  is built (at boot), when they resolve then; one that does not resolve at boot is still read
  per request, as before.
- **A valid JSON body nested past 512 levels gets the same message on every interpreter**:
  "request body is not valid JSON: it is nested more than 512 levels deep". On 3.12/3.13 a body
  nested past the C recursion limit (about 1,000 levels) used to say "it is nested too deeply".
  Still a 400 (`WC205`).
- **The response encoder's depth limit is a fixed 1,000 levels** (a deeper result is refused,
  as before, with `RecursionError` in the log); 2.9.1's limit depended on the interpreter and
  the thread's C stack.
- **Async handlers are handed to their event loop from a small pool of their own**
  (`webcortex-feed-N` threads, one per loop, started as needed), so the runtime never has to
  attach to the interpreter to start one.
- `import webcortex` needs the compiled extension (`_bridge` imports `_core`); it already did
  for anything useful.
- `webcortex._core.serve` and `eval_call` (private) require a `webcortex._bridge.Dispatcher`.
- `schema.coercion_plan(annotation)` is new public API in `webcortex.schema`: the
  annotation's half of `coerce`, as a plain tuple tree.

#### Unchanged on purpose

Kept from 2.9.x and pinned by the unmodified suite: the separate, capped behaviour pool and
`WC215`; bounded `ctx.*` waits and the deadline grace; daemon threads and a `shutdown()` that
never waits; actuator checks at start (423/504); `MAX_JSON_DEPTH`; coercion that never raises
and never loses information; the result caps (`WC406`) and closing a generator given up on;
abandoned queued handlers still run; parameters are converted, not validated; the generator
two-pass quirk of the `jsonable` retry; tracebacks hidden unless `WEBCORTEX_DEBUG_ERRORS`.

#### Tests

- `tests/oracles/bridge_2_9_1.py` (test-only, never shipped) is the 2.9.1 bridge, frozen, and
  `tests/test_bridge_differential.py` compares it with the current build: encoding (200,000
  random payloads plus a 109x9 grid and every `Response` shape), request bodies (100,000
  generated and byte-mutated bodies plus a 103-case corpus), coercion (100,000 annotation and
  value pairs plus a 57x170 grid), binding and dispatch (20,000 random requests plus ~120 canned
  ones over 13 handler shapes), and property tests. The suite runs it at 200 examples per test;
  `WEBCORTEX_DIFF_EXAMPLES` raises that.
- `tests/test_bridge_native.py`: runtime threads attach only to start pool threads
  (`_core._runtime_attaches()`); a result another thread mutates while it is encoded never
  crashes; a 1,000-deep list encodes on a pool thread and 1,001 levels is refused.
- Rust unit tests and a proptest for the pool's accounting (carrying the intent of the 2.9.1
  mutation killers for `_Pool`, whose Python body no longer exists), the escapes and the
  integer formatting.
- All 1,073 tests of 2.9.1 pass unmodified on 3.12, 3.13, 3.14 and 3.14t; 41 of 41 user
  workflows pass with every result body identical to a 2.9.1 run.

## [2.10.0] — 2026-12-16

Swarms: four arrangements for several agents working on one job, each a declaration the
runtime executes. Until now a flow was a fixed arrangement (a pipeline, a set of parallel
branches, a router). Dividing a job between as many workers as it has parts, asking several
agents the same question, or sending a draft back until it is good enough meant a Behaviour
and a Python loop. Nothing is removed and no existing declaration changes meaning. The docs
have a new page, [Swarms](docs/swarms.md), and there is a new starter:
`webcortex new myapp --template swarm`.

### Added

- **Fan-out: `app.flow(name, map=worker, over=…, plan=…, reduce=…)`.** One worker call per
  item of a list, at most `concurrency` at a time (default 4, at most 32), results in the
  order of the items. `plan=` is a step that runs first and produces the list (a planner
  agent with an `output=` type); `over=` says where the list is (`"$.topics"`,
  `"$input.items"`; without it, the value itself or its `items`); `reduce=` is a step that
  receives the results. A list longer than `max_items` (default 50, at most 1000) is refused
  before any worker runs, because the list is usually a model's answer. `on_error="skip"`
  leaves a failed item's result `null` and lists it under `failed` instead of failing the
  flow. The budget is read as each item's turn comes: items past it are not started, and the
  result says how many (`not_started`).
- **Vote: `app.flow(name, vote=[...], judge=…)`.** Every voter answers the same input
  concurrently (at most 16; repeat a name to ask one agent several times). With a judge, the
  judge is shown the task and every candidate and decides. Without one the plurality wins,
  comparing text without case or runs of whitespace, a tie going to the answer given first.
  The result carries the `tally`, who `abstained` (a voter that fails abstains) and
  `decided_by`.
- **Refine: `app.flow(name, refine=worker, critic=…, max_rounds=3)`.** The worker drafts, the
  critic answers `{"passed": bool, "feedback": str}`, and the worker revises with the
  feedback until the critic passes the draft or has reviewed `max_rounds` times (at most
  10). Running out of rounds is the status `max_rounds`, not an error: the last draft comes
  back with the critic's last feedback. The critic can be any tool, so a linter or a test
  run can be the reviewer.
- **Peers: `app.swarm(name, agents=[...], entry=…)`.** Every member gains a handoff to every
  other, and the swarm is a route (`/swarms/<name>`) and a tool that starts at the entry
  agent. It is the existing handoff mechanism declared once instead of on each agent, so the
  run's `max_steps` and `token_budget` are the entry agent's and bound members passing a
  conversation back and forth.
- **A `swarm` starter** with a planner, researchers, a writer and an editor arranged all four
  ways, and an eval.
- **Two error codes.** `WC321`, a map flow with no list to fan out over or one longer than
  `max_items`; `WC322`, a refine flow's critic that gave no verdict.
- `webcortex check` and `app.security_report()` list swarms; `webcortex context` describes
  each new shape and teaches the API to the model writing the app.

### What holds for all of them

The new shapes are flows, and the guarantees of a flow were not relaxed for them. One
`token_budget` bounds the whole tree, nested flows and agents included. Steps run as the
flow's delegated principal, so no worker can do what the caller could not. A flow still
cannot wait for a human: an approval-gated tool anywhere in a new shape (as worker, voter,
judge, critic, planner or reducer, or inside a nested flow) is a boot error, as it is in a
pipeline. Every run is audited and is one trace, with each worker under the flow. All of it
runs offline under `WEBCORTEX_FAKE_PROVIDER=1` and from cassettes.

### Changed

- **A flow step that is an agent now accepts an `input` that is not text.** A list or an
  object under `input` is sent to the agent as its JSON. Before, the agent refused the call
  (`agent invocation requires an 'input' string`), so a flow that answered a list could not
  feed an agent in an outer flow. This turns a call that always failed into one that works;
  nothing that worked changes.
- `app.flow()` raises `ValueError` when given an option that belongs to another shape
  (`merge=` on a pipeline, `default=` on a parallel). Before, such an option was dropped in
  silence. An app that passed one by mistake now fails at import and says which.

### Security

- **Locked dependencies moved past five advisories published since 2.9.1.** `serde_json`
  1.0.151 → 1.0.157 (RUSTSEC-2026-0649, -0650, -0659: a stack overflow parsing deeply
  nested untrusted JSON among them), `url` 2.5.8 → 2.5.9 (RUSTSEC-2026-0592) and
  `jsonwebtoken` 11 → 12, which brings a patched `curve25519-dalek` (RUSTSEC-2026-0620).
  With `jsonwebtoken` 12, `cargo audit` is clean even without the two exceptions recorded
  in `.cargo/audit.toml`; they are left in place for this release. JWT verification is
  unchanged in behaviour and the HS, RS, ES and EdDSA tests pass as before.

### Limits

Stated in [Swarms](docs/swarms.md#limits): no streaming (a flow answers when it is done, inside
`agent_timeout`), no resume after a failure part-way, the fan-out is in one process, a
fan-out can overshoot its budget by the calls already in flight, and plurality compares
text, not meaning.

### Tests

Rust: 369 → 377. Python: 58 new tests in `tests/test_swarms.py`, which declare every shape and
drive each one over HTTP against the fake provider (order, concurrency in flight, skipped
and failed items, a spent budget, the tally, a judge, both ends of a refine loop, nesting,
MCP, traces, peers); 1,132 pass. On Linux, CPython 3.13.

## [2.9.1] — 2026-11-22

Fixes from machine-driven testing of the published 2.9.0 wheel. Where 2.9.0 came from people
and agents attacking 2.8.0, this pass was generated: raw-socket fuzzers sent about 1.2 million
HTTP/1, HTTP/2 (h2c), MCP and WebSocket inputs (malformed framing, smuggling and desync
attempts, credential bleed between pipelined requests, slow readers); the output validator was
run differentially against the `jsonschema` library on 50,000 schema and value pairs; property
tests covered the Python layer (Hypothesis) and the Rust core (proptest: the router, the
validator, templates and the `json` filter, the error catalogue, `OTEL_EXPORTER_OTLP_HEADERS`,
query strings, JWT acceptance); and the Python lines 2.9.0 changed were mutation-tested: of 511
mutants, 103 survived the release's own tests, 14 of them equivalent, and the new tests kill
the other 89. FakeProvider only, on macOS.

It found nine defects: one high (when an app declares a recursive union output type), one
medium (a 2.9.0 regression) and seven low. Eight are fixed here, each with a regression test;
one, HTTP/1 protocol errors answered by hyper without a code, is a documented limit. Nothing it
found was an authorization bypass, a panic, a crash, unbounded memory or a 5xx without a code.
The tests it wrote are now part of the suite: `tests/test_2_9_1_properties.py`,
`tests/test_2_9_1_mutation_killers.py` and `crates/webcortex-core/tests/proptest_fuzz.rs`,
deterministic and a few seconds each by default. `SECURITY.md` has the review ("Review —
2.9.1").

### Security

- **Checking a typed agent's answer is no longer exponential in its depth** (high, for apps
  whose `output=` is a recursive union: an expression tree, an AST, any `Add | Sub | Lit` whose
  members share recursive fields). The validator checked every `anyOf`/`oneOf` alternative in
  full, kept descending into a value after its `const` or `enum` had failed, and so re-checked
  each subtree once per member at every level: a 1.4 KB answer 22 levels deep took 66 s, and it
  ran on a tokio worker, where the route timeout cannot interrupt it; twelve such runs froze
  `/_webcortex/health` for over a minute. The answer is the model's, so a prompt injection
  could choose it. Now:
  - an alternative is tried until its first problem, looking at a value's scalars before its
    subtrees, so a wrong discriminator ends the try at once; `anyOf` stops at the first match
    and `oneOf` at the second; a failed `const` or `enum` is not descended into;
  - the verdict of each `$defs` entry on each object or array is remembered, so a recursive
    union is checked in time linear in the answer (1.7 ms at depth 22 in a debug build);
  - a step budget (256 steps per value in the answer, at least 100,000, at most 4,000,000)
    ends any check that is still too costly, such as a schema whose alternatives multiply at
    one place, with a `WC318` problem saying so;
  - agent answers are checked on the blocking pool, and `ctx.ask` checks with the GIL released.

  The same checker guards the bodies of native query and resource routes, where the budget now
  bounds what a client can make a worker do.
- **Path parameters are decoded exactly once again** (medium, a 2.9.0 regression). The path
  normalisation added in 2.9.0 left a `%` that starts no escape bare, so a decoded character
  after it could complete a new escape that the parameter decoding then decoded a second time:
  `/echo/%2%45%2%45` gave a handler `..`, `b%2%46c` gave `b/c`, `%0%30` a NUL. Routing and
  static files were not affected, but a handler could be given a traversal that a proxy or WAF
  decoding once never saw. A bare `%` is now written `%25` before matching, so the normal form
  is its own normal form and the handler gets the single decoding of what was sent (`%41` for
  `%4%31`).
- **A JSON integer too large for a float no longer makes a `float` parameter a 500.** Any
  client could send `{"x": 1` followed by 400 zeros to a handler with `x: float` (or
  `list[float]`, `Optional[float]`, a dataclass field) and get 500 `WC002` before the handler
  ran, with a traceback in the log each time. `schema.coerce` caught only `RecursionError`; it
  now passes the value through unchanged on any conversion error, as it documents.

### Fixed

- **Integers beyond 64 bits are refused rather than rounded.** The core's JSON parser holds an
  integer outside -2^63 to 2^64 - 1 as the nearest double, so a typed answer `{"n":
  18446744073709551617}` came back as `1.8446744073709552e19`, `maximum: 2^64` accepted 2^64 +
  1, and the docs claimed integers compared exactly "however large". Now `type: "integer"`
  refuses such a value with a problem naming the range (the model can send a string instead),
  and a `minimum`/`maximum`, `const`, `enum` or `uniqueItems` decision that rests on two values
  being equal only as doubles is refused as no verdict. Strict order is exact either way, and
  a `number` field still takes any double. See Known limits for why the integers are not kept
  exactly.
- **`webcortex context --json` and the doctor no longer show part of a password containing
  `@`.** `https://svc:p@ssw0rd@host` was shown as `https://<redacted>@ssw0rd@host`; the
  redaction now runs to the last `@` of the authority, as URL parsers read it.
- **An eval of an invalid application reports `WC101`**, as `webcortex check` does, not `WC001`
  (internal error) with a hint pointing at a server log that does not exist.
- **The boot check refuses the `$ref` graphs the checker cannot follow.** A sub-schema that
  points at itself (`"#/$defs/D/allOf/0"` inside `D`'s `allOf`) and a chain of more than 32
  `$ref`s in a row at one place both booted in 2.9.0 and then failed every answer with
  `WC318`. Any in-place cycle reachable from the schema, and any longer chain, is now an
  invalid application (`WC101`) naming the reference.
- **`schema.coerce` never loses information converting an int to a float.** `coerce(2**53 + 1,
  float)` returned `9007199254740992.0`; an int now becomes a float only when the float equals
  it, and otherwise passes through, by the rule that already kept `3.7` from becoming an `int`.
  `coerce(10**5000, str)` and `Decimal` no longer raise.

### Changed

Upgrading from 2.9.0, these may be visible:

- A typed answer with an integer beyond 64 bits in an `integer` field is refused with `WC318`
  (it was passed on rounded). A body with one, sent to a native resource or query route that
  declares the field an integer, is a 422 `WC206` from the input schema; 2.9.0 answered 400
  `WC211` when the database refused it.
- A `minimum`/`maximum`/`const`/`enum` check that holds only as doubles beyond 64 bits is
  refused, so a schema such as `{"const": 1e30}` no longer accepts `1e30`.
- When no member of a union matches, the problem names the member the answer got furthest
  into and its own problem (`$.expr.left.value: expected integer, got string`), or lists the
  first problem of each of the first three members (`matches none of the 3 alternatives in
  anyOf (1. …; 2. …; 3. …)`); 2.9.0 said only "matches none of the N alternatives". A value
  matching several `oneOf` members gets `matches more than one alternative in oneOf
  (alternatives 1 and 3)`. A value that fails `const` or `enum` gets that one problem, not also
  the problems inside it. The same problem from the same definition at the same place is
  reported once.
- An output schema with an in-place `$ref` cycle through a sub-schema, or more than 32 `$ref`s
  in a row, no longer boots. A cycle's message names the reference that closes it.
- A path parameter that does not decode to UTF-8 reaches the handler exactly as sent
  (`%aa` stays `%aa`; 2.9.0 gave the normal form, `%AA`).
- `schema.coerce(int, float)` returns the int unchanged when no float equals it (past 2^53),
  and any value it cannot convert, whatever the error, passes through.
- The `WC318` hint mentions the step budget.
- Rust: `schema::MAX_REFS_IN_PLACE` is public, with the new `schema::STEPS_PER_VALUE`,
  `MIN_STEPS` and `MAX_STEPS`.
- CI installs `hypothesis` and `typing_extensions` for the new tests (also in the `dev` extra);
  without them the tests that need them are skipped. The Rust property tests use `proptest`
  (a dev-dependency) from a fixed seed; `PROPTEST_RANDOM=1` with a large `PROPTEST_CASES` makes
  them a fuzzing campaign.

### Known limits

- **HTTP/1 protocol errors carry no code.** A request that does not parse (a malformed request
  or header line, a header section or request target over hyper's limits) is answered by hyper
  with an empty 400, 431 or 414 before WebCortex's service runs, so it has no `code`, no
  `x-request-id` and no security headers. hyper has no hook for the body of its own error
  responses; `docs/error-codes.md` and `SECURITY.md` say so.
- **Integers beyond 64 bits are not carried exactly.** Keeping them would mean serde_json's
  `arbitrary_precision`, which changes how every number in the runtime is held: numbers would
  reach minijinja templates as maps, and the `f64` fields inside the manifest's internally
  tagged enums would stop parsing. So such an integer is refused where it matters (above), and
  two of them that differ only past double precision cannot be told apart: `uniqueItems`
  refuses `[2^64, 2^64 + 1]`. Declare such fields as strings.
- **The input-schema check of native routes runs on the async worker**, bounded by the step
  budget; agent answers moved to the blocking pool, but native routes keep their fast path.
- **A request body to an agent, behaviour or flow route may take `agent_timeout` (600 s) to
  arrive**, as documented since 2.9.0; a separate, short body-arrival timeout is not built.
- **An undecodable byte in a query value becomes U+FFFD** (`?q=%FF` and `?q=%FE` arrive alike),
  while a path parameter keeps its escapes; `docs/routing.md` now says so.
- **A handler can set `x-webcortex-trace`** on its own response. Handlers are trusted code.
- **Not tested:** coverage-guided fuzzing of the Rust parsers, TLS/HSTS, the timing of key
  comparison, real providers, the proxy with a live upstream, high-rate device ingest,
  approvals over MCP, JWT expiry on an open WebSocket, soak runs longer than 20 minutes, Linux
  and Windows, and mutation testing of the Rust code.

## [2.9.0] — 2026-11-21

Hardening. This release comes out of a stress test of 2.8.0 that Fable planned and a team of
agents carried out: hostile passes over authorization and agent authority, injection, denial
of service and the supply chain, a concurrency and functional sweep, a check of the 2.8
evidence features and of the 2.7 → 2.8 upgrade, and two newcomers following the README and
the tutorial. It confirmed 60 new defects (3 high, 14 medium, 43 low; 17 more findings were
refuted), and 10 bugs already known in 2.8.0 were added to the work. All 70 are dealt with
here, each with a regression test: 68 are fixed, and 2 are documented rather than changed
(typed parameters are converted, not validated; device ingest keys are bound by scope, not by
device). Two smaller problems found along the way are fixed too: `halt` and `release` had no
`--url`, and the orchestration starter's eval failed on a fresh scaffold without saying why.

The three high-severity fixes: an approval gate could be skipped by running the gated tool as
a flow step; a client that read slowly could pin responses in memory without limit; and eight
anonymous requests to a behaviour could wedge the worker pool for good. The other security
fixes: `aud`/`iss` are required when configured, WebSocket agent turns are rate limited and
stop when the token expires, the proxy no longer follows upstream redirects, a request that
will be refused is answered before its body is read, resource bodies are held to their schema,
and the `json` template filter is safe inside `<script>`. Several fixes refuse what 2.8.0
accepted, so read **Changed** before upgrading. `SECURITY.md` has the review ("Review —
2.9.0").

### Security

- **An approval gate can no longer be skipped by wrapping the gated tool in a flow.** A flow
  whose steps reach an `approval="required"` tool, directly or through nested flows,
  `parallel=` branches or `route=` routes, is an invalid application: `app.manifest()`,
  `webcortex check` and boot refuse it with `WC101`, naming the flow, the chain and the tool.
  In 2.8.0 such a flow booted and the gated tool ran, with nobody asked, whenever an agent, an
  MCP client or a behaviour called the flow. An agent step that calls the gated tool is still
  allowed, because the agent suspends and asks. As defence in depth, a flow step that would
  reach a gated tool fails with `WC309` without running, and MCP `tools/call`, `ctx.call` and
  the agent loop refuse such a flow by name.
- **Slow readers can no longer pin responses in memory.** A connection whose response body
  makes no progress for the header timeout (`request_timeout`, at most 30 s) is closed; reads,
  keep-alive bytes and HTTP/2 PINGs no longer count as progress, and a response counts as in
  flight until its body has been taken. Static files are streamed from disk instead of read
  whole for every request. HTTP/2 connections allow at most 64 concurrent streams (hyper's
  default was 200), and the server pings idle peers. In 2.8.0 a client that opened HTTP/2
  streams with a zero window and kept pinging, or read 4 KB every few seconds over HTTP/1.1,
  held every response it asked for.
- **Behaviours can no longer wedge the worker pool.** In 2.8.0 a behaviour that `ctx.call`ed a
  sync Python route held a pool thread while it waited for another one, so `workers × 4`
  concurrent requests (8 on a GIL build, anonymous ones included when the behaviour was
  public) stopped every sync route for good, and SIGTERM could not end the process. Now:
  - behaviours run on threads of their own, at most `max(32, workers × 8)` at once
    (`WEBCORTEX_MAX_BEHAVIOURS` changes it); a run past that, including a nested
    `ctx.call`/`ctx.gather` to a behaviour, is refused at once with **503 `WC215`** instead of
    queueing;
  - `ctx.call`, `ctx.gather`, `ctx.ask`, `ctx.ask_many` and `ctx.context` stop waiting once
    the run's route timeout has passed, or as soon as whoever started the run stops waiting;
    the behaviour then gets `BehaviourHalted` with `code == "WC203"`;
  - Python worker threads are daemons, so a handler stuck past `shutdown_timeout` no longer
    keeps the process alive after SIGTERM.
  Either the separate pool or the bounded waits alone prevents the wedge.
- **A request that will be refused is answered before its body is read.** No route (404), a
  method the route does not take (405), a missing scope (401/403), the emergency stop (423)
  and the control plane's admin scope are decided first. A refused HTTP/1 request with a body
  still outstanding gets `connection: close`, and `Expect: 100-continue` is answered with the
  refusal. In 2.8.0 up to 32 MB of body was buffered from anyone before the refusal.
- **`app.jwt(audience=..., issuer=...)` requires the token to carry `aud` and `iss`.** In
  2.8.0 they were checked only when present, so a token minted for another service that left
  them out was accepted.
- **WebSocket agent turns are rate limited.** The upgrade pays for the first turn and every
  later turn is charged to the caller's bucket, as an HTTP run is. Over the limit the socket
  gets `{"type": "error", "code": "WC401", "retry_after": n}` and the turn is not run; three
  refusals in a row close the socket (1008). In 2.8.0 only the upgrade was charged.
- **A WebSocket opened with a bearer token stops honouring it when it expires** (`exp` plus
  `leeway_secs`). An agent socket refuses the next turn, or closes when idle, with a `WC603`
  error frame and close 1008; a device ingest or stream socket is closed at that moment. In
  2.8.0 the token was checked only at the upgrade.
- **The proxy no longer follows upstream redirects.** A 3xx reaches the caller with its
  `Location`; one pointing inside the upstream's `base_url` is mapped back through the app's
  proxy routes to the path a caller uses here (or to the path beneath the base). Proxy requests
  no longer send a `Referer`. In 2.8.0 the proxy followed a redirect to any host, a cloud
  metadata address included, and sent the upstream's static headers there.
- **Resource and query-route bodies are held to the advertised schema.** A resource's create
  and update routes, and every native query route that takes a body (POST, PUT, PATCH) and has
  an `input_schema`, answer **422 `WC206`** for a missing required field, a key the schema does
  not allow or a value of the wrong type. The message names each problem, and they are listed
  in `error.problems`; a value the path or query string supplies counts as present. In 2.8.0
  `POST {}` inserted a row of NULLs, a misspelt key on `PUT` wiped every field, and `"lol"` was
  stored in a REAL column.
- **The `json` template filter is safe inside `<script>` and a single-quoted attribute.** It
  writes `<`, `>`, `&`, `'`, U+2028 and U+2029 as `\uXXXX` and marks its output safe, so
  `<script>const d = {{ data | json }}</script>` is valid JavaScript (2.8.0 HTML-escaped it)
  and `</script>` in the data cannot end the element (2.8.0's workaround, `| json | safe`,
  could). `tojson` is an alias; both take an optional `indent`. In an attribute, quote with
  `'`, not `"`.
- **Page templates are served with the content type their extension names**: `.json` as
  `application/json`, `.txt` as `text/plain; charset=utf-8`, `.xml`, `.svg`, `.css`, `.js`,
  `.csv` and `.md` as their own types, `.html`/`.htm`/`.xhtml` as `text/html`, anything else as
  plain text (case-insensitive, looking through `.j2`/`.jinja`/`.jinja2`). In 2.8.0 every page
  was `text/html`, so a `.txt` or `.json` template, which is not HTML-escaped, rendered data
  holding `<script>` as a live page. `.json` templates now render `{{ value }}` as JSON, so a
  value cannot break out of its string.
- **`public_routes` lists the routes `anonymous_scopes(...)` opens**, in `webcortex security`,
  `app.security_report()`, `/_webcortex/security`, the `webcortex dev` warning and the context
  pack. A route is public when every scope it requires (route and tool scopes; `expose_scopes`
  for agents, behaviours and flows) is granted anonymously, `"*"` granting all. In 2.8.0
  `anonymous_scopes("write")` left anonymously writable routes off the list. With no
  authentication configured, a route that requires a scope answers 401 to everyone, so it is
  not listed.
- **A JWT whose `sub` equals a configured API key's `id`, or starts with `watcher:`, gets
  401 `WC603`.** Memory, sessions, `@principal` queries and the rate limiter are keyed by the
  principal id, so in 2.8.0 such a token read and wrote that service's state. API-key ids and
  JWT subjects share one id space; pick key ids no identity provider will issue.
- **One principal can no longer evict another's pending approvals or agent sessions.** Each
  root principal holds at most 100 pending approvals and `session_capacity / 10` sessions (at
  least one); at its quota its own oldest entry goes. The global caps still apply. In 2.8.0 one
  caller suspending a thousand runs destroyed everyone else's and flooded the approver's queue.
- **Starters ship no working key.** `.env.example` has `WEBCORTEX_API_KEY=` and
  `WEBCORTEX_JWT_SECRET=` empty, with a comment to run `webcortex keygen`; in 2.8.0 it held
  `replace-me-run-webcortex-keygen`, and copying it to `.env`, as it said to, booted a publicly
  known admin key. The runtime no longer registers an API key whose value starts with
  `replace-me` (a warning names the variable), and `webcortex doctor` fails with `WC106` when a
  declared key or the JWT secret is empty or still the placeholder, without printing it.
- **`webcortex context --json` no longer prints credentials.** Upstream and camera header
  values and any `user:password@` in an upstream, camera, webhook or database URL are shown as
  `"<redacted>"`; `--show-secrets` prints the manifest as declared.
- **`webcortex mcp-config` prints a shell-quoted `claude mcp add` line**, so an app name, URL
  or key holding a space, `;`, `$` or a backtick is passed as written. The MCP server name is
  the app name reduced to `[A-Za-z0-9_-]` (`My Shop` becomes `My-Shop`).
- **The generated TypeScript client refuses dot-segment path arguments.** It throws a
  `WebCortexError` (status 0) before sending when a path parameter is `""`, `"."` or `".."`,
  or a `{*rest}` value has a `.` or `..` segment; `fetch()` resolves dot segments, so
  `{id: ".."}` on `/users/{id}/disable` was sent as `POST /disable`. A line terminator in the
  app name or version no longer ends the generated file's header comment.
- **Image URLs are refused for more spellings of internal addresses**: IPv4-compatible IPv6
  (`[::7f00:1]`), NAT64 `64:ff9b::/96` with an internal IPv4 inside, the local-use NAT64 prefix
  `64:ff9b:1::/48`, 6to4 `2002::/16` with an internal IPv4 inside, and site-local `fec0::/10`.
- **An agent no longer asks a human to approve a call it could never make.** Before
  suspending, the gated tool's scopes are checked against the run's own authority (the agent's
  `scopes=` intersected with its caller's); if one is missing the call is refused at once with
  `WC602` and no approval is created. When the caller is an agent or behaviour, the hint names
  that delegate and the scopes it holds. In 2.8.0 a human approved the call, it then failed,
  and the hint blamed the caller's key.

### Fixed

- **Agents and behaviours**
  - `ctx.ask(..., schema=)` and `ctx.ask_many(..., schema=)` check each answer against the
    schema. A mismatch goes back with the problems, at most twice (each correction is a step);
    then a `RuntimeError` whose message starts `WC318:` is raised, with `code` and `problems`.
    In 2.8.0 a missing key, a wrong type, an off-enum value or an array came back as the answer.
  - A typed run never sends two tools named `final_answer`: an agent with `output=` may not hand
    off, through any chain, to an agent listing a `final_answer` route (`WC101` at
    `app.manifest()`, `webcortex check` and boot), and the runtime drops a same-named tool when
    it adds its own.
  - A flow that times out, or whose client goes away, ends its span as `cancelled` and exports
    it; in 2.8.0 it stayed open. A 504 `WC203` for a timed-out agent, behaviour or flow run
    carries `x-webcortex-trace` and `error.trace_id`.
  - `?access_token=` on a WebSocket upgrade accepts a JWT when `app.jwt()` is configured: a
    value shaped like `header.payload.signature` is read as a bearer token, anything else as an
    API key. A header credential still wins.
  - ES256, ES384 and EdDSA tokens work, as documented: `secret_env` holds the PEM public key
    and the 32-byte rule applies only to HMAC secrets. `app.jwt()` refuses any other algorithm
    at declaration with a `ValueError` (with "did you mean" for `hs256` and the like) instead
    of failing at boot.
- **Structured output**
  - A typed agent's answer (`output=` a dataclass or `TypedDict`) may not carry keys the type
    does not declare, at any level, as the docs said (`additionalProperties: false`).
    `dict[str, X]` fields stay open, and so does a `TypedDict` declared open with PEP 728
    `closed=False` or `extra_items=`. Route schemas are unchanged.
  - A recursive dataclass or `TypedDict` is described once under `$defs`, with
    `{"$ref": "#/$defs/<Name>"}` at each recursion point, and the validator follows such refs,
    so a wrong type three levels down is refused. Other `$ref`s are still ignored. The route's
    OpenAPI and TypeScript envelope shows a recursion point as a plain object.
  - `TypedDict` `Required[...]` and `NotRequired[...]` are honoured under
    `from __future__ import annotations` (2.8.0 inverted them), including inside `Annotated` or
    `ReadOnly`; `typing_extensions.TypedDict` is recognised.
  - `minItems`, `maxItems`, `minLength` and `maxLength` written as `2.0` are enforced. `enum`
    and `const` compare numbers as numbers at any depth, and integers compare exactly, in
    `minimum`/`maximum` and the exclusive bounds too, so `maximum: 2^53` refuses `2^53 + 1`.
    `uniqueItems` is checked, so a `set[...]` field refuses duplicates.
  - A schema with `patternProperties` no longer refuses a valid answer: `additionalProperties`
    is not applied in a schema that has it (see Known limits).
  - A malformed output schema fails at boot, naming the keyword's location and what is wrong,
    instead of being ignored on every answer: a bad `type`, `properties` that is not an object,
    `required` that is not a list of names, `enum` that is not a list, a negative or fractional
    count, a non-number bound (including draft-4's boolean `exclusiveMinimum`), list-form
    `items`, an empty `anyOf`/`oneOf`/`allOf`, a `$ref` to a missing `$defs` entry, or a `$defs`
    entry that refers to itself without consuming any of the value.
  - An answer given as prose yields its last parseable JSON object or array, not the first, so
    prose that mentions braces or shows a draft first still gives the answer.
  - Floats pass through the core unchanged (serde_json `float_roundtrip`; about one random
    double in eight was one ULP off), and `temperature` goes on the wire as written (`0.9`, not
    `0.8999999761581421`) on both wire formats.
- **Data and routing**
  - A resource's `bool` fields, and any query route field whose `output_schema` says boolean,
    read back as `true`/`false`, not `1`/`0`.
  - A JSON integer SQLite cannot hold (above `i64::MAX`, or a whole number of magnitude 2^63 or
    more) is refused with 400 `WC211` instead of being stored as a rounded float.
  - `returns="affected"` reports `last_insert_id: null` when the statement inserted nothing,
    instead of an id some earlier INSERT on the same pooled connection made.
  - Routes with non-ASCII literal segments (`/café/{n}`) answer raw UTF-8, `%C3%A9` and
    `%c3%a9`. Request paths are normalised before matching (upper-case hex, encoded unreserved
    characters decoded, so `/p%69ng` is `/ping`); `%2F`, `%5C` and `%25` stay encoded.
  - `app.query(...)` routes without `input_schema=` advertise one derived from `params` (MCP
    `tools/list`, OpenAPI, the TypeScript client and agents saw an empty object), and default
    their description to `summary`, else the SQL's first line.
  - A deeply nested JSON body to a Python handler answers 400 `WC205`, not 500 `WC002`. The limit is
    explicit, 512 levels, so Python 3.14 (whose parser goes much deeper) gives the same answer.
  - `app.request_options(provider, /, **options)` takes the provider positionally only, so an
    option may itself be called `provider`; the OpenRouter example in the docs raised
    `TypeError`.
  - `WebCortex(..., api_key_header="x-api-key")` sets the header API keys are read from, which
    the security docs named but nothing could set. Headers with a meaning of their own
    (`authorization`, `cookie`, `host`, `x-forwarded-*`, `sec-*`, …) raise `ValueError`.
- **Tracing**
  - OTLP export no longer loses spans when more runs are in flight than `tracing(keep=...)`:
    a trace pushed out of the in-memory ring keeps its open spans aside and exports them when
    they end. Spans that still cannot be exported (over `max_spans`, or more than 4096 held) are
    counted in `spans_dropped` under `export` in `/_webcortex/traces`.
  - `OTEL_EXPORTER_OTLP_HEADERS` (or the `otlp_headers_env` variable) is trimmed and
    percent-decoded, as the OpenTelemetry spec says; a malformed entry is skipped with a warning
    naming its position, never its value.
  - An OTLP endpoint that is set but unusable (no `http(s)://`, no host, not a URL) is a boot
    warning naming the variable it came from, and `webcortex doctor` gains a `tracing.export`
    check that names the endpoint spans will go to.
- **Evals**
  - `tools_called`, `tools_not_called` and `max_model_calls` fail, saying why, when tracing is
    disabled or the trace was truncated at `max_spans`. 2.8.0 fell back to the outer agent's own
    steps, missing nested calls, and passed.
  - `expect={"data": ...}` tells `true` from `1` and `false` from `0`, at any depth.
  - A tool call the runtime refused (`WC401`, `WC403`, `WC502`, `WC601`-`WC604`, `WC607`,
    besides `WC307` and `WC317`) does not count as called.
  - A wrongly typed `expect` value, or `scopes` given as a string, is a `ValueError` at
    declaration instead of a `TypeError` traceback that lost the report. An exception in one
    eval fails that eval with `WC320`; the others still run.
  - A cassette that cannot be read (permission denied, a directory, not UTF-8) or written is
    `WC320` naming the path, not a traceback; cassettes are written through a temporary file.
    `--record` with no reachable provider writes no cassette and reports the provider's code.
    Each result has a new `error` field (`null` or `{code, message, hint}`).
  - The orchestration starter's eval says, on a fresh scaffold with no key, that there is no
    cassette and to run `webcortex eval --record` once.
- **CLI**
  - `webcortex check` loads and parses page templates as boot does, so a missing or broken
    template fails the check. `run`, `dev` and `check` print `error[WCnnn]` for boot failures
    instead of a traceback: `WC004` for a template (with file and line), `WC107` for a missing
    templates directory or SQLite file, `WC104` for a bind failure, `WC101` otherwise.
  - `webcortex check` prints the route table it promised: `route_table`, one entry per route
    with `method`, `path`, `engine`, `tool` and `scopes`. `routes` is still the count.
  - `webcortex halt` and `release` take `--url`, as the `WC108` hint said, and work without an
    `api.py` when given one; a bind host of `0.0.0.0` is dialled as `127.0.0.1`.
- **Documentation**
  - The tutorial matches the app it builds: its route counts, the 422 example (which now sends
    the key), 502 `WC301` rather than 503 with no provider key, restarting `webcortex dev`
    after an edit, the real MCP `tools/list` entry, and an agent that holds the scope its gated
    purge needs.
  - The admin-panel use case boots (its HTML detail page moved to `/admin/users/{id}`), and
    the deploy-bot use case declares the scope its gated tool needs.
  - The README's flagship agents have a `token_budget`, and the triage behaviour declares its
    scopes.
  - `docs/api-reference.md` names every public parameter, with a Device hub section
    (`only_on_change` included); `docs/cli.md` covers `mcp-config`, `--url`, `route_table` and
    the redaction; `docs/installation.md` lists all seven starters.
  - Every page describes 2.9.0 behaviour, and `tests/test_2_9_docs.py` builds the tutorial,
    use-case, README and device-hub apps from the pages' own code blocks and checks the pages
    against them.

### Changed

Upgrading from 2.8.0, these may need action:

- A flow with an approval-gated step no longer boots (`WC101`); call the gated tool from an
  agent step instead.
- A token missing `aud` or `iss` gets 401 when `audience` or `issuer` is configured.
- A body that breaks a resource's or query route's schema is a 422 `WC206`. `PUT` replaces the
  whole row, so send every field; `POST` refuses an `id` when the key is generated.
- A resource's list route returns rows **newest first**, as its description always said, with
  `limit` clamped to 1–1000 and `offset` to at least 0 (`?limit=-1` no longer returns the whole
  table; a `limit` that is not a number gives one row).
- `returns="affected"` can report `last_insert_id: null`. A JSON number of magnitude 2^63 or
  more is a 400 `WC211`, floats such as `6.02e23` included (the parsed body cannot tell them
  from integers); send such a value as a string to a `REAL` column.
- The proxy relays a 3xx instead of following it, and sends no `Referer`.
- WebSocket agent turns are rate limited and end at the token's expiry. The claim name
  `token_expires_at` is reserved.
- An API key whose value starts with `replace-me` is not registered. A JWT `sub` equal to an
  API key's `id`, or starting with `watcher:`, is refused.
- At most `max(32, workers × 8)` behaviour runs go at once; past that, 503 `WC215`
  (`WEBCORTEX_MAX_BEHAVIOURS` raises it). `ctx.*` waits end with `BehaviourHalted`
  (`code == "WC203"`) at the run's timeout.
- One principal holds at most 100 pending approvals and `session_capacity / 10` agent sessions
  (100 by default). Raise `session_capacity` if one service key fronts many users' sessions.
- A client must take each 64 KB of a response within the header timeout (about 2 KB/s at the
  30 s default). HTTP/2 allows 64 concurrent streams per connection.
- Static-file `ETag`s come from size, modification time and inode, so each client downloads
  each file once more after the upgrade.
- Typed outputs refuse undeclared keys, and some answers 2.8.0 accepted are now refused with
  `WC318` (exact number comparison, `uniqueItems`, `$defs` refs, integral-float counts). A
  malformed output schema is a boot error. Required-ness of some `TypedDict` keys changes for
  modules using `from __future__ import annotations`.
- `.txt`, `.json` and other non-HTML page templates change content type, and `.json`
  templates escape values as JSON: write `{"q": {{ q }}}`, not `{"q": "{{ q }}"}`.
- The `json` filter's output is no longer HTML-escaped; drop any `| safe` after it.
- Prose answers yield the last JSON object, not the first.
- `ctx.ask(schema=)` that gets no structured answer raises the `WC318` `RuntimeError` after
  two corrections, instead of a plain `RuntimeError` at once.
- Request paths are normalised before routing (`/p%69ng` reaches `/ping`).
- `public_routes` grows to include anonymously reachable scoped routes. The `agent` starter's
  assistant needs the `write` scope to start a run (`expose_scopes=["write"]`).
- `app.request_options` takes `provider` positionally only.
- Eval checks that read the trace fail when tracing is off or truncated; `true` no longer
  matches `1`.
- **Eval cassettes recorded with 2.8.0 report `WC319` once**, for every agent: the fingerprint
  now covers the model an alias resolves to, the provider's request options and the agent's
  context providers, and typed agents, query-route tools and resource list tools have new
  schemas. Re-record with `webcortex eval --record`; recorded calls carry
  `fingerprint_version: 2`.
- `webcortex context --json` redacts credentials (`--show-secrets` for the raw manifest);
  `webcortex mcp-config` quotes its command and slugifies the server name; `webcortex check`
  JSON gains `route_table`.
- New public surface: `WebCortex(api_key_header=)`, ES256/ES384/EdDSA JWTs, the `tojson`
  filter, `--url` on `halt`/`release`, `context --show-secrets`, the env var
  `WEBCORTEX_MAX_BEHAVIOURS`; helpers `webcortex.schema.output_schema_for` and
  `typeddict_fields`, `webcortex.diagnostics.boot_error_code` and `is_placeholder_secret`,
  `webcortex.cli.route_table`, `redacted_manifest`, `mcp_server_name` and
  `claude_mcp_add_command`. Rust: `agent::replay::FingerprintScope`, `fingerprint_in` and
  `FINGERPRINT_VERSION`, `RecordingProvider::with_scope`, `ReplayProvider::with_scope`/
  `set_scope`, `agent::registry::{aliases_of, resolve_alias_in, merge_options}`,
  `Tracer::export_plan`, `SessionStore::save_for`.
- The `WC215` hint now also covers a full behaviour pool.

### Known limits

Deferred from this release, and why:

- **Typed parameters are converted, not validated.** A value that cannot be converted reaches
  the handler unchanged. Strict binding (`strict_params=True`, 422 on a failed conversion)
  would break existing apps; the docs now tell handlers to validate.
- **Device ingest keys are bound by scope, not by device.** Every device that keeps the
  default `ingest_scopes` accepts the same `devices:ingest`; `docs/device-hub.md` shows the
  per-device scope. Changing the default would break existing device keys.
- **Identity namespacing.** API-key ids and JWT subjects still share one id space; colliding
  subjects are refused, but full `key:`/`jwt:`/`watcher:` prefixes would orphan persisted
  memory rows and sessions without a migration.
- **`headers_env=` on `app.upstream`** (non-bearer upstream credentials from the environment)
  is not built; `context --json` only redacts header values.
- **`patternProperties` is not evaluated.** It no longer causes a valid answer to be refused,
  but a regex engine with ECMA-262 syntax is not in the dependency tree.
- **Prose JSON recovery returns one candidate**, the last parseable object, rather than
  handing every candidate to the validator.
- **Resources have no PATCH**, and generated DDL has no NOT NULL or CHECK constraints.
- **No `content_type=` override** on `app.page`/`page_handler`; the extension decides.
- **No global in-flight byte budgets or per-route body limits**, and ingest WebSocket frames
  are limited only by `max_fps`.
- **Not tested in this review:** TLS/HSTS over https, the timing of key comparison,
  coverage-guided fuzzing of the parsers that run before authentication, real model
  providers, and Linux and Windows (CI covers those platforms; the stress test ran on macOS).

## [2.8.0] — 2026-11-20

Evidence: what an agent answered, what a run did, and whether it still does it. Four
features, each with a docs page: structured output, request options, run traces, and evals
that replay recorded model responses.

### Security

- `sqlx` 0.9.1 with `libsqlite3-sys` 0.39.1, which bundles SQLite 3.54.1, for
  RUSTSEC-2026-0459 (CVE-2026-119375: SQLite before 3.54.0 could return uninitialised
  memory when opening a database beside a crafted `-wal` file). `quinn-udp` 0.5.16 for
  RUSTSEC-2026-0538. `sqlx` 0.9.1 needs Rust 1.94, so **`rust-version` is now 1.94**; this
  matters only when building from source, not for the published wheels.
- Trace and eval surfaces are reviewed in `SECURITY.md` ("Review — 2.8.0"): the trace
  endpoints need the admin scope, spans hold no content, and the exporter is off unless an
  endpoint is configured.

### Added

- **Structured output** ([docs](docs/structured-output.md)). `app.agent(..., output=...)`
  takes a dataclass, a `TypedDict` or a JSON Schema whose top-level type is `object`. The
  agent answers through a `final_answer` tool and the runtime validates the answer against
  the schema. A mismatch goes back to the model with the list of problems, at most twice;
  a third fails the run with the new code **`WC318`**. JSON that conforms is also accepted
  from a prose answer, and otherwise the next call forces the tool. The result carries the
  object as `data` (and as JSON text in `output`); a flow hands `data` to the next step as
  an object; the schema follows the entry agent across a handoff; the route's OpenAPI and
  TypeScript types describe the typed envelope. New step kind `output`.
- **Request options** ([docs](docs/request-options.md)). `options={...}` on `app.agent` and
  `@app.behaviour`, and `app.request_options(provider, **options)` or
  `app.provider(..., options={...})` per provider, become top-level fields of the request
  body on both wire formats: `seed`, `top_p`, `keep_alive`, `response_format`, `thinking`,
  whatever the provider takes. `None` removes a field the runtime would send
  (`max_tokens=None, max_completion_tokens=8000`). A provider's options sit beneath an
  agent's. `model`, `messages`, `tools`, `tool_choice`, `system` and `stream` are reserved.
  Nothing is interpreted or renamed.
- **Run traces** ([docs](docs/tracing.md)). Every agent, flow and behaviour run records a
  span tree: the run, each model call with its tokens, each tool call, each handoff, and
  nested runs under the call that started them.
  - `GET /_webcortex/traces` and `/traces/{id}` (`latest` works), `webcortex trace [ID]`,
    the MCP tool `webcortex_trace`, and `app.traces()` / `app.trace(id)`.
  - Run results and flow envelopes carry `trace_id`; responses carry `x-webcortex-trace`;
    `/_webcortex/status` lists it on recent runs.
  - An incoming W3C `traceparent` header is joined.
  - `app.tracing(otlp_endpoint=..., otlp_headers_env=...)`, or the standard
    `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` /
    `OTEL_EXPORTER_OTLP_HEADERS` variables, export finished spans as OTLP/HTTP JSON with
    OpenTelemetry GenAI attribute names. The exporter is bounded and lossy: failed batches
    are dropped and counted, never retried.
  - Spans hold names, timings, token counts and error codes, never a prompt, an argument or
    a result. `app.tracing(keep=..., max_spans=..., enabled=False)` tune or disable it.
- **Evals and cassettes** ([docs](docs/evals.md)). `app.eval(name, target=..., input=...,
  expect={...}, check=...)` declares one call to a tool and what must be true of the
  result: `status`, `http_status`, `code`, `output_contains`, `output_not_contains`,
  `output_matches`, `data`, `tools_called`, `tools_not_called`, `path`, `max_steps`,
  `max_tokens`, `max_model_calls`. `webcortex eval` runs them in-process and exits 1 on a
  failure. `--record` writes each eval's model responses to `evals/<name>.json`; after that
  the eval replays them with no key, no network and no tokens while the tools, scopes,
  handoffs, budgets and flows run for real. A recording is fingerprinted on the agent's
  system prompt, model, tools and options, and a replay against a changed agent fails with
  **`WC319`**. `--replay` (for CI), `--live`, `--only`, `--list`, `--json`;
  `app.run_evals(...)` from Python.
- Error codes `WC219` (trace not found), `WC318`, `WC319` and `WC320` (unreadable cassette
  or eval).
- `webcortex doctor` warns when `app.tracing(otlp_headers_env=...)` names a variable that is
  not set.
- The context pack lists each agent's output shape and options, provider options and the
  declared evals. `GET /_webcortex/agents` lists each agent's `options` and
  `output_schema`, and `GET /_webcortex/models` the provider options.
- The `AGENTS.md` every starter writes covers `output=`, `options=`, `webcortex trace` and
  `webcortex eval`, and the orchestration starter declares an eval.
- Fake provider: `options?` answers with the request options a call carries, and a forced
  call answers from the newest earlier message that has `json:`.
- Rust API: `App::with_provider`, `App::tool_response`, `App::call_tool_traced`,
  `App::tracer`, the `trace`, `schema` and `agent::replay` modules.

### Changed

- **Run results have two more fields**, `trace_id` and, for agents with `output=`, `data`.
  A client that rejects unknown fields needs updating; `app.tracing(enabled=False)` removes
  `trace_id`.
- **Agent, flow and behaviour responses carry an `x-webcortex-trace` header**, and a flow's
  envelope a `trace_id`.
- **MCP `tools/list` has one more built-in**, `webcortex_trace`, for callers who may read
  the control plane. An app tool of the same name shadows it, as with the other built-ins.
- **`OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` are now read.**
  A deployment that already sets them for another library in the same environment will
  start exporting WebCortex's spans there. `app.tracing(enabled=False)` stops it.
- `PyBridge::call_behaviour` (Rust) takes the behaviour's span as a last argument, and
  `flow::run` takes one too.

## [2.7.0] — 2026-10-26

Closes the issues 2.6.0 left open: the connection and proxy caps, session turns, agent
WebSockets, HSTS, repeated query keys, the WebSocket drain on shutdown, and endless
generators.

### Security

- `ctutils` updated to 0.4.6 (RUSTSEC-2026-0385). RUSTSEC-2026-0387 (`crypto-bigint` 0.5,
  through `jsonwebtoken` 11.1, its latest release) has no compatible fix yet. WebCortex only
  verifies EC signatures, which uses no secret, so it is listed in `.cargo/audit.toml` with
  that reasoning.

### Added

- `WebCortex(max_connections=10_000)`: a ceiling on open connections, WebSockets included.
  Past it a new connection is answered `503` (`WC218`, `retry-after: 1`) and closed straight
  from the accept loop, so a flood costs no task. `0` removes the cap.
- `app.upstream(..., max_response_bytes=64 MiB)`, and error code `WC217`.
- `Request.query_list(name)`: every value of a repeated query key, in order.
- Error code `WC406` (Returned generator too large). A behaviour failure that carries a
  code from the bridge now keeps it instead of becoming WC003.

### Changed

- **An unknown tool in MCP `tools/call` is now a JSON-RPC error** `-32602` with
  `data.code` `WC314`, as MCP 2025-06-18 specifies. It used to be a tool result with
  `isError: true`. A tool that exists but the caller cannot use is still a tool error.
- **A list-typed handler parameter now receives every value of a repeated query key**, so
  `?tag=a` gives `["a"]` rather than the bare string `"a"`.

### Fixed

- **Connections had no global cap.** Each idle socket held a task and a descriptor for the
  header timeout, with nothing bounding how many.
- **The proxy buffered upstream responses without limit.** A body over `max_response_bytes`
  is now a `502` `WC217`: refused on its declared length before it is read, or cut off once
  an undeclared one passes the cap.
- **HSTS was never sent.** WebCortex serves plain HTTP behind a TLS proxy, so the configured
  `Strict-Transport-Security` header never went out. It is now sent when the proxy reports
  `X-Forwarded-Proto: https` or `Forwarded: proto=https`.
- **Repeated query keys kept only the last value.** A handler parameter typed `list[X]`,
  `tuple`, `set` or `Sequence` now receives every value (`?tag=a&tag=b` → `["a", "b"]`, and
  `?tag=a` → `["a"]`); scalar parameters and `req.query` still keep the last. Proxy routes
  forward repeated keys to the upstream, and a list argument to a GET tool becomes repeated keys.
- **WebSockets were not drained on shutdown.** They outlive the connection that upgraded
  them, so the drain never waited for them and the process exit cut them with no close
  frame. Each now sends a `1001` (going away) close, and the drain waits for them, within
  `shutdown_timeout`. An agent turn in flight finishes first.
- **Concurrent turns on one session are no longer lost.** Each turn loaded the same
  history and the last one to finish saved over the others. Turns on a session now run
  one after another, in arrival order. A nested run (an agent reached as a tool) does not
  wait, so an agent that calls itself cannot deadlock.
- **A run resumed after an approval no longer overwrites newer turns.** It saved the
  history it had when it suspended, so any turn taken on the session while it waited for
  a human was lost. On resume, its turn is now moved onto the session as it is now, and
  the model sees the newer turns.
- **Closing an agent WebSocket mid-turn cancels the run.** The socket was read only
  between turns, so the run kept going, and kept paying for model calls, until the
  model's step came back. Turns sent ahead are queued (up to 8) and answered in order;
  beyond that they get a `WC306` error.
- **A refused connection gets its 503.** Closing a socket with the request still unread
  made the kernel send a reset, which could discard the 503 before the client read it.
  The write side is shut first and the request read for a moment (at most 500 ms, 256
  connections at a time).
- **An endless generator no longer runs the server out of memory.** A handler, behaviour or
  tool that returned a generator (sync or async, or one nested in the result) had it collected
  with no bound, so an endless one grew until the process was killed, and kept growing after
  the caller timed out. Collection now stops at `WEBCORTEX_MAX_RESULT_ITEMS` (default 100,000)
  or `WEBCORTEX_MAX_RESULT_BYTES` (default 64 MiB) with the new code **WC406**, and stops as
  soon as the caller has gone (504, WC203). Either way the generator is closed, so its
  `finally` blocks run.
  A behaviour's result is judged by its own caller, not by a finished call's check left
  on the thread, which on a slow machine had failed it as "could not be serialised".

## [2.6.0] — 2026-10-22

A hardening pass over the whole framework: the HTTP layer, the agent runtime and MCP,
WebSockets and the device hub, and the Python API. Every bug below was reproduced
against a running app before it was fixed. About 80 fixes and 250 new tests (4 new
stress suites). A regression notebook in `benchmarks/user_workflows/` runs real-use
scenarios against the published 2.5.3 and this release side by side.

This is a minor release because some fixes change behaviour users can observe. Each of
those changes is listed under **Changed**, and the old behaviour was a bug in every case.

### Security

- **A signed JWT could choose whose data it read.** A token carrying
  `{"sub": "mallory", "root": "alice"}` bound `@principal` to `alice`. The delegation
  claims `root`, `root_anonymous`, `agent` and `on_behalf_of` are now stripped from
  tokens at the edge.
- **Tokens without a `sub` shared one identity**, and with it their `@principal` data and
  agent sessions. They are now treated like anonymous callers for those features
  (`WC607`).
- **A non-ASCII `Authorization` or `x-api-key` made the caller anonymous** instead of
  refused. It is now a 401.
- **Templates named `.html.j2`, `.html.jinja`, `.svg`, `.xhtml` or `.HTML` were not
  autoescaped**, which allowed XSS. They are now escaped.
- **A handler's `Content-Length` could split responses.** A short one turned the rest of
  the body into the next response on a keep-alive connection. Framing headers
  (`content-length`, `transfer-encoding` and the hop-by-hop headers) set by handlers are
  now dropped.
- **A tool call whose arguments were garbled or not an object ran the tool with `{}`.**
  It is now refused before any approval gate, with the new code **`WC317`**.
- **Actuator calls queued behind a busy worker still ran after the e-stop.** They now get
  423 `WC502` when they reach the handler. An actuator whose caller has already timed
  out is not started (`WC203`).
- **A value that couldn't be serialised sent its traceback, with server paths, to the
  client.** The traceback is now logged only.
- **A behaviour returning a self-referential dict crashed the server process** with a
  stack overflow. It now fails that run cleanly.

- **Dependencies:** `rustls-webpki` 0.103.16 and `webpki-roots` 1.0.10, for RUSTSEC-2026-0382 and
  RUSTSEC-2026-0381. Certificate verification could accept distrusted emSign intermediates
  when calling model providers over HTTPS.

### Fixed — HTTP

- **Graceful shutdown drains.** A request in flight at SIGTERM used to get an empty
  reply, and idle keep-alive connections were never closed.
- **Slow clients over HTTP/2:** an h2c connection that went silent was held forever. It
  now hits the same header timeout as HTTP/1.
- **HEAD works on every GET route**, so `curl -I` and load-balancer health checks no
  longer get 405. OPTIONS on a path answers 204 with `Allow`. With CORS on, an OPTIONS
  without an Origin is no longer refused as a failed preflight.
- **CORS responses always carry `Vary: Origin`**, so a shared cache cannot replay a
  response that lacks CORS headers to a trusted origin.
- **Static files:**
  - a mount point now serves its `index` (`/docs` and `/docs/`);
  - a directory requested without its trailing slash redirects instead of breaking
    relative links;
  - `If-None-Match` uses weak comparison, so lists, the strong form and `*` work.
- **Oversized bodies:** a body declared over the limit is no longer buffered before the
  413, and `Expect: 100-continue` gets the 413 straight away.
- **Duplicate response headers:** a handler's own `Content-Type` or `X-Frame-Options`
  used to be sent next to the default. It now replaces the default.
- **Repeated request headers** are joined (cookies with `; `) instead of keeping only
  the last value.
- **Unsendable responses:** a handler status such as 42, or a header containing CR/LF,
  is now a coded JSON 500 (`WC002` from Python handlers, `WC001` otherwise) instead of a
  bare text 500.
- **Query and SQL parameters:**
  - `007`, `nan`, `inf`, `1e999` and 20-digit integers are no longer coerced to numbers,
    so ZIP codes keep their leading zero and NULLs no longer appear;
  - a malformed or non-object JSON body on a query route is a 400 `WC205` instead of
    inserting a row of NULLs.
- **Control plane:** `/_webcortexfoo` no longer matches it, a trailing slash works on
  control routes, and HEAD works on them.
- **Rate limiter:** each check no longer walks every key, which used to be O(keys)
  during a flood.
- **OpenAPI:**
  - query parameters of GET/DELETE routes are now documented;
  - `{*rest}` paths are valid;
  - `requestBody` is required only when the schema requires something.

### Fixed — agents, behaviours, flows and MCP

- **Provider calls retry:** twice, on connection refused and on
  408/409/429/500/502/503/504/529, honouring `retry-after` up to 10 s.
- **Provider errors:** an error with a text or HTML body is reported with its status
  (`WC304`) rather than as an unreadable body.
- **OpenAI-compatible tool calls:** a `finish_reason: "stop"` that carries tool calls
  (Ollama and vLLM send this) now runs the tools. It used to end the run with empty
  output.
- **Tool-call ids:** missing, empty or duplicate ids are made unique, so tool results
  pair with their calls.
- **Usage counts:** float counts are now charged instead of being counted as 0.
- **Sessions:**
  - a truncated tool call or an empty assistant turn no longer poisons the session,
    which used to make every later turn a provider 400;
  - sessions are bounded at 400 messages or 8 MB, dropping the oldest whole turns.
- **Approvals:** a decision after an approval's TTL no longer resumes the run.
- **Handoffs:** a handed-off agent resolves its context against this turn's input, not
  the session's first message.
- **Behaviours:**
  - one that caught `BehaviourHalted` could keep calling `ask` past its budget; it now
    cannot;
  - `ask_many` charges every answer it paid for;
  - integers beyond 64 bits survive the boundary in both directions.
- **Flows:** a failed pipeline records `flow_finished`, and a flow started on a spent
  budget runs nothing.
- **Ledger:** spend beyond 10,000 keys goes to an `(overflow)` line instead of being
  dropped.
- **MCP:**
  - `initialize` echoes the protocol versions 2024-11-05 and 2025-03-26;
  - invalid batch items, scalar messages, empty batches and object/array/bool/null ids
    get -32600 instead of a silent 202 or an echo;
  - responses sent by the client are ignored;
  - `tools/call` arguments that are not an object get -32602.
- **Declaration errors** for `max_tokens=0`, `context_window < 1` and NaN or negative
  `pricing`.

### Fixed — WebSockets and the device hub

- **A camera that never read its replies deadlocked the hub** after about 2,000 bad
  frames. Replies now go through a bounded queue.
- **A subscriber that stopped reading was held forever.** Sends now give up after a
  30 s stall, and quiet streams get a ping every 30 s.
- **RFC 6455 close codes:** protocol violations close with 1002, 1007 or 1009 instead of
  a bare TCP drop, and a client's close is echoed.
- **`max_fps` dropped on-rate frames:** a 10 fps camera with ±10 ms jitter lost 18 of 50
  frames. Admission now allows half an interval of tolerance (GCRA), and a flood is
  still capped.
- **Frame order:** frame `seq` order is consistent under concurrent pushes and pulls.
- **IP cameras:** concurrent snapshots of a pulled camera share one upstream fetch;
  40 snapshots used to mean 40 fetches.
- **Frame accounting:** oversized socket frames are now counted in `frames_rejected`.
- **Agent sockets:** a binary message on one gets `WC306` instead of hanging the client.
- **Watchers:** an `every` of `1e30` is refused at declaration instead of panicking the
  watcher.
- **`webcortex.client`** handles a hostile or broken server:
  - masked frames, reserved bits and opcodes, interleaved messages and bad control
    frames now raise `WebSocketError`;
  - the handshake is capped at 64 KB, and closes are echoed;
  - IPv6 `Host` headers are built correctly;
  - large fragmented messages are buffered in linear time.

  `DeviceConnection` reports the hub's replies and its close reason.
- **`Image`:**
  - refuses zero-size arrays;
  - refuses bytes whose content doesn't match the label (for example `b"junk"` labelled
    PNG, or JPEG labelled PNG);
  - handles NumPy scalars in lists.

### Fixed — the Python API

- **Response encoding:**
  - NaN and inf become `null`, so a NaN no longer produces invalid JSON;
  - an Enum encodes as its value (it used to dump the class dict);
  - datetimes are ISO 8601, bytes are base64, sets are sorted arrays, generators and
    async generators are arrays, and slotted dataclasses encode by field;
  - non-string dict keys are converted.
- **Handlers:**
  - `sys.exit()` or KeyboardInterrupt in an async handler no longer kills its event
    loop, which made every second later request time out;
  - callables that return coroutines are awaited: `async __call__`, sync wrappers of
    async functions, and `async def` behaviours;
  - positional-only parameters bind correctly;
  - a non-JSON body is a 400 `WC205` instead of a 500.
- **Responses:** headers may be a list of pairs (several `set-cookie`), a `content-type`
  header replaces the default, and a `str` body with a non-JSON content type is sent as
  written.
- **Schemas:**
  - recursive dataclasses, `tuple[...]`, Enum, TypedDict, Annotated and NewType are now
    described correctly;
  - one unresolvable forward reference no longer disables coercion for every parameter;
  - a default that isn't JSON no longer crashes boot.
- **Coercion** reaches date, datetime, UUID, Decimal, Enum, Literal, bytes, `list[Item]`
  and nested dataclasses. A value it cannot convert without loss is passed through
  unchanged, as before.
- **`resource()`:**
  - a non-INTEGER primary key is now required on create; every row used to get a NULL
    key;
  - `Optional[float]` columns are REAL;
  - names that aren't SQL identifiers are refused at declaration.
- **Tool names** derived from paths containing `.`, `*` or `~` are sanitised.
- **CLI:**
  - a bad `WEBCORTEX_PORT` or `--workers` is a `WC101` naming the setting instead of a
    traceback;
  - `mcp-config` honours `control_prefix`;
  - Windows `C:\…:app` targets work, and `pkg.mod:app` targets import from the current
    directory;
  - `.env` handles `export` lines and inline comments;
  - `new` refuses to overwrite with a clear message.
- **Starters:** a name containing quotes no longer generates an `api.py` with a syntax
  error.
- **TypeScript client (`typegen`):**
  - it now compiles under `tsc --strict` for every app; any route with a required
    parameter used to fail;
  - colliding or invalid method names are fixed;
  - unions, tuples and nullable enums are typed correctly.

### Changed

- HEAD on a GET route returns 200 instead of 405, and OPTIONS returns 204 with `Allow`.
- Query and path values that only look numeric (`007`, `+5`, `nan`, huge integers) bind
  as strings in declared queries and pages.
- A malformed JSON body is a 400 on query routes and on Python handlers.
- A handler's `Content-Length`, `Transfer-Encoding` and hop-by-hop headers are dropped,
  and its `X-Frame-Options`, CSP and `Content-Type` replace the defaults.
- `static_files("/", index=...)` replaces the default `/` discovery route. A directory
  requested without its slash redirects (301).
- Tokens without a subject get 401 `WC607` on `@principal` routes and sessions.
- MCP:
  - invalid ids and invalid batch items now get -32600;
  - non-object `params` or `arguments` get -32602;
  - "tools/call requires a name" is now `WC206`.
- Sessions keep at most 400 messages or 8 MB.
- Responses encode NaN as `null`, Enums as their value, datetimes with a `T`, and plain
  objects by their public attributes. A `str` parameter that receives an object, or an
  `int` parameter that receives `3.7`, passes the value through instead of `repr()` or
  truncating.
- `Image` refuses bytes whose type doesn't match the label.
- A WebSocket subscriber stalled for 30 s is disconnected.
- A pushed frame up to half an interval early is admitted.
- Explicit tool names with spaces, dots or slashes are refused at check time.

## [2.5.3] — 2026-10-17

Two fixes found while upgrading an app (a camera-monitoring proof of concept) to 2.5.2.

### Fixed

- **A 401 or 403 raised by the app's own code is no longer coded as a WebCortex auth
  failure.** `raise HTTPError(401, "wrong email or password")` in a login handler used to
  answer `WC601` with a hint about sending an API key, which sent people (and agents)
  looking for a credential problem that wasn't there. App-raised 401 and 403 errors that
  don't name a code now get **`WC609` "Unauthorized (raised by the app)"** and **`WC610`
  "Forbidden (raised by the app)"**, whose hints point at the handler's own message.
  WebCortex's own refusals keep their codes (`WC601`–`WC607`). An `HTTPError` that names
  its own `code=` is unchanged.
- **`webcortex status`, `doctor`, `halt` and `release` accept a JWT.** `--key` used to
  send whatever it was given as `x-api-key`, so an app that authenticates operators with
  JWTs had no way to reach `/_webcortex/status` from the CLI. A value that is a JWT (or is
  written `Bearer …`) is now sent as `Authorization: Bearer`, and `$WEBCORTEX_TOKEN` is
  read when neither `--key` nor `$WEBCORTEX_API_KEY` is set.

## [2.5.2] — 2026-10-17

Fixes from a second round of testing, aimed at what the first did not cover: the
2.5.1 changes themselves, WebSockets and the device hub under real clients (slow,
abrupt, oversized, hundreds at once), agent runs that are abandoned part-way, and
malformed or deliberately slow HTTP. No API changes.

### Fixed

- **An agent run whose request timed out, or whose client went away, stayed "in
  flight" in the status view forever** — over HTTP (504 or a dropped connection) and
  over an agent WebSocket (`agent_timeout`). It never reached `recent` or the per-agent
  tallies, and after 10,000 such runs new runs stopped being tracked at all. A dropped
  run is now recorded with the outcome `cancelled` and counted in a new per-agent
  `cancelled` tally; this includes a run resumed from an approval.
- **Slow and silent clients held connections forever.** No header read timeout was
  in effect (hyper applies one only when given a timer), so a client that connected
  and sent nothing, sent headers a byte at a time, or announced a body and never sent
  it kept a socket each, indefinitely. Headers (and an idle keep-alive connection) now
  have the request timeout, at most 30 s; the body must arrive within the route's
  timeout or the answer is **408 `WC216`** (a new code).
- **A malformed chunked body was answered 413 "body too large"**; it is 400 `WC205`.
- **A camera with `keep=1` always reported 0 fps** in the status view: the rate was
  measured over the ring buffer, which then holds one frame. It is measured over the
  last 32 arrivals.
- **A frame over `max_frame_bytes` sent on a device socket reset the connection with
  no reason anywhere.** The server logs a warning naming the device and closes with
  1009; frames refused as invalid (not an image, empty, too large, sent to a sensor)
  are counted as `frames_rejected` per device, so a camera sending garbage over a
  socket is visible in `/status` and `webcortex status`.
- A vanishingly small `max_fps` (e.g. `1e-300`) panicked on every frame; such a
  device now simply drops everything after its first frame.
- `GET /devices/<undeclared>/…` answered `WC201` "no route"; it is `WC501` "unknown
  device" (still 404), whose hint says how to declare one. A declared device's
  missing route, and paths outside the device prefix, are still `WC201`.
- Status percentiles for samples of 0 µs read `0.001 ms` against a maximum of `0.0`.
- `NO_COLOR=` (set but empty) disabled colour; per no-color.org only a non-empty
  value does.
- `webcortex.client.AgentSocket.ask` raised `WebSocketError` with the message only;
  the error now carries `.code` and `.hint` (and the message is prefixed `[WCnnn]`).

### Changed

- `WC505`'s hint says that telemetry which is not JSON at all is answered 400, the
  other `WC505` cases 422 (the statuses are unchanged).

## [2.5.1] — 2026-10-15

Fixes from black-box testing the published 2.5.0 wheel the way a new user and a coding
agent would: every starter, the README followed literally, `doctor`/`status`/`explain`,
the MCP endpoint over raw JSON-RPC, and deliberate breakage. No API changes.

### Fixed

- **A failed agent run's 502 carried no `x-webcortex-error` header**, so the request log
  and the status view filed it under the generic `WC300` beside the run's own `WC304`.
  The header now carries the run's code (failed runs only; a limit is still a 200).
- **A tool call missing a path argument failed as `WC201` "no route"** (`/items/{id}`
  became `/items/`), sending a model looking for a route that exists. It is now `WC206`
  `missing required argument "id"`, from agents, behaviours, flows and MCP alike.
- **Status percentiles could exceed the maximum** (`p95 0.256ms  max 0.162ms`; even
  p50 > max): bucket upper bounds are now capped at the exact maximum.
- `webcortex status --url` pointed at something that is not WebCortex crashed with a
  `JSONDecodeError` traceback; it is now `WC108` naming the problem. `webcortex doctor
  --url` said "nothing answered" when something had; it now says what answered.
- `webcortex tools` and `webcortex typegen` printed a traceback for an invalid app; they
  report `error[WC101]` like `check`.
- `webcortex dev`/`run` on a busy port printed a `RuntimeError` traceback; it is
  `error[WC104]` with its hint.
- `--port`/`--host` were silently overridden by `WEBCORTEX_PORT`/`WEBCORTEX_HOST`; the
  explicit flag now wins.
- The boot banner printed the app's version as the framework's (`webcortex 0.1.0`); it
  shows `webcortex 2.5.1  ·  myapp 0.1.0`.
- An agent's WebSocket upgrade was counted under "(no route)" in the status view; it
  counts against the agent's route.
- A `SyntaxError` in `api.py` was located "at <frozen importlib._bootstrap>"; it names
  the file and line, and the `WC102` hint names the actual module.
- `doctor --online` probed providers one after another (N unreachable endpoints took
  N × 3 s); probes now run concurrently.
- The `budgets` doctor warning carried `WC402` ("Token budget exhausted") for an agent
  with *no* budget; it no longer claims a code.
- "Did you mean" for an unknown tool preferred any name a few edits away (`move` →
  the agent `mover`) over the route's derived tool (`create_arm_move`); whole-word
  matches now win.
- A `start_halted` app reported `since_unix: 0`; it is the boot time.
- `priced_cost_usd` read `-0.0` when nothing was priced.
- Server logs carried ANSI colour codes when written to a file or a platform's log
  collector; colour is used only on a terminal, and `NO_COLOR` is honoured.

### Changed

- WebSocket error messages on device and agent sockets carry `code` and `hint`
  (`WC505`, `WC306`, `WC313`, `WC607`, `WC203`, or the run's `WC3xx`), like HTTP errors.
- MCP: `webcortex_status` with an unknown `section` and `webcortex_explain` without a
  `code` return `isError` with `WC206` instead of the whole document / `"" is not a WebCortex error code`;
  an unknown JSON-RPC method's hint lists the methods the server implements.
- Starter READMEs, `webcortex new` and the README quickstart point at `webcortex doctor`
  (which names the other keys a starter needs — the hub and robotics starters use three),
  list every template, and activate the venv so `webcortex` is on PATH. The README and
  docs no longer show `webcortex check` printing the boot banner's route summary.

## [2.5.0] — 2026-10-15

The diagnostics release: every failure says what it is and what to do about it, a
running app can be asked what it is doing, and `webcortex doctor` checks an app before
it runs. Built so a coding agent can debug a WebCortex app the way a person would.

**2.4.1 never reached PyPI** — its release run stopped at the `cargo audit` gate on
advisories published after it was tagged — so **2.5.0 ships everything in 2.4.1**
(below), including its one behaviour change: cross-origin browser requests that change
state are refused unless the origin is listed in `app.cors(...)`.

Measured, not claimed: on 18 scripted broken scenarios, failures with a stable code went
from 0/18 (2.4.0) to 18/18, with an explicit hint from 0/18 to 18/18, machine-readable
from 15/18 to 18/18, and visible in the live status view from 0/16 to 16/16. Rust-route
throughput is unchanged within noise; a flood of 404s is about 3% slower.
See [benchmarks/diagnostics/RESULTS.md](benchmarks/diagnostics/RESULTS.md).

### Added

- **Error catalogue with stable codes.** One table in the Rust core
  (`errors.rs`, `WC0xx`–`WC6xx`), read by Python through `_core.error_catalogue()`.
  Every HTTP error body gains `code` and `hint` beside the existing `status` and
  `message` (backward-compatible), and the `x-webcortex-error` response header. Agent
  runs that did not complete carry `code`/`hint` (`WC3xx` for a failure, `WC402` budget,
  `WC404` step limit, `WC312` cut off at max_tokens); failed steps carry `code`/`hint`
  (a tool that answered 422 shows `WC206`). MCP tool errors carry
  `structuredContent.error {code, message, hint}`; JSON-RPC errors carry
  `error.data {code, hint}`; watcher insights carry `code`. Reference:
  `docs/error-codes.md`.
- `HTTPError(status, message, *, code=None, hint=None)`.
- **`webcortex explain CODE`**, `webcortex explain --list [--json]`, and
  `GET /_webcortex/errors`.
- **`GET /_webcortex/status`** (admin scope, like the rest of the control plane):
  uptime and versions; requests per route pattern by status class with mean/p50/p95/p99/
  max latency; the last 100 failures (code, route, request id, time — no bodies or
  credentials) from HTTP, MCP, failed tool calls inside runs, agent runs and watchers;
  agent runs in flight and the last 50 (steps, tokens, cost from declared prices,
  outcome, code); budgets per agent/behaviour/flow; e-stop state; per-device fps, frames
  in/dropped, last-frame age, subscribers; watcher runs. Counting is lock-free per route.
  `app.status()`, and **`webcortex status [--url] [--json]`**.
- **MCP built-ins** on every app's endpoint, for callers who may read the control plane:
  tools `webcortex_status` (optionally one `section`) and `webcortex_explain`, and
  resources `webcortex://status` and `webcortex://errors`. A coding agent connected with
  `webcortex mcp-config` can ask what the app is doing. An app tool of the same name wins.
- **`webcortex doctor [--online] [--json]`**, `app.doctor()`, `webcortex.doctor(app)`:
  Python and core versions match, the app loads, the manifest validates, every model the
  app uses resolves (the runtime's own routing, via `_core.diagnose_models`; keys checked
  for presence, never printed), named env vars (API keys, JWT secret, upstream and camera
  bearer tokens, provider keys), security posture and actuator warnings, e-stop at boot,
  watchers, budgets, SQLite and template paths, the port (and a running instance's live
  e-stop). `--online` probes each provider endpoint with a 3 s timeout. Exit 1 on a failure.
- CLI failures are coded: `error[WCnnn]: …` and `hint:` on stderr, or
  `{"ok": false, "error": {…}}` on stdout with `--json` and always for `webcortex check`.
  An app that does not import is `WC102`; an invalid declaration `WC101`.
- FakeProvider: `fail:<message>` fails the call with that message, so failure paths are
  testable offline.
- `ModelProvider::base_url()`, `ProviderRegistry::diagnose()`, `DeviceHub::stats()`,
  `Device::recent_fps()`, `App::status()`, `App::recorder()`.
- `webcortex context`, the starters' `AGENTS.md` and the repository's `AGENTS.md` teach
  doctor, status, explain and the codes. Docs: `docs/diagnostics.md`,
  `docs/error-codes.md`.
- `benchmarks/diagnostics/`: the scripted failure suite and its scorer.

### Security (dependencies)

- `quinn-proto` 0.11.16 → 0.11.19 (RUSTSEC-2026-0338, RUSTSEC-2026-0340) and `rustls`
  0.23.45 → 0.23.46 (RUSTSEC-2026-0346, -0347, -0348, -0349): the nine advisories that
  stopped the 2.4.1 release. `rustls` is compiled in through `reqwest`'s client
  (providers, upstreams, cameras, webhooks — the server does not terminate TLS);
  `quinn-proto` is in `Cargo.lock` but not built for any target (`cargo tree -i
  quinn-proto --target all` is empty), and is updated so the audit gate passes.
  `cargo audit` is clean, and `pip-audit` of the docs toolchain is clean.
- Also from the open Dependabot group: tokio 1.53.3, hyper 1.12.0, hyper-util 0.1.21,
  http-body-util 0.1.5, jsonwebtoken 11.1.0, uuid 1.26.1, pyo3 0.29.3. (futures stays at
  0.3.33: the resolver keeps 0.3.34 back under the declared `rust-version`.)
- `rust-version` is now 1.88, the minimum jsonwebtoken 11 already required; the old 1.85
  declaration was wrong.

## [2.4.1] — 2026-10-07 (tagged, never published; shipped in 2.5.0)

A security release: a second adversarial pass over the 2.x surface. Details, and what
was checked and held, are in [SECURITY.md](SECURITY.md). No public API was
removed; one behaviour is new and can refuse requests that used to succeed (the first
item under *Changed*).

### Security

- **A tool argument could steer an in-process tool call onto a different route,
  skipping its approval gate** (high). The call's path was rebuilt from the arguments
  and routed again, while approval had been checked against the tool's name:
  `touch_note(id="purge")` ran a gated `POST /notes/purge`, and a `/` in a value could
  add segments. Scopes and the e-stop still applied. Path values are now percent-encoded
  as one segment, and `dispatch` refuses (400) a tool call whose path routes anywhere
  but the named tool's route.
- **Proxy parameter injection** (medium). Since 2.0.1 path parameters are decoded, and
  the decoded value was spliced into the upstream URL raw, so `/proxy/x%3Fadmin%3D1`
  reached the upstream as `/echo/x?admin=1`. Substituted values are now encoded.
- **Caller-supplied image URLs could aim an OpenAI-compatible server at internal
  addresses** (medium). Those servers fetch `image_url` themselves. An image `url` in a
  request may no longer name a loopback, private, link-local, shared or metadata host
  (`localhost`, `10.x`, `169.254.169.254`, `[::1]`, `0x7f.1`, …). URLs a tool returns are
  unchanged.
- **MCP batches** are capped at 32 messages: the rate limiter admits a batch as one
  request, and it could carry any number of tool calls (medium).
- A **pulled camera** is read only up to `max_frame_bytes`, instead of buffering the whole
  body and checking afterwards (low).
- **Camera and upstream errors no longer echo their URL** to the client — a camera URL
  can carry `user:pass@`. The full error is logged (low).
- **Failed credentials count against the rate limit** for the client's address;
  authentication used to fail before the limiter ran (low).
- **`x-request-id`** is echoed and logged only when it is at most 128 plain characters;
  anything else is replaced with a generated id (low).
- **`webcortex.client.WebSocket`** refuses messages larger than `max_message` (new keyword,
  64 MB by default) instead of trusting a server's 2⁶³-byte frame header, and refuses header
  values containing a line break (low).

### Changed

- **Cross-origin browser requests that change state are refused.** A `POST`, `PUT`,
  `PATCH` or `DELETE`, or a WebSocket upgrade, that a browser marks as cross-origin
  (`Sec-Fetch-Site`, or an `Origin` that is not the `Host`) now gets `403` unless the
  origin is listed in `app.cors(...)`. CORS only stopped a hostile page *reading*
  responses; it could still send a simple POST or open a socket, so any page the operator
  visited could call tools, release the e-stop or watch a camera on an app reachable
  from their browser. API clients, devices, `curl` and `webcortex.client` send neither
  header and are unaffected. To accept a cross-origin browser app, list its origin in
  `app.cors(...)`.

### CI

- Every action is pinned to a full commit SHA (the tag is in a comment); checkouts do
  not persist credentials; Pages permissions are granted to the deploy job only; the
  published wheels are built without sccache; the publish job runs only for a tag;
  `release.yml` has a concurrency group and timeouts. `zizmor` reports no findings.
- The dependency audit job also runs `pip-audit` over the docs toolchain.

## [2.4.0] — 2026-10-06

### Added

- `reasoning=` on `app.agent(...)` and `@app.behaviour(...)`: `none`, `low`, `medium` or
  `high`, sent as `reasoning_effort` on the OpenAI wire format (Ollama, vLLM, LM Studio,
  OpenAI) and ignored by the Anthropic provider. Current local models think before they
  answer by default, which through Ollama meant 20 to 50 seconds per call from a 4B model
  and, often, a reply that was all deliberation; `reasoning="none"` has the same model answer
  a watcher's question about a camera frame in about a second. Validated at declaration.

## [2.3.0] — 2026-10-01

The device hub: WebCortex sits between cameras and sensors on one side and agents
on the other. Devices stream in, agents look, and insights stream out to subscribers and
other systems. The Rust core does the work, and no Python runs per frame.

### Added

- **`app.camera(name, …)` and `app.sensor(name, …)`.** Frames and telemetry live in
  per-device ring buffers in the Rust core. A camera is **pushed** (WebSocket binary
  messages to `/devices/<name>/ws`, or an HTTP POST of the encoded image) or **pulled**
  (`source=` an IP camera's snapshot URL, fetched when a frame is asked for). Media types
  are sniffed from the bytes; `max_fps` and `max_frame_bytes` are enforced per device
  (429 over HTTP, a silent drop over WebSocket). Ingest and read are separately scoped
  (`devices:ingest`, `devices:read` by default).
- **Device tools.** `<name>_snapshot` (the newest frame as an image the agent sees, its
  age, and the latest telemetry), `<name>_telemetry` and `<name>_insights`, served in
  Rust and available over MCP.
- **WebSocket streams.** `/devices/<name>/stream` sends every frame (a JSON header, then
  the image as a binary message; `?frames=meta` for headers only), telemetry reading and
  insight as it happens. Slow subscribers are told how many events they missed instead
  of slowing the device down.
- **Watchers.** `app.watch(name, device=, agent=, input=, every=, max_runs_per_hour=,
  webhook=)` hands the newest frame and telemetry to an agent on a timer, skipping ticks
  where nothing changed (compared by content), and publishes the answer as an insight to
  subscribers, `<device>_insights`, the audit log and an optional webhook. A watcher's
  agent runs with exactly the watcher's `scopes`.
- **Agents over WebSocket.** Every agent route accepts a socket: send `{"input",
  "images"?, "session_id"?}`, receive `{"type": "step"}` as each step happens, then
  `{"type": "result"}`, and keep the socket for the next turn. `RunOptions.events`
  exposes the same step stream to Rust callers.
- **Browser pages.** `/devices/<name>/connect` turns a phone's or laptop's camera into
  the device; `/devices/<name>/view` is a live monitor of frames, telemetry and insights.
  Browsers may authenticate a WebSocket upgrade with `?access_token=`.
- **`webcortex.client`**, standard library only: `DeviceConnection` (a driver pushing
  frames and telemetry), `subscribe()` (a consumer of events), `AgentSocket` (a service
  driving an agent turn by turn), and a small RFC 6455 `WebSocket`.
- `GET /_webcortex/devices`; `devices` and `watchers` in `/health`, the security report,
  the boot banner and the context pack.
- **`webcortex new NAME -t hub`**: a pushed camera, a sensor, an inspector agent and a
  watcher with a webhook, and separate keys for operator, device and reader.
- Docs: [The device hub](docs/device-hub.md).

### Changed

- Connections are served with HTTP upgrades enabled.
- `App::authorize(method, path, principal)` matches a route and checks its scopes
  without running it; WebSocket upgrades use it.

## [2.2.0] — 2026-10-01

Agents that see, and machines they may only move with permission.

### Added — perception

- **`webcortex.Image`.** Return one from any handler, alone or nested anywhere in the
  result, and an agent calling that tool receives the picture itself. Constructors:
  `from_array` (NumPy `uint8` arrays or nested lists, encoded as PNG with the standard
  library; `bgr=True` for OpenCV frames), `from_bytes` (the type is sniffed), `from_path`,
  `from_pil`, `from_url`. Neither NumPy nor Pillow is a dependency. A route annotated
  `-> Image` advertises the shape in OpenAPI.
- **Images in agent runs.** The runtime lifts each `{"$image": …}` marker out of a tool
  result *before* bounding, leaves a placeholder in the text, and attaches the image to
  the `tool_result`. It works in both wire formats: Anthropic image blocks, and for
  OpenAI-compatible servers (local vision models), `image_url` parts in a user message
  after the tool messages. Step records and the audit log keep each image's size, never
  its base64.
- **Images with the input.** Every agent endpoint takes `"images": [...]` (up to 16, each
  5 MB at most, as `{"media_type", "data"}` or `{"url"}`). A bad item is a 400 that names it.
- **`max_images` (default 4).** Only the newest images stay in context as pixels; older
  ones become a line of text, counted in `usage.images_dropped`. A camera tool called in a
  loop no longer resends every frame on every step.
- **MCP image content.** `tools/call` returns tool images as `image` items, so Claude Code
  and other MCP clients see the frame. `structuredContent` holds the redacted value.

### Added — physical tools

- **`actuator=True`** on any route marks it as moving hardware. MCP `tools/list` reports
  it, with `destructiveHint` and `openWorldHint`.
- **An emergency stop.** `POST /_webcortex/halt` (with an optional `reason`) and
  `POST /_webcortex/release`, `GET /_webcortex/halt`, plus `webcortex halt` and
  `webcortex release` on the command line. While halted, every actuator answers 423
  before its handler runs. The check sits in `App::dispatch`, so HTTP, agent tool calls,
  behaviours, flows, MCP and approvals granted after the halt are all refused. Reads keep
  working. Halting and releasing are audited, `/health` reports `halted`, and both routes
  need `webcortex:admin`.
- **`WebCortex(..., start_halted=True)`** boots with the stop engaged, so a crash and
  restart does not re-arm hardware.
- **`security_report()["actuators"]`** and `actuator_warnings`. The boot banner and the
  context pack flag actuators with no authentication, with no scope, or exposed to agents
  without `approval="required"`.
- **`webcortex new NAME -t robotics`.** A simulated two-joint arm, gripper and camera; an
  inspector agent that only looks and an operator agent whose every move needs approval;
  `observe` and `operate` scopes; joint limits enforced in code; boots halted. Replace the
  `Cell` class with your driver.
- Docs: [Vision and robotics](docs/vision-and-robotics.md).

### Changed

- `FakeProvider` reads the text of a message that carries images, and appends
  ` [saw N image(s)]` when the last message held any, so offline tests can see pixels
  arrive.
- The DESIGN roadmap puts perception and physical tools ahead of SSE streaming.

## [2.1.1] — 2026-09-30

### Fixed

- **MCP results for tools that return a list or a scalar.** `tools/call` put the tool's raw
  JSON in `structuredContent`, but the protocol requires an object there, and strict clients
  (Claude Code among them) reject the bare value as malformed — which made every `list_*`
  resource route unusable as a tool even though the call succeeded. A non-object result is
  now wrapped as `{"result": …}`; objects pass through unchanged, and the text content is
  still the raw JSON. Found by recording Claude Code driving a scaffolded app over MCP.

### Corrected

- 2.1.0's note said fat LTO made wheels "a little faster and smaller". Measured on the same
  app and routes with ApacheBench, throughput did not change beyond run-to-run noise; the
  wheels are about 3% smaller (5.43 → 5.26 MB on macOS arm64). The note below now says so.

## [2.1.0] — 2026-09-30

### Added — for the author who is a model

- **Every starter ships `AGENTS.md` and `CLAUDE.md`.** `webcortex new` writes the rules a
  coding agent needs in this project — declare, don't compute; `tool=True` and scopes on
  every route; `approval="required"` on anything destructive; agents cannot exceed their
  caller; keep it to one file — with the commands to run before starting
  (`webcortex context`) and after every change (`webcortex check`). `CLAUDE.md` imports it
  with Claude Code's `@AGENTS.md` syntax; Codex, Cursor and most agents read `AGENTS.md`
  directly.
- **`webcortex mcp-config`** prints the MCP client configuration for the app — streamable
  HTTP at `/_webcortex/mcp` with the API key as the `x-api-key` header, so the client gets
  exactly that key's scopes — and the `claude mcp add --transport http …` line. Plugging an
  app into Claude Code, Claude Desktop or Cursor is one command.

### Changed

- **Release builds use fat LTO** (`lto = "fat"`, was thin): the whole program is optimised as
  one unit. Measured: wheels about 3% smaller; throughput unchanged within noise (see 2.1.1).
- `client/`, where `webcortex typegen` writes by default, is ignored by git.

## [2.0.1] — 2026-09-29

### Fixed

- **Path parameters are percent-decoded.** A captured path segment reached the
  query, the Python handler and the tool arguments exactly as it appeared on the
  wire, so `GET /books/by-author/Frank%20Herbert` bound `author = "Frank%20Herbert"`
  and matched nothing, and `GET /books/%31/blurb` handed an `id: int` handler the
  string `"%31"`. The router now decodes each captured value once, *after*
  matching, so an encoded `%2F` can never become a segment separator and change
  which route is chosen; a value that is not valid UTF-8 once decoded is kept as
  sent. Query-string values were already decoded and are unchanged.

## [2.0.0] — 2026-09-17

The orchestration generation. The version jumps from 0.3 to 2.0 because this
is a second design rather than a polish of the first: 0.3 established that one
declaration is a route, a tool and a document; 2.0 establishes that agents,
behaviours and flows compose under one budget, and that the application can
describe itself to the model writing it.

### Added — orchestration

- **Every agent is a tool.** An agent is mounted at `/agents/<name-with-hyphens>` (or
  `expose_at`) and exposed under its own name, so
  `app.agent("editor", tools=["researcher", "writer"])` is the whole
  supervisor/worker pattern. Workers run as delegates of the supervisor, one
  nesting level deeper, against the supervisor's budget.
- **Handoffs.** `app.agent(..., handoffs=["billing"])` adds a
  `transfer_to_billing` tool. Calling it moves the conversation to the target
  agent — its system prompt, tools and context apply from the next step —
  while the budget and the caller's authority carry over. Authority is
  re-derived from the original caller and filtered by what the previous agent
  held, so it can only shrink. The result records the `path`. A declared tool
  that collides with a handoff's `transfer_to_<name>` is a boot error.
- **Flows.** `app.flow(name, pipeline=[...] | parallel=[...] | route={...})`
  declares an orchestration as data, executed in Rust. Steps are any tools;
  agent results are unwrapped for the next step; `{"tool": ..., "input": {...}}`
  maps arguments with `$`, `$.path`, `$input` and `$input.path`. Routers
  classify with a forced structured call on the `fast` tier and fall back to
  `default`. A flow is itself a tool and a route.
- **Sessions.** Agent routes accept `session_id` (and `reset`); the
  conversation is kept between requests, keyed by principal as well as id;
  anonymous callers, who all share one identity, are refused a session.
  In memory, bounded (`session_capacity`) and expiring (`session_ttl_secs`).
- **Approvals that resume.** `GET /_webcortex/approvals` lists suspended
  runs; `POST /_webcortex/approvals/{id}` with `{"approve": bool, "note"}`
  continues one — executing or refusing the gated call, then the **rest of
  the interrupted turn**, then the loop. A denial reaches the model as a tool
  error carrying the note. Decisions are consumed; runs expire after
  `approval_ttl_secs`.
- **A shared budget.** The outermost agent, behaviour or flow creates a
  `SharedBudget` from its `token_budget`; it travels with every in-process
  call, and nested runs charge the same counter. `usage.tree_tokens` reports
  the total. This generalises the 0.3 depth counter: a per-frame limit is not
  a per-request limit. Token arithmetic saturates, so an upstream reporting an
  absurd `usage` cannot wrap the counter and reopen an exhausted budget.
- `ctx.gather(...)` and `ctx.ask_many(...)` run tool calls and model calls
  concurrently from a behaviour — one wait instead of a loop of round trips —
  with the same admission, scoping, gating and charging as `call` and `ask`.
- `WebCortex(agent_timeout=600)`: agent, flow and behaviour routes have their
  own ceiling. They used to share the 30-second `request_timeout`, which cut a
  multi-step run off with a 504 and lost it.

### Added — token economy

- `app.models(**aliases)`: name tiers once (`default`, `fast`, `local`, …)
  and use them anywhere a model is named. `default` and `fast` are built in.
- **OpenAI-compatible provider**, selected by prefix (`ollama/…`, `openai/…`,
  `gpt-*`, or a name from `app.provider(...)`). This is how Ollama, vLLM,
  LM Studio, Groq and OpenRouter arrive. `ollama/<model>` needs no key.
  Conversations stay in one canonical shape; the provider translates at its
  boundary, so a session can move between providers.
- **Prompt caching** on Anthropic (`cache=True`, the default): the system
  prompt, context and tool definitions are cached across the steps of a run.
  Usage reports `cache_read_tokens` and `cache_write_tokens`.
- **Tool-result bounding.** `tool_result_limit` (default 16 KB) caps what the
  model sees of any result, with a marker; the step record keeps the whole
  value.
- **Compaction.** `context_window` is checked against the *measured* input of
  the last call; older turns are summarised with `compact_with` (default the
  `fast` alias), keeping `keep_recent` messages verbatim. The cut lands on an
  assistant turn so tool pairs stay intact. A failed compaction is recorded
  as a step naming the model, and the run continues uncompacted; the next
  attempt waits 2, then 4, 8… steps, so a summariser that keeps failing is not
  called on every remaining step.
- **The ledger.** `GET /_webcortex/usage` reports tokens by caller and model,
  and dollars only from prices declared with `app.pricing(...)` — `null`, not
  zero, where none are.
- Structured output is now *forced* (`tool_choice`) on both providers, and
  JSON is recovered from prose or code fences when a small local model answers
  in text.

### Added — context and memory

- `app.context(name, sql=|data=|@decorator)`: named providers resolved at run
  start and injected into the system prompt as delimited blocks, bounded by
  `max_chars`. Agents name them with `context=[...]`; behaviours read them with
  `ctx.context(name)` and may only read what they declared.
- `app.memory(name)`: a per-principal key-value store as four Rust-executed
  tools (`remember`, `recall`, `search`, `forget`). `app.agent(memory=...)`
  adds them plus a usage hint. Memory, and any route that binds `@principal`,
  answers 401 to anonymous callers for the same reason; a context provider
  binds it as NULL for them.
- `@principal` binds the **root** principal — the human behind any chain of
  agent delegation — in `app.query` and `app.context` parameters.

### Added — AI-native development

- `webcortex context`: the context pack — the app described for a coding
  model, derived from the manifest, plus a cheat sheet of the API.
- `webcortex evolve "..."`: a model proposes an extension anchored on the
  context pack, using the app's own aliases and providers (so `--model fast`
  can be a local model). Prints a proposal; never edits files.
- `webcortex new --template orchestration`.
- `scout/`: a stdlib-only local-model reviewer for this repository, with a
  launchd installer, that appends suggestions to a Markdown file.
- `WEBCORTEX_FAKE_PROVIDER=1` selects a deterministic fake provider, and
  `tests/test_orchestration.py` drives handoffs, sessions, approval resume,
  flows, memory, context, `gather`, `ask_many` and the ledger over HTTP with
  no key. Agents were previously untested end to end.
- Control plane: `/flows`, `/contexts`, `/models`, `/usage`, `/approvals`.
  `/health` counts flows, sessions and pending approvals.

### Changed

- **An agent without `expose_at` now has a route** at `/agents/<name-with-hyphens>`,
  guarded by `expose_scopes` (default `scopes`). An agent declared with no
  scopes is therefore a public route; `webcortex security` reports it.
- `app.agent(model=...)` is optional and defaults to the `default` alias;
  `@app.behaviour(model=...)` likewise.
- A missing `input` on an agent route is a 400, not a 500.
- An app with agents but no hosted key boots without the previous warning
  when a local model could serve them; a run that needs a missing key fails
  with a message naming the variable.
- `Request.user` exists (it was documented in 0.3 but not implemented).
- The agent runtime now propagates nesting depth into its tool calls. In 0.3
  it reset depth to zero, so an agent calling a behaviour calling the agent
  bypassed the nesting ceiling that behaviours alone respected.
- Unused dependencies are gone: five Rust crates (`anyhow`, `thiserror`,
  `hmac`, `async-stream`, `pin-project-lite`), four features nothing used
  (sqlx `json` and `macros`, reqwest `stream` and `charset`), and `httpx` from
  the `dev` extra.
- `app.check()` no longer embeds a full OpenAPI document that nothing read
  (every banner and `webcortex check` built one); `app.openapi()` has it.
- The manifest no longer carries fields the runtime never read: `stream` on
  agent ops (results are not streamed yet), `handler` on behaviour ops (it is
  on the behaviour), `validate_body` on routes (body validation was never
  implemented) and `server.python_workers` (workers are passed to `serve`).
- Naming a behaviour declared with `tool=False` in an agent's or a
  behaviour's `tools` is a boot error. It used to pass `check()` and then
  never be callable.
- `temperature` is unset by default and sent only when an agent or behaviour
  sets it: Claude Opus 5, Opus 4.7/4.8 and Sonnet 5 reject sampling parameters
  with a 400. Compaction, flow routing and `evolve` no longer set one.
  `max_tokens` defaults to 16,000 (4,096 left a thinking model little room for
  its answer), and a response cut off at `max_tokens` ends the run with status
  `max_tokens` instead of `completed`, without running any tool call in it.

### Fixed

- Percent-decoding panicked on a `%` followed by a multi-byte character (a 500
  through the request path's panic boundary). The three copies of the decoder,
  for query strings, the file server and the proxy path-traversal check, are
  now one that works on bytes.
- A behaviour treated any failed tool call whose error mentioned "508" (say,
  "order 5080 not found") as the nesting ceiling and halted, instead of
  raising an exception it could catch. It now matches the status the runtime
  reports.
- `security_report()["gated_tools"]`, and with it `webcortex check`, the
  startup banner and the context pack, listed a gated route without an
  explicit `tool_name` as `METHOD /path`. It now uses the tool name agents
  call, as `/_webcortex/security` always did.
- A handler parameter annotated `Request` in a module that uses
  `from __future__ import annotations` was bound as an ordinary required
  input instead of receiving the request. Annotations are resolved first now.
- The `webcortex dev` / `run` banner printed the declared host and port even
  when `WEBCORTEX_HOST` or `WEBCORTEX_PORT` moved the server. It prints the
  address that binds.
- `sqlite://:memory:` served no tables: `run()` applied the DDL on its own
  `sqlite3` connection, a separate database the runtime never saw. The runtime
  now applies the DDL through its pool at startup, and holds an in-memory
  database on one long-lived connection so every request sees the same data.
- A body over the 32 MB limit could get a connection reset instead of its
  413: the server stopped reading and closed while the client was still
  sending. It now reads and discards up to 8 MB more (for at most 2 s) before
  answering, so the 413 arrives; a larger overshoot is still cut off.

### Security

- `rustls` 0.23.43 → 0.23.45 (and `rustls-webpki` 0.103.13 → 0.103.15 with
  it) in `Cargo.lock` for [RUSTSEC-2026-0285]: TLS 1.3 handshake messages were
  accepted across encryption-level boundaries. The advisory was published on
  14 September, after this release was reviewed, and the release gate's
  `cargo audit` rightly refused it. `rustls` is transitive, via reqwest's TLS
  for outbound calls to model providers and proxied upstreams; no API is
  involved.

[RUSTSEC-2026-0285]: https://rustsec.org/advisories/RUSTSEC-2026-0285

### Verified

355 tests (106 Rust, 249 Python). Clippy clean. `cargo audit` reports no
vulnerabilities.

## [0.3.2] — 2026-08-31

### Fixed

- **The extension imports on CPython 3.14.7 again.** 0.3.1 and earlier fail with
  `ValueError: module functions cannot set METH_CLASS or METH_STATIC`. The cause
  was pyo3 0.29.1, fixed upstream in 0.29.2 — but `Cargo.lock` still pinned
  0.29.1 while `Cargo.toml` required 0.29.2. Cargo resolves the newer version at
  build time, so builds were correct; `Swatinem/rust-cache` keys off `Cargo.lock`
  though, so CI kept restoring objects compiled against the broken version and
  the fix looked falsified for a day. The lock now pins 0.29.2, and the cache key
  hashes `Cargo.toml` too.

### Added

- **GIL-enabled CPython 3.14 is supported again**, and `cp314` wheels are
  published. 0.3.1 dropped both on the strength of the failure above, which was
  never a real incompatibility. Supported: 3.12, 3.13, 3.14 and free-threaded
  3.14 (`3.14t`).
- The documentation site is deployed to Railway.

### Security

- `h2` 0.4.15 → 0.4.19 in `Cargo.lock` for [RUSTSEC-2026-0258] (unbounded empty
  DATA frames). The advisory landed 17 Aug, between this release being cut and
  it being published, and the release gate's `cargo audit` rightly refused to
  ship it. `h2` is a transitive dependency (via hyper); no API involved.

[RUSTSEC-2026-0258]: https://rustsec.org/advisories/RUSTSEC-2026-0258

## [0.3.1] — 2026-08-06

Packaging and supported-interpreter corrections. No library behaviour changed.

### Removed

- **GIL-enabled CPython 3.14 is no longer supported**, and no `cp314` wheel is
  built or published. The extension cannot be imported on CPython 3.14.7:
  `ValueError: module functions cannot set METH_CLASS or METH_STATIC`. 3.12,
  3.13, 3.14.6 and the free-threaded 3.14 build are all unaffected, so this is
  neither a regression here nor a free-threading problem. Publishing a wheel
  that installs cleanly and then fails at import is worse than publishing none —
  the error arrives later, further from its cause. Use 3.13 or `3.14t`.

  0.3.0 still carries its `cp314` files; PyPI is immutable. The investigation,
  including what has been ruled out, is in AGENTS.md §11.

### Fixed

- The sdist now contains `LICENSE`. Declaring `license = { text = "Apache-2.0" }`
  makes maturin write `License-File: LICENSE` into the metadata, and PyPI
  enforces that claim — 0.3.0's sdist was rejected with
  `400 License-File LICENSE does not exist in distribution file` and that release
  shipped wheels only. Wheels were unaffected because maturin copies the file
  into `.dist-info` itself.
- The README no longer says the project is unpublished. It is the
  `long_description`, so that text was the PyPI landing page.

### Added

- `AGENTS.md`: a machine-facing reference for AI coding tools — the full API
  surface with exact signatures and defaults, the parameter-binding order, the
  scope and delegation model, and the failure modes that are cheap to hit and
  expensive to diagnose.
- CI reports the resolved interpreter and any `_core` import failure as workflow
  annotations. `3.14` is a moving target that `uv` re-resolves per run, so the
  same commit could pass and fail half an hour apart with no way to tell why.

## [0.3.0] — 2026-08-04

The first release intended for other people to install.

### Renamed

The project is now **WebCortex**. It was developed as *Pylon* and briefly carried
the name *Rango*; both are taken on PyPI.

- Import and CLI: `webcortex` (`from webcortex import WebCortex`, `webcortex dev`)
- Distribution on PyPI: **`web-cortex-framework`**. Unlike the earlier names,
  this one is not forced — both `web-cortex-framework` and `webcortex` are free.
  The longer distribution name is the project's chosen identity; the shorter
  import name is for ergonomics, the way `djangorestframework` imports as
  `rest_framework`.
- Crates: `webcortex-core`, `webcortex-py`
- Environment variables: `PYLON_*` → `WEBCORTEX_*`
- Control plane: `/_pylon/*` → `/_webcortex/*`
- Generated API keys: `pyl_…` → `wcx_…`
- OpenAPI extensions: `x-pylon-*` → `x-webcortex-*`

**This is a breaking change for anyone running v0.1–0.2.** No migration path is
provided; nothing was published, so nothing depends on the old names.

### Security

Six issues found by an adversarial review and fixed. Full detail, including what
was *not* tested, in [`SECURITY.md`](SECURITY.md).

- **Critical** — `jsonwebtoken` panicked inside `decode` because no crypto
  provider feature was enabled. Reachable pre-auth by any client sending an
  `Authorization` header; severed the connection with no status line and broke
  every JWT-configured app.
- **High** — no panic boundary on the request path. Now wrapped in
  `catch_unwind`; a panic becomes a 500 for that request, logged, never returned.
- **High** — proxy path traversal usable as an SSRF primitive: a path parameter
  could climb out of the upstream prefix.
- **High** — unbounded behaviour recursion exhausted the worker pool. Each nested
  invocation got a fresh step budget, so `max_steps` never bounded the total.
  Bounded now by `server.max_invocation_depth` (default 8).
- **Medium** — Python tracebacks were returned to clients. Now log-only;
  `WEBCORTEX_DEBUG_ERRORS=1` opts back in.
- **Low** — client input faults surfaced as 500s. `QueryError` now separates
  caller fault (400) from internal fault (500).

Also: JWT expiry leeway was silently inheriting the library's 60-second grace.
Now explicit (`leeway_secs`, default 30) with `exp` required.

### Changed

- `requires-python` is now `>=3.12`. The previous `>=3.11` was never verified;
  3.12 and 3.14 (free-threaded and GIL) are tested.
- Incremental compilation disabled for the dev profile — artifacts had reached
  several GB across rebuild cycles.

### Added

- 54-test adversarial suite (`tests/test_pentest.py`) covering auth bypass,
  injection, traversal, SSRF, privilege escalation, exhaustion, and disclosure.
- `LICENSE` (Apache-2.0), matching the declared license.
- CI: test matrix and multi-platform wheel builds.

### Verified

251 tests (66 Rust, 185 Python). Clippy clean. Soak: 1,786,805 requests over
120 seconds, 0 errors, 0 panics, memory at steady state.

## [0.2.0] — unreleased

Production hardening and the frontend story: authentication (API keys + JWT) with
scope enforcement, CORS, rate limiting, security headers, request IDs, graceful
shutdown, server-rendered pages via minijinja, static file serving, the agent
runtime with approval gates and runtime-enforced budgets, an audit trail, and
TypeScript client generation.

## [0.1.0] — unreleased

Initial proof of the core idea: a Python declaration layer compiled to a manifest
and executed by a Rust runtime, where routes that are queries, proxies, or static
responses never enter the interpreter — and every route marked `tool=True` is
simultaneously a REST endpoint, an OpenAPI operation, and a live MCP tool.
