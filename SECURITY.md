# Security review — v0.3

An adversarial review of WebCortex conducted against its own controls: authentication,
authorization, injection, traversal, SSRF, resource exhaustion, and information
disclosure, plus stress and soak testing.

**Six issues were found and fixed.** Every one now has a regression test in
[`tests/test_pentest.py`](tests/test_pentest.py), because a security control that
silently stops working looks exactly like one that is working.

This document reports what was tested and what was found. It is not a claim that
the framework is secure — see [Limits](#limits-of-this-review).

---

## Findings

### 1. Remote DoS and total auth failure via JWT — **Critical**, fixed

`jsonwebtoken` 11 requires exactly one crypto-provider feature to be selected.
Neither was enabled, so the library **panicked inside `decode`**.

The panic was reachable *before* any validation, by any unauthenticated client
sending `Authorization: Bearer <anything>`. The connection was severed with no
status line. Any application configuring JWT auth was completely broken, and the
failure mode — a dropped connection rather than an error — is close to the worst
case for diagnosis.

Missed by the original test suite because those tests only exercised JWT
*configuration validation*, never a token decode.

**Fix:** `features = ["rust_crypto", "use_pem"]`, both load-bearing —
`rust_crypto` supplies the provider, `use_pem` supplies the RSA/EC PEM parsers
that `default-features = false` had removed.

### 2. No panic boundary on the request path — **High**, fixed

Finding 1 was severe partly because nothing contained it. A panic anywhere in
request handling propagated out and killed the connection.

**Fix:** the request path is wrapped in `catch_unwind`. A panic now becomes a 500
for that one request, with the detail logged and never sent to the client.
Defence in depth: this class of dependency bug will now be visible instead of
mysterious.

### 3. Proxy path traversal → SSRF primitive — **High**, fixed

A path parameter substituted into a proxy `rewrite` template could contain
traversal segments and climb out of the intended upstream prefix. Confirmed:
`GET /proxy/..` caused the upstream to receive `/` rather than `/echo/..`.

Where the upstream is an internal service, this turns a deliberately narrow
proxy into a general request-forgery primitive against it.

**Fix:** path parameters are rejected if they contain `..`, `/`, `\`, or a NUL,
checked both raw and after double percent-decoding; the assembled path is then
re-checked for traversal segments before the request is issued.

### 4. Unbounded behaviour recursion exhausts the worker pool — **High**, fixed

A behaviour that calls itself recursed without limit. Each nested invocation
received a **fresh step budget**, so the per-behaviour `max_steps` cap never
bounded the total — and every level held a Python worker thread while waiting on
the level below.

Confirmed empirically. With a recursion bomb running, **0 of 60** subsequent
behaviour requests completed; without it, **60 of 60** completed in 6.0s. One
request could permanently deny every Python-backed route in the application.

The 30-second request timeout returned a 504 to the *caller* but did not stop
the work, so the leak persisted after the client gave up.

**Fix:** `WebCortexRequest` now carries an invocation `depth`, incremented on every
in-process tool call and enforced against `server.max_invocation_depth`
(default 8) before a behaviour or agent op runs. Exceeding it returns 508 Loop
Detected, surfaced to the behaviour as a clean halt. After the fix the bomb is
stopped in 0.01s and the pool recovers fully.

### 5. Python tracebacks returned to clients — **Medium**, fixed

An unhandled exception in a handler or behaviour returned the full traceback in
the response body, disclosing absolute file paths, dependency versions, and code
structure.

**Fix:** tracebacks are always written to the server log and never to the
response. Set `WEBCORTEX_DEBUG_ERRORS=1` to opt back in during development.

### 6. Client input faults reported as server faults — **Low**, fixed

A bad parameter type reached SQLite and surfaced as a 500. Beyond inflating
error budgets and paging on-call for client mistakes, conflating the two makes
genuine server faults harder to spot.

**Fix:** `QueryError` distinguishes caller fault (400) from internal fault (500).
Detail stays in the log; the client is told only which side is at fault.

### Also corrected: implicit 60-second JWT expiry grace

`jsonwebtoken` defaults to 60 seconds of leeway on `exp`, so a token expired a
minute ago still authenticated. That is the library's documented default rather
than a bug, but a framework inheriting it silently is a surprise.

Now explicit and configurable (`leeway_secs`, default 30), with `exp` stated as
required so a future library default cannot start accepting non-expiring tokens.

---

## What held under attack

No issue found in any of these. Each has regression tests.

**Authentication.** Key prefix/suffix/case forgery; empty keys; non-Bearer
`Authorization` schemes. JWT `alg=none`, signature stripping, payload tampering
with a retained signature, forged signatures, algorithm confusion (HS256→HS512),
expired tokens, and tokens with no `exp` — all rejected.

**Authorization.** Scope matching is exact, not prefix-based: a token claiming
`admin:readonly` does not satisfy `admin`. The MCP tool list is filtered per
caller — a reader sees 3 tools where an admin sees 6 — and calls cannot exceed
the caller's scopes. Approval gates hold over MCP and cannot be laundered by
wrapping the gated tool in a behaviour. Agent and behaviour scopes are
intersected with the caller's, never unioned.

**Injection.** SQL injection through path parameters, query strings, and JSON
bodies: parameters reach SQLite as bound data, never syntax. `1 OR 1=1` in a
`LIMIT` produces a *type error*, which is the proof parameterisation held. Stored
XSS is escaped on render. Stored template syntax is not evaluated (no SSTI). CRLF
in a handler-supplied header value does not forge response headers. Spoofed
identity headers (`x-user`, `x-scopes`, …) confer nothing.

**Traversal.** Ten encodings of static path traversal — including double
encoding, overlong UTF-8, `..;/`, and NUL truncation — all refused. Symlinks
pointing outside the static root are not followed. Dotfiles are never served.

**Resource limits.** 33 MB bodies rejected; 400-deep nested JSON, 5,000 query
parameters, and 60 KB URLs all handled without crashing; malformed JSON and six
malformed MCP payload shapes handled cleanly.

**Disclosure.** Errors carry no SQL, no SQLite strings, no Rust source paths, no
backtraces. Protected routes answer 401 rather than 404, so route existence is
not probed via status codes. No `Server` or `X-Powered-By` version advertising.

**CORS.** Untrusted origins are not reflected, including `null` and
suffix-confusion attempts (`https://allowed.test.evil.test`). Preflight from an
untrusted origin is refused. `*` with credentials is rejected at boot.

---

## Stress and soak

M-series arm64, CPython 3.14.4 free-threaded, 24–32 concurrent clients.

| Route kind | req/s | p50 | p99 |
|---|---:|---:|---:|
| Static (Rust) | 29,287 | 0.69 ms | 2.66 ms |
| Query (Rust + SQLite) | 22,317 | 0.92 ms | 2.88 ms |
| Page (Rust + minijinja) | 21,869 | 0.95 ms | 2.98 ms |
| Static files (Rust) | 21,633 | 0.91 ms | 4.31 ms |
| Python handler | 8,675 | 2.51 ms | 7.02 ms |
| Insert (Rust + SQLite) | 2,461 | 2.92 ms | 119.21 ms |

**Soak: 1,786,805 requests over 120 seconds, 0 errors, 0 panics.**

Memory reached steady state rather than leaking. Growth per 5s interval
decelerated across the run and the second half was **negative** (+15.6 MB then
−3.1 MB), settling at ~286 MB and holding at idle. The larger figure seen on a
short run (+197 MB) is cold-start warm-up to working set, not accumulation.

Two things worth knowing rather than fixing:

- **SQLite writes have a long tail** (p99 119 ms). SQLite serialises writers;
  this is the database's property, not the framework's. It is a reason to
  prioritise the Postgres dialect.
- **The load generator is stdlib Python** and is likely the ceiling on the
  ~21–29k rows. These are floors, not maxima. A proper benchmark against
  Django/FastAPI still needs `wrk`/`oha` on a tuned host, and is still owed
  before any performance claim.

---

## Limits of this review

Stated plainly, because a security document that only lists successes is
marketing.

- **Self-review.** Same author, same blind spots. Findings 1 and 4 were missed by
  the original suite for exactly that reason.
- **Not tested:** TLS termination (WebCortex serves plaintext and expects a
  terminating proxy), HTTP/2-specific attacks, request smuggling, slowloris and
  header-read timeouts, timing side channels measured statistically rather than
  by construction, and the live provider paths (Anthropic and
  OpenAI-compatible).
- **No fuzzing.** The manifest parser, the JSON-RPC surface, and the router are
  all reachable pre-auth and deserve a fuzz harness.
- **Dependency audit is now wired into CI** (`cargo audit` on every push). It
  found one advisory on its first run, documented below.
- **Rate limiting is per-process and keys anonymous traffic by socket address.**
  Behind a load balancer every anonymous caller shares one bucket, which
  degrades legitimate users rather than attackers. `X-Forwarded-For` is
  deliberately not trusted — it is client-controlled — but that means the
  limiter needs an explicit trusted-proxy configuration before it is useful at
  the edge.
- **No CSRF or session support.** The page layer suits internal tools, not
  public authenticated browser apps.
- **A behaviour holds a worker thread for its whole run.** Correct for
  procedures measured in seconds, wrong for ones measured in hours.

## Known advisories

**RUSTSEC-2023-0071 — Marvin Attack in `rsa` 0.9.x** (medium, 5.9). Reached
transitively via `jsonwebtoken`. No upstream fix exists.

**Assessed as not exploitable in WebCortex**, and the exception is recorded with its
reasoning in [`.cargo/audit.toml`](.cargo/audit.toml) rather than silenced on a
command line. The advisory concerns RSA *private key* operations — PKCS#1 v1.5
decryption and signing. WebCortex only ever constructs `DecodingKey` and only ever
*verifies* JWT signatures, which is a public-key operation. It never issues or
signs tokens; there is no `EncodingKey` in the codebase.

The exception must be revisited if WebCortex gains token-issuing capability, and can
be dropped entirely if `jsonwebtoken` is switched to the `aws_lc_rs` provider,
which does not depend on the `rsa` crate. That switch was not taken here because
it introduces a C toolchain dependency into the cross-platform wheel build.

## What v2 added to the surface

The orchestration release (2.0.0) widened what an agent can reach and what a
request can cost. Each addition is listed with the control that bounds it and
the test that proves the control holds. None of this has had a second
adversarial pass yet; that is owed, and the same limits as the review above
apply.

| Addition | Risk | Control | Proven by |
|---|---|---|---|
| Every agent is a route and a tool | An agent declared without scopes is a public endpoint that spends tokens | `expose_scopes` guards the route (defaults to `scopes`); `webcortex security` lists it; a run executes as a delegate of the caller regardless | `test_orchestration.py::test_every_agent_is_a_tool_named_after_itself`, `test_security.py` |
| Supervisors calling agents as tools | Nested runs each had their own budget; recursion through agents bypassed the depth ceiling in 0.3 | Depth now propagates through agent tool calls; a `SharedBudget` travels with the request tree | `agent.rs::nested_agent_calls_carry_depth_so_a_cycle_is_bounded`, `::a_shared_budget_bounds_a_supervisor_and_its_workers_together`, `test_a_supervisor_and_its_worker_share_one_budget` |
| Handoffs | A specialist could hold scopes the caller lacked | Re-delegated from the original caller, then intersected with the previous agent's scopes; targets validated at boot | `agent.rs::a_handoff_swaps_the_agent_and_shrinks_authority`, `::a_handoff_to_an_undeclared_agent_is_refused` |
| Sessions | One caller reading another's conversation | Store key includes the principal id; bounded and expiring | `session.rs::round_trips_and_is_keyed_by_principal`, `test_sessions_carry_the_conversation_and_are_per_principal` |
| Approval resume | Bypassing the gate, resuming twice, resuming as the approver | Deciding needs `webcortex:admin`; the run resumes as the original delegate; a decision is consumed; suspended runs expire | `test_a_gated_tool_suspends_and_the_run_resumes_after_approval`, `test_approvals_need_the_admin_scope`, `test_a_gate_cannot_be_laundered_through_gather` |
| `gather` / `ask_many` | Fanning out to bypass admission or budgets | Every item is admitted, scoped, gated and charged as a single call; one step each | `test_gather_runs_tool_calls_concurrently_and_reports_failures`, `test_a_gate_cannot_be_laundered_through_gather` |
| Memory | Reading another user's memory through an agent | Rows keyed by `@principal`, the root of the delegation chain, in the SQL itself | `test_memory_is_per_root_principal_and_executed_in_rust`, `test_an_agent_writes_memory_as_the_human_behind_it`, `auth.rs::the_root_principal_survives_a_chain_of_delegation` |
| Context providers | A behaviour reading context it was not given; a SQL provider leaking across callers | Behaviours may read only declared providers; SQL providers bind `@principal` | `test_a_behaviour_reads_only_the_context_it_declared`, `test_context_providers_land_in_the_system_prompt` |
| Flows | Unbounded fan-out, self-containing flows | Steps validated at boot; a flow cannot contain itself; one shared budget; depth propagates | `manifest.rs` validation, `test_a_flow_cannot_contain_itself`, `test_a_pipeline_feeds_each_agent_the_previous_output` |
| OpenAI-compatible provider | A second wire format is a second parser | Translation is at the boundary; the canonical shape is unchanged; parsing is unit-tested on malformed input | `provider.rs` tests |
| Control-plane endpoints (`/usage`, `/models`, `/approvals`, `/flows`, `/contexts`) | Disclosure | All require `webcortex:admin` once any auth is configured, like the rest of the plane | `test_approvals_need_the_admin_scope` |
| `WEBCORTEX_FAKE_PROVIDER` | Shipping a test double | Selected only by that variable; logs a warning at boot; documented as tests-only | — |

**Known limits specific to v2:** compaction sends earlier turns to a model to
summarise, so anything a tool returned is re-sent at least once more; the
summariser prompt is the one probabilistic step in an otherwise deterministic
loop. Tool results are bounded by size, not by content — a tool that returns a
secret returns it to the model. Sessions and suspended runs are in memory, so
a restart forgets them, which is stated but is still a loss. The `evolve`
command sends the context pack — route paths, tool descriptions, security
posture, but never credentials — to whichever model is named.

## Review — 2.4.1

A second adversarial pass, over the 2.x surface (device hub, WebSockets,
vision, MCP, proxy) and the release workflows. Same author, so the same
caveat as above applies. Each fix has a regression test.

| # | Finding | Severity | Fix | Proven by |
|---|---|---|---|---|
| 1 | **A tool argument could steer a call onto a different, approval-gated route.** The path of an in-process tool call was rebuilt from its arguments and routed again, while the approval gate had been checked against the tool *name*: `touch_note(id="purge")` ran a gated `/notes/purge`, and a `/` in a value could add segments. A prompt-injected agent could skip the human. Scopes and the e-stop were still enforced. | High | Values are percent-encoded as one segment; `dispatch` refuses a call whose path routes anywhere but the named tool's route | `app.rs::a_tool_argument_cannot_steer_the_call_onto_a_gated_route` |
| 2 | **Cross-site request forgery and WebSocket hijacking.** A hostile page could send a "simple" POST (no preflight) or open a WebSocket to an app it could reach — e.g. on `localhost` with anonymous scopes or no auth: call tools over `/_webcortex/mcp`, `release` the e-stop, or watch a camera stream. | High (for local/LAN apps without auth) | Unsafe methods and upgrades that a browser marks cross-origin are refused unless CORS allows the origin | `middleware.rs::a_cross_site_browser_request_is_refused_unless_cors_trusts_it`, `test_a_cross_site_post_is_refused_even_without_a_preflight`, `test_a_hostile_page_cannot_open_a_socket_with_the_operators_key` |
| 3 | **Proxy parameter injection.** Since 2.0.1 path parameters are decoded, and the decoded value was spliced into the upstream URL raw: `/proxy/x%3Fadmin%3D1` reached the upstream as `/echo/x?admin=1`. | Medium | Substituted values are percent-encoded | `test_proxy_path_parameter_cannot_inject_an_upstream_query`, `app.rs::a_substituted_value_stays_one_path_segment` |
| 4 | **Caller-supplied image URLs reached internal addresses.** An agent request's `images: [{"url": …}]` is passed to the provider, and OpenAI-compatible servers fetch it from their own network (`169.254.169.254`, `localhost`, …). | Medium | Loopback, private, link-local, shared and metadata hosts are refused for caller input (literal addresses in any notation; DNS is not resolved) | `vision.rs::a_caller_cannot_aim_an_image_url_at_an_internal_address` |
| 5 | **MCP batches multiplied one admitted request.** The rate limiter counts a batch once; it could hold any number of `tools/call`s. | Medium | At most 32 messages per batch | `test_an_mcp_batch_cannot_multiply_one_admitted_request` |
| 6 | **Pulled cameras were read without a bound**, and only then checked against `max_frame_bytes`. | Low | The body is read in chunks and refused past the cap | `devices.rs::a_pulled_camera_is_read_no_further_than_max_frame_bytes` |
| 7 | **Camera and upstream URLs in error bodies.** A failed pull or proxy call returned reqwest's message, which names the URL — and a camera URL can carry `user:pass@`. | Low | The URL is logged, not returned | `devices.rs::a_camera_error_does_not_echo_its_url_or_credentials` |
| 8 | **Failed credentials were not rate-limited**: authentication failed before the limiter ran. | Low | A failed credential is charged to the client address | `test_failed_credentials_are_rate_limited` |
| 9 | **`x-request-id` was echoed and logged as sent**, at any length. | Low | Kept only when ≤128 plain characters, otherwise replaced | `test_a_request_id_that_could_pollute_logs_is_replaced` |
| 10 | **`webcortex.client` trusted the server's frame length** (up to 2⁶³) and let header values carry CR/LF. | Low | `max_message` (64 MB default); header values with line breaks are refused | `test_the_client_refuses_header_injection_and_oversized_messages` |

**Checked and held:** constant-time API-key comparison over SHA-256 digests;
JWT `alg` pinning and required `exp`; admin scope on every control route but
`/health`, including `halt`/`release` and MCP; the WebSocket upgrade is
authenticated and scoped like its route, and `?access_token=` is honoured only
on upgrades and never logged; static-file traversal (decoded twice, then
canonicalised); `/connect` and `/view` escape the device name and write
untrusted text with `textContent`; no `unsafe` in either crate; panics on the
request path become a 500; default bind `127.0.0.1`. `cargo audit` and
`pip-audit` report nothing beyond RUSTSEC-2023-0071 (below).

**Not fixed, by design or for now:**

- **DNS rebinding.** An attacker page served from a name that resolves to
  `127.0.0.1` is same-origin, so finding 2's check does not stop it. *Since
  2.11* a `Host` check does, on a loopback bind: always for a `ToolServer`, and
  for an ordinary app that sets `allowed_hosts=`. It stays off by default for an
  ordinary app, because a same-machine proxy that passes `Host` through is a
  supported deployment; such an app with actuators or sensitive tools should
  require a key even on `localhost`, or set `allowed_hosts`.
- **No auth configured means an open control plane**, including `halt` and
  `release`, to anyone who can reach the port. Deliberate for development;
  `webcortex security` warns about unscoped actuators.
- **Image URLs returned by tools** are not checked (finding 4 covers caller
  input), and a public name resolving to a private address is not caught.
- **Proxy responses** are buffered whole, up to `max_response_bytes` (64 MiB by
  default); past it the route answers `502` (`WC217`).

## Review — 2.5.0 (diagnostics)

2.5.0 adds surface that describes the running app, so it was checked for what it
could disclose:

- `GET /_webcortex/status` and `/errors` sit behind the same `webcortex:admin` gate
  as every control-plane route (only `/health` is open). `tests/test_diagnostics.py`
  asserts 401 anonymous / 403 without the scope.
- The MCP built-ins (`webcortex_status`, `webcortex_explain`, `webcortex://status`,
  `webcortex://errors`) are offered only to callers who may read the control plane
  (`mcp::may_observe`), which needs `webcortex:admin` once auth is on. Since 2.11 a
  `webcortex:mcp` key reaches `/mcp` without them (`tests/test_mcp_reach.py`).
- The status view records no request or response bodies, headers, query strings or
  credentials. A failure records the matched route *pattern*; only an unmatched path
  (404) is recorded as sent, truncated to 96 bytes. Request ids are the
  already-sanitised `x-request-id`. Tests assert that keys and handler exception text
  never appear in it.
- Hints are static catalogue text, or built from scope names the app declared; they
  never echo caller input. Unhandled Python exceptions still return only
  "internal error" (`WC002`), with the traceback in the log.
- `webcortex doctor` reads whether an environment variable is set, never its value;
  a test runs it with a key set and asserts the value is absent from the output.
- Dependencies: the nine advisories that blocked the 2.4.1 release (quinn-proto,
  rustls) are resolved; `cargo audit` and `pip-audit` (docs toolchain) are clean.

## Review — 2.6.0 (hardening pass)

2.6.0 came from probing every layer with hostile and malformed input. These are the
fixes with a security impact; `tests/test_stress_*.py` holds a regression test for each.

- **Identity:**
  - A signed JWT's `root`, `root_anonymous`, `agent` or `on_behalf_of` claim used to
    choose the `@principal` a query bound to. These claims are now stripped at the
    edge; only the runtime sets them, for delegated calls.
  - Tokens without a `sub` no longer share one identity.
  - A non-ASCII credential is refused rather than treated as anonymous.
- **Response integrity:**
  - A handler can no longer set `Content-Length`, `Transfer-Encoding` or hop-by-hop
    headers. A short `Content-Length` used to split responses on a keep-alive
    connection.
  - Every response to a CORS-enabled app carries `Vary: Origin`.
- **XSS:** templates with Jinja suffixes (`.html.j2`), `.svg`, `.xhtml` or an
  upper-case extension are now autoescaped.
- **Tool safety:** a model's tool call whose arguments are not a JSON object is
  refused (`WC317`) instead of running with `{}`.
- **E-stop:**
  - An actuator call queued behind busy workers is checked against the halt as it
    starts (423).
  - An actuator call whose caller has already timed out is not started.
  - A handler that is already running is still not interrupted; see `docs/device-hub.md`.
- **Denial of service:**
  - Fixed:
    - a silent HTTP/2 connection is cut at the header timeout;
    - a declared over-limit body is no longer buffered;
    - the rate limiter no longer costs O(keys) per request;
    - a device that never reads its replies, or a subscriber that stops reading, can
      no longer pin a task;
    - a behaviour returning a self-referential value no longer overflows the server's
      stack.
  - Closed in 2.7.0: connections are capped (`max_connections`, `WC218`), and the proxy
    caps buffered upstream responses (`max_response_bytes`, `WC217`).
- **Disclosure:** a response that fails to serialise no longer sends its traceback to
  the client.

## Review — 2.8.0

What 2.8 adds to the surface, and how each piece is bounded.

- **Traces.** `GET /_webcortex/traces` and `/traces/{id}` are control-plane routes: they
  need `webcortex:admin` once any authentication is configured, like `/status` and
  `/audit`, and the `webcortex_trace` MCP tool is offered only to a caller who may read the
  control plane. A span holds names (agent, tool, model), timings, token counts and error
  codes. It never holds a prompt, a tool argument, a tool result, a header or a
  credential; a test asserts a trace of a run contains none of the tool's arguments or
  result. Memory is bounded: 200 traces of at most 500 spans by default.
- **Trace export sends metadata to a third party.** With an OTLP endpoint configured,
  agent names, tool names, model names, timings and token counts leave the process. That
  is the purpose, and it is off unless an endpoint is declared or the standard
  `OTEL_EXPORTER_OTLP_*` variables are set, so check the environment of a deployment that
  must not export. Export headers are named by environment variable, never embedded. The
  exporter cannot grow without bound: a 4096-span queue, batches dropped (and counted) on
  failure, no retry.
- **`traceparent` is untrusted input.** A caller can choose the trace id its run is filed
  under. Only a well-formed id is accepted (32 lowercase hex digits, not all zero), and a
  trace id grants nothing: reading any trace needs the admin scope. A caller that reuses
  an id already held appends spans to that trace, up to its span limit.
- **Request options cannot take over the request.** `model`, `messages`, `tools`,
  `tool_choice`, `system` and `stream` are refused at declaration and again by the core,
  and skipped when the body is built, so an option cannot replace the conversation or the
  tool list. Options come from the app's source, never from a request. They are sent to
  the provider as written: do not put a secret in one, since they are part of the
  manifest.
- **Anthropic betas cannot inject headers.** An agent's `betas` (2.11) become the
  `anthropic-beta` header. Each name must match `[a-z0-9-]{1,64}`: checked at declaration
  in Python, again by `Manifest::validate` at boot, and again by the provider before the
  header is set, so no value can end the header or add another (an `x-api-key`, say).
  `betas` on an agent whose model another provider serves is a boot error, so they never
  reach a non-Anthropic endpoint. They come from the app's source, never from a request.
- **Structured output is validated in the runtime**, not trusted from the provider. The
  validator is a subset of JSON Schema and ignores `pattern`, `format` and `$ref`; do not
  rely on those keywords as a security control on an agent's answer.
- **Evals run in-process with the scopes you give them.** `webcortex eval` builds the app
  and calls its tools for real, as a principal named `eval`, so an eval against a
  production database changes production data. Run evals against a scratch database. A
  cassette holds the model's recorded responses, which may quote your eval's input; it
  holds no credential. Nothing about evals is reachable from a running server.

Not tested: the exporter against a real collector (it is tested against a local HTTP
endpoint that records what it receives), and trace memory under sustained very high run
rates.

## Review — 2.9.0 (stress test)

2.9.0 came from a planned stress test of 2.8.0: a hostile pass over authorization and agent
authority, injection, denial of service and the supply chain, a concurrency and functional
sweep, a check of the 2.8 evidence features, and two newcomers following the README, the
tutorial and the reference pages. It confirmed 60 defects (3 high, 14 medium, 43 low) out of 79
raw findings; 17 were refuted. The controls that held under attack again: the control-plane
scope matrix, the emergency stop, request smuggling, slowloris on headers, SQL binding, path
traversal and the 2.7 → 2.8 upgrade.

**High, fixed:**

1. **An approval gate could be bypassed through a flow step.** A flow ran its steps through the
   dispatcher, which never checked `approval`; the gate was checked only by name at each entry
   point (agent loop, MCP, behaviour). So an agent, an MCP client or a behaviour that could call
   a flow ran the gated step inside it, with no approval. Now a flow whose steps include a gated
   tool, directly or through nested flows and parallel or route branches, is refused at boot;
   the flow runner refuses such a step again before it runs; and MCP and behaviours refuse to
   start a flow that contains one.
2. **Slow-read denial of service.** A response was released from the in-flight count as soon as
   the handler returned, before the body was written, and any byte in either direction (an
   HTTP/2 PING, a slow drip) counted as activity. A client that never read its responses could
   pin them in memory without limit. Now a response counts as in flight until its body is sent,
   a connection whose body makes no progress is closed after a send deadline that the client's
   own reads and pings cannot extend, static files are streamed from disk rather than read
   whole, and HTTP/2 allows fewer concurrent streams per connection.
3. **Worker-pool deadlock.** Behaviours and sync route handlers shared one thread pool, and a
   behaviour's `ctx.call` blocked with no deadline. Eight anonymous requests to a public
   behaviour that called a sync route could take every thread, wedge the app permanently, and
   leave it unable to exit on SIGTERM. Now behaviours have their own pool, the excess is refused
   with 503 instead of queued, every blocking call from a behaviour has a deadline, and the
   worker threads cannot keep the process alive past the shutdown drain. Either half alone
   prevents the wedge.

**Medium, fixed (the ones with a security impact):** `app.jwt(audience=, issuer=)` accepted
tokens that left the claim out; agent turns over a WebSocket bypassed the rate limit; a socket
opened with a JWT kept running agent turns after the token expired; the proxy followed upstream
redirects to any host, sending the upstream credentials and a `Referer` there; request bodies of
up to 32 MB were buffered before routing and the scope check; `public_routes` left out routes
opened by `anonymous_scopes`; resource routes did not enforce the input schema they advertised;
`ctx.ask(schema=)` returned answers that did not match; `| json` in a template was invalid
inside a script block, and `| json | safe` was an XSS; `.txt` and `.json` templates were served
as unescaped `text/html`. See `CHANGELOG.md` for the full list, including the low-severity
findings (a JWT `sub` equal to an API key's id, one principal evicting everyone's approvals, a
starter placeholder working as an admin key, and others).

**Changed behaviour you may notice:** a flow with an approval-gated step no longer boots; a
token missing `aud`/`iss` is a 401 when either is configured; a resource body that breaks its
schema is a 422; the proxy relays a `3xx` instead of following it; WebSocket turns are rate
limited and end at token expiry; typed outputs refuse extra keys; `.txt` and `.json` templates
change content type; resource lists are newest first and clamped; a key that still starts with
`replace-me` is not registered.

**Documented rather than changed:**

- **Typed parameters are converted, not validated.** A value that cannot be converted reaches
  the handler unchanged (`id: int` can receive `"1 OR 1=1"`). Strict binding would be a
  breaking change and is not in this release; `docs/routing.md` now says so and tells handlers
  to validate.
- **Device ingest keys are not bound to a device by default.** Every device that keeps the
  default `ingest_scopes` accepts the same `devices:ingest`. `docs/device-hub.md` shows how to
  give each device its own scope; changing the default would break existing device keys.
- **Approval gates govern models, not people.** A direct HTTP call by a caller holding the
  route's scopes is not gated, by design.
- ~~**An admin key given to an MCP client is a full admin credential**~~ — no longer true
  from 2.11: `webcortex:mcp` reaches the MCP endpoint and nothing else on the control plane
  (`tests/test_mcp_reach.py`).
- **Full identity namespacing** (prefixing principal ids by how they authenticated) would
  orphan stored memory and sessions without a migration. This release refuses a JWT whose
  `sub` collides with an API key's id or the `watcher:` prefix instead.
- **Upstream credentials in `headers=`** are embedded in the manifest. `webcortex context
  --json` now redacts them; an environment-variable form for non-bearer headers is planned.

**Not tested in this review:** TLS and HSTS over a real `https` deployment (WebCortex never
speaks TLS itself); the timing of key comparison under statistical measurement;
coverage-guided fuzzing of the pre-auth parsers (manifest, JSON-RPC, router); behaviour against
real model providers (every agent test ran against the deterministic fake); the Rust unit
tests themselves (the review drove the built extension); Linux and Windows (the stress test ran
on macOS). The ten bugs
already known before the review were carried in without being re-verified.

## Review — 2.9.1 (machine-driven testing)

2.9.1 comes from machine-driven testing of the published 2.9.0 wheel: about 1.2 million
generated HTTP/1, HTTP/2 (h2c), MCP and WebSocket inputs from raw-socket fuzzers (malformed
framing, smuggling and desync attempts, credential bleed between pipelined requests, slow
readers), a differential test of the output validator against the `jsonschema` library (50,000
schema and value pairs), property tests in Python (Hypothesis) and Rust (proptest), JWT
judgements against an oracle written from the docs, and mutation testing of the Python lines
2.9.0 changed (511 mutants; 103 survived the release's tests, and the new tests kill every
one that is not equivalent). FakeProvider only, on macOS.

What held: no authorization bypass, no credential bleed between pipelined requests, no panic,
no server death, no unbounded memory (peak RSS 97 MB) and no 5xx without a code; refusals came
before the body was read; 40 of 40 slow readers were cut off; JWT judgements were right on
about 8,000 claim sets over HTTP and about 400,000 in Rust.

**Fixed:**

1. **High (when an app declares a recursive union output): checking an answer took time
   exponential in its depth, on a tokio worker.** An agent whose `output=` is an expression
   tree or an AST (`Add | Sub | Lit`, the members sharing recursive fields) re-checked every
   subtree once per member at every level: a 1.4 KB answer 22 levels deep took 66 s to check,
   and twelve such runs froze `/_webcortex/health` for over a minute, past the route timeout,
   which cannot interrupt synchronous work. The model's answer is untrusted input, so a prompt
   injection could choose it. Now alternatives are tried fail-fast, the verdict of each
   definition on each object or array is remembered, checking is linear for such schemas
   (1.7 ms at depth 22 in a debug build), a step budget ends any check that is still too costly
   with a coded refusal, and the check runs on the blocking pool. The same checker guards
   native query and resource bodies (`input_schema`), where the budget bounds what a client
   can make a worker do.
2. **Medium (a 2.9.0 regression): path parameters were percent-decoded twice.** The path
   normalisation 2.9.0 added left a `%` that starts no escape bare, so a decoded character after
   it could complete a new escape that the parameter decoding then decoded again:
   `%2%45%2%45` reached a handler as `..`, `b%2%46c` as `b/c`, `%0%30` as NUL. Routing and
   static files were not affected, but a handler could receive a traversal a proxy or WAF that
   decodes once never saw. A bare `%` is now written `%25` before matching, so a parameter is
   decoded exactly once, and one that does not decode to UTF-8 reaches the handler as sent.
3. **Low:** a JSON integer too large for a float sent to a `float` parameter answered 500 before
   the handler ran (any client); integers beyond 64 bits were rounded silently in typed answers
   and compared inexactly; `webcortex context --json` and the doctor showed the part of a
   password after an `@`; evals reported an invalid app as `WC001`; and the boot check
   accepted two `$ref` graphs the checker then refused on every answer. See `CHANGELOG.md`.

**Known limit:** HTTP/1 requests that do not parse (a malformed request or header line, a
header section or request target over hyper's limits) are answered by hyper with an empty 400,
431 or 414, before WebCortex's service runs: no code, no `x-request-id`, no security headers.
hyper has no hook for the body of its own error responses. Nothing about such a request
reaches the app, and the connection is closed.

**Not tested here:** coverage-guided fuzzing of the Rust parsers, TLS/HSTS, the timing of key
comparison, real providers, the proxy against a live upstream, approvals over MCP, JWT expiry
on an open WebSocket, soak runs longer than 20 minutes, Linux and Windows, and mutation
testing of the Rust code.

## Review — 2.10.0 (the native bridge)

2.10.0 moves the per-request bridge from Python into Rust: the worker pool, the `Request`
object, request-body parsing, typed-parameter binding and coercion, response encoding and the
dispatch path. The HTTP surface, the manifest, auth and every WC code are unchanged; what is
new is Rust code that reads client input (the JSON body, path and query values) and Python
objects a handler returns, and a new class of bug, the interaction of locks with the
interpreter.

**Request bodies.** The parser builds Python objects with an explicit stack (100,000 brackets
cost memory, not C stack), never invents an error message, and defers anything unusual to the
2.9.1 Python parse: any syntax error, invalid UTF-8 (covering BOMs, UTF-16/32 and
`surrogatepass` input), `NaN`/`Infinity`, lone surrogates, raw control characters, and integers
Python refuses (the 4,300-digit limit). `MAX_JSON_DEPTH` still holds: past 512 levels nothing
more is built, the rest is only checked, and a valid body is a 400 (`WC205`) with the same
message on every interpreter. Differentially tested against the 2.9.1 parse on 100,000
generated and byte-mutated bodies and a 103-case corpus (deep, huge-integer, encoding and
surrogate cases).

**Encoding.** The encoder walks with its own stack and refuses more than 1,000 levels with a
`RecursionError` (a refused response, as before), so a pool thread's C stack, which is smaller
on some platforms, is never the limit. Cycles are refused as before. Dicts are walked from a
snapshot of their items, as CPython's own encoder does, so a result another thread changes
while it is encoded gives some consistent JSON or a refused response, never a crash
(`tests/test_bridge_native.py`, run on 3.14t). Tracebacks still reach a client only with
`WEBCORTEX_DEBUG_ERRORS`. Differentially tested against 2.9.1 on 200,000 random payloads
(subclasses, hooks, NaN, odd keys, cycles, generators, every `Response` shape) plus a grid.

**Coercion** still never raises what it swallowed and never loses information (property
tests; 100,000 random annotation and value pairs against the 2.9.1 `coerce`). Every user
class it constructs is a Python call, as before.

**Locking.** The rules, written at the top of `pool.rs` and reviewed against every lock in
the crate: no Python call and no blocking while the queue mutex is held; condvar waits only
while detached from the interpreter; "start a thread" is decided under the lock and done
after it (holding it across `Thread.start()` would let a second thread block on the mutex
while holding the GIL); `closed` is set under the mutex and then every waiter notified; no
Python inside a std `OnceLock` or mutex (`PyOnceLock` instead); a worker woken while the
interpreter is finalizing parks rather than re-attaching (3.12/3.13 would `pthread_exit`
through Rust frames); a worker takes one job at a time, and only when free, so with
`limit <= size` every admitted behaviour has a thread at once and WC215 still refuses the
rest. The pool's accounting is a plain struct with unit tests and a proptest against a model
of its threads; a 100,000-task stress (16 submitters, capped and uncapped pools) is exact on
3.13 and 3.14t.

**Runtime threads.** They no longer wait for the interpreter in steady state, so Python load
can no longer stall native routes, health checks or MCP. They attach only to start a pool
thread (at most `size` times per pool), and on two cold paths (a refusal while shutting down,
an unknown handler); `_core._runtime_attaches()` counts both. Each keeps one interpreter thread
state for its life (also the fix for free-threaded 3.14t throughput), released when the thread
ends.

**Not tested here:** coverage-guided fuzzing of the new Rust parser and encoder (they were
tested differentially and by property instead), Linux and Windows (the 1,000-deep encode on a
pool thread is the case most likely to differ there), and mutation testing of the Rust code.

## Review — 2.11.0 (agent surfaces)

2.11 adds three doors to the same tools: MCP over stdio, a per-app agent CLI and an in-process
MCP test client, beside MCP over HTTP. Each new door is held to the controls the old ones were,
through one choke point, `crates/webcortex-core/src/surface.rs`.

| Control | How it holds | Tests |
|---|---|---|
| One path from a tool name to a handler | MCP over HTTP and stdio, the CLI (in-process and `--url`) and `MCPTestClient` all call `surface::call` / `surface::preflight`; mcp.rs no longer calls `gated_tool_behind` itself | `surface.rs` unit tests |
| The approval gate, first | A gated tool, or a flow that runs one, is WC309 whoever asks, before scopes; resources and prompts over gated routes are refused at boot and again on read; `--yes` approves nothing; an agent still suspends (`awaiting_approval`), and an in-process run says it cannot be resumed there | `test_mcp_testclient.py`, `test_agent_cli.py` (exit 9 with and without `--yes`, handler count 0), `test_agent_surfaces_api.py` |
| `webcortex:mcp` reaches `/mcp` and nothing else | `control_refusal` admits it only for `/mcp` and `app.mcp(mount=...)`; built-ins still need admin | `test_mcp_reach.py` (the scope matrix, six other control endpoints refused) |
| Lists show only what the caller may use | tools, resources, templates and prompts filtered by scopes; a resource or prompt the caller may not read is "not found" | `test_mcp_reach.py`, `test_mcp_protocol.py` |
| No actuators without an e-stop | in-process apps are built permanently halted (`App::into_in_process`): actuators are not listed and refuse with WC507, nested calls with WC502; a release does nothing | `surface.rs::in_process_apps_refuse_and_hide_actuators`, `test_mcp_testclient.py` |
| Destructive is never claimed falsely | `destructiveHint` follows `Manifest::destructive_of` and is omitted when undeclared (through 2.10 every DELETE route said `false`); the CLI asks for `--yes` unless a tool is known safe | `manifest.rs::destructive_follows_the_rules_in_order`, `test_agent_cli.py` |
| Results match their declared schema | checked off the async worker before sending; a mismatch is WC326 and the value is not sent | `surface.rs::output_that_breaks_its_schema_is_not_sent`, `test_mcp_testclient.py`, the SDK's own validation in `test_mcp_interop.py` |
| stdio carries only JSON-RPC | fd 1 points at stderr before the app is imported; handlers read an empty stdin; logs go to stderr; one message per line, oversized lines refused | `test_mcp_stdio.py` |
| stdio identity is explicit | an environment key or token goes through the app's authenticator, and a refused one stops the server (WC603), never falling back to anonymous; `--scopes` is a grant by whoever launched it; admin is never implied | `test_mcp_stdio.py` |
| Rate limits per call | a legacy batch costs one token per `tools/call`; stdio charges each call | `test_mcp_reach.py` |
| Cancellation is the caller's own | a legacy `notifications/cancelled` over HTTP is honoured only for the same authenticated principal; closing an SSE stream aborts that call | `test_mcp_progress.py` |
| No secrets in configs or output | `mcp config` / `install` and AGENTS.md reference `WEBCORTEX_API_KEY`; `mcp-config` stopped printing the key (`--show-secrets` for that); the stdio banner names the principal, not the credential | `test_mcp_cli.py`, `test_mcp_stdio.py`, `test_agent_cli.py` |
| Untrusted data never reaches descriptions | names, titles, descriptions, `instructions` and schemas come from source code; control characters are stripped; no dynamic resource lists; progress carries step numbers and tool names only | `test_mcp_progress.py` |
| Header and era confusion | 2026-07-28 requests must mirror method and name in headers (WC221); unknown revisions are WC220; every malformed message gets a coded JSON-RPC error | `test_mcp_protocol.py`, `proptest_fuzz.rs::mcp_any_message_gets_a_coded_answer` |

**Standalone tool servers (2.11).** `ToolServer` and the guard turn the agent surfaces into a way
to build MCP servers and agent CLIs for other systems. Threats, highest first, and what answers each
(the full table is in [docs/tool-servers.md](docs/tool-servers.md)):

| Threat | Control |
|---|---|
| Prompt injection through results and resources | `untrusted` marking, invisible characters removed on every surface; capabilities bound what an obeying model can reach |
| A tool wider than its purpose (confused deputy) | declared origins, roots and programs; helpers refuse the rest (WC700-WC722); strict-mode tripwire (WC719); `--read-only`, `--tools` |
| Secrets reaching the model, logs, argv or configs | `app.secret`: never printed, values and encodings scrubbed from results, errors, tracebacks and the audit log; names only in manifests and install entries; `--env-file` refused unless private |
| SSRF: private ranges, metadata, redirects, rebinding | addresses classified after resolution (every answer), connection to the vetted address, no redirects by default, credentials dropped on an origin change; the Rust proxy resolver does the same for a tool server |
| Filesystem traversal, links, special files | relative names, `O_NOFOLLOW` component walk with `dir_fd`, regular files only, size caps |
| Command injection | argument lists only, pinned executables, rebuilt environment, group kill |
| Browser drive-by, DNS rebinding, LAN exposure | `mcp serve --http`: MCP only, a token (or `--no-token` on loopback), the Host check (WC731), the Origin check; non-loopback without a token refused (WC730) |
| Supply chain and rug pull | pinned `uvx`/`pipx` install entries, `tools.lock`, `mcp verify`, `--expect-digest` (WC732), the `check` pin lint (WC751) |
| Resource exhaustion | per-tool timeout, 1 MiB output cap (WC716), 8 calls at once (WC717), response and file caps |
| No record of what an agent did | the JSONL audit log, 0600, digests not values |

**Residual risks, stated:** the strict-mode tripwire is not a sandbox (ctypes, native code, child
processes, threads a tool starts); a malicious dependency runs with the server's authority; no
framework can stop a model obeying text it was shown; Windows file checks are lexical plus a
real-path check before and after the open; under a flood, log lines about refused requests are
budgeted and may be dropped (counted and reported), so the log is not a complete record of them;
the audit log does not yet list the requests a tool made through its upstream handle (the
record's optional `upstream` list), only that the tool ran and how it ended. Run untrusted servers
in a container or an OS sandbox.

**Review round 1 (2.11): network.** Four adversarial reviewers attacked the tool-server work;
every finding below had a working repro, now a regression test (`test_review_net.py`, Rust unit
tests in `middleware.rs`, `netguard.rs`, `app.rs`):

- `mcp serve --http --host [::1] --no-token` turned the Host check off (Rust read `[::1]` as no
  address), so a DNS-rebinding page could call every tool. Loopback is now recognised bracketed or
  not, and `::1` and `localhost` start.
- `webcortex run --host 0.0.0.0`, or `app.run()` with `WEBCORTEX_HOST=0.0.0.0`, served a tool
  server's tools to the network with no token: WC730 was only checked by `mcp serve --http`. It is
  now checked where the socket is bound, for every entry point.
- A proxy tool sent undeclared arguments to the upstream as query parameters, with the server's
  credential (`user_id=someone-else`). They are refused (WC206) and the derived schema says
  `additionalProperties: false`.
- The path value `.` reached the upstream as a dot segment (`/items/.` is `/items/`); `.` and its
  encodings are now refused like `..`.
- Partial-header connections ran a 256-descriptor process out and refused authenticated clients.
  A tool server caps connections at 64, closes refused ones at once and allows 10 s for headers.
- Remote `--url` honoured `HTTP_PROXY` (the bearer token went to the proxy, even for 127.0.0.1),
  sent the token over plain http to other machines, echoed a URL password in errors, and read any
  size of answer (400 MiB took 1.6 GB). Fixed as described in docs/agent-cli.md.
- A tool server's unauthenticated `/_webcortex/health` named the app, its version, its tool count
  and pending approvals; it now answers `{"ok": true}`. (A web app's health keeps its documented
  detail, which `doctor` and load balancers read.)
- The Rust address classifier called `::a.b.c.d` and `::ffff:0:a.b.c.d` public (Python: reserved);
  169.254.170.23 is now a metadata address.

**Review round 1 (2.11): result hygiene.** Regression tests: `test_review_hygiene.py` and the
Rust units in `hygiene.rs` and `http.rs`.

- A declared secret left in forms the runtime did not register. Fixed: base64 at any byte
  offset (`base64("bot:" + token)`, a Basic credential), hex in either case, lower-case
  percent-encoding, and JSON `\u` escapes (text holding escapes is read decoded when that reveals
  a secret).
- Fixed: a copy interleaved with zero-width spaces. Invisible characters are now stripped before
  secrets are looked for.
- Fixed: a binary resource. Its bytes are scrubbed before base64.
- Fixed: an exception class named after the token. Only built-in exception names are reported
  in `"type"`.
- A rotated secret (`NAME_FILE` rewritten, `reload()`) reached results raw, because the runtime
  read the environment once. Every value Python loads is now registered with the runtime too.
- A result Python encodes as invalid JSON (NaN, a lone surrogate) was relayed as raw text, whose
  escapes passed the hygiene. It is now read leniently and cleaned like any other.
- Standalone, `print(..., file=sys.stderr)` and `logging` in tool code wrote the raw token. Both
  now go through the shared redactor. A C extension writing to descriptor 2 is not covered.
- `"://"` repeated made cleaning cost about 0.7 s/MB; a URL password now ends at `/`, and the
  scan is linear.

**Review round 1 (2.11): tool execution.** Regression tests: `test_review_exec.py` and the
`surface.rs` unit test `a_timed_out_hold_keeps_its_permit_until_dropped`.

- A tool that timed out (WC203) kept running, but its concurrency slot was freed at the timeout.
  With `tool_max_concurrent=2`, eight bodies ran at once, and enough of them starved the Python
  workers until restart. Python code cannot be stopped, so now:
  - the slot stays with the body until it returns, and the cap is never exceeded;
  - the answer says "it may still be running", and is `retryable` only for a read-only or
    idempotent tool;
  - the audit log records `timeout_still_running`, then `finished_after_timeout`;
  - a standalone server whose every slot has been stuck for `stuck_grace` (60 s) answers 503
    from health, then exits with status 7 so the client restarts it.
- Prompts had no output cap, and prompts and resource reads did not take a slot. Both now do.
- A sync-generator tool ran entirely after its call context had closed, outside strict mode and
  the deadline. It now runs inside them, step by step. A guard refusal raised while the result
  was being encoded is now reported as that refusal.
- `--text` output dropped the untrusted marker. It now starts with `[untrusted: ...]`, and
  `--raw` prints the notice on stderr.

**Review round 1 (2.11): the shared guard, re-synced.** The shared core, lint engine, install
emitters and vectors are Jongo's review-round-1 re-freeze (6850327), byte-identical. Changes:
- **Tripwire:** it also judges reverse lookups, binds, `os.chdir`, `dir_fd` paths, `sqlite3`,
  raw `fork_exec` and native libraries. The temp directory is fixed when strict mode starts.
  Threads started in a call carry its scope.
- **Root:** hard links are refused unless `hardlinks=True` (WC708). The root is held as an open
  directory. Open streams are capped.
- **Program:** argv[0] is the declared name.
- **Upstream:** dot-segment path variables are refused (WC722). Every header that carries a secret
  is dropped on an origin change.
- **sqlite:** read-only sqlite has an authorizer.
- **Lints:** new WC755 (a model's value reaches a program before `--`) and WC756 (a file the lint
  can't parse). The walk is non-recursive.
- **Install:** writes go through no symlinked directory.

The Rust side follows the same vectors:
- the D1 invisible set (`hygiene.rs`, tested against `invisible_ranges`);
- the redactor's forms, JSON-safe masks and timings (the `redaction*` vectors);
- path variables (`path_vars`), with `@ : = & + , $ ! ' ( ) *` now encoded as Python's
  `quote(safe="")` does;
- the new metadata addresses.

**Review round 4 follow-up (2.11).** These were measured with review/wc-net/r28 against a token
server on 127.0.0.1, the attacker sharing the client's address.

| Attacker | Client | Before | After |
|---|---|---|---|
| idle8 | new connection per call | 46% | 100% |
| idle8 | keep-alive | 93% | 100% |
| flood | new connection per call | 23% | 33% |
| flood | keep-alive | 98% | 100% |
| bursts timed to the client's connects | new connection per call | 0% | 40% |
| eight `--no-token` keep-alive attackers | any | 0 of 139 | 137 of 137 |

Two changes made the difference:
- A new connection is spared from eviction for 500 ms while an older unauthenticated one exists.
- A loopback peer holds 32 connections, since every local client shares the address.

This is a denial of service, not a confidentiality or integrity hole. What remains is documented
in docs/tool-servers.md: an unauthenticated flood from the same address against a client opening
a connection per call. The advice is stdio for local harnesses, keep-alive on loopback, and a
reverse proxy beyond this machine. With `--no-token`, local DoS is out of scope: any local process
can already call every tool.

Also:
- `--url` with spaces or control characters (`http://a b`) is WC110, exit 2, not an InvalidURL
  traceback.
- Rust cleaning no longer treats every `&` as a possible HTML reference: text full of `&` with one
  escape elsewhere was about 10x slower.

**Review round 4 (2.11), the final fix round.** Repros are in `test_review_round4.py`, plus Rust
units in `http.rs` and `hygiene.rs`.
- **W-A (reproduced, fixed):** a non-JSON upstream body with a non-ASCII character outside a
  string ("café") panicked the result repair. HTTP answered 500, and stdio never answered the
  request. The token match is now byte-safe, every string slice in the crate was reviewed, and a
  panic in a stdio request becomes that request's WC001 error.
- **B1 (reproduced, fixed):** a tool returning `map(...)`, a generator expression, `filter`,
  `zip`, a dict view, a custom iterable or a `model_dump()` object was evaluated by the encoder
  after the scope had closed, outside strict mode. Results are now materialised inside the scope,
  using the encoder's own conversions.
- **B2 (reproduced, fixed):** a timed-out tool that was only "not destructive" was called
  retryable. Now only read-only or idempotent tools are.
- **B3 (reproduced, fixed):** a tool-server connection must authenticate within 5 s of its accept,
  however many anonymous requests it has made. When places run out, the oldest unauthenticated
  connection is evicted for the new one; authenticated connections never are. Ten idle and
  anonymous sockets from 127.0.0.1 no longer starve a real client there (95% or more of its calls
  succeed; before, 1 in 40).
- **B4:**
  - Shared redactor: masks never split a JSON escape, HTML references without `;` are matched,
    secrets holding invisible characters are registered stripped too, and the mixed-encoding
    pass runs only when an escape is present. These are in the core (Jongo 6860e8e, synced) and
    ported to Rust.
  - WebCortex streams: `\r` releases the hold, and logging `extra=` fields are scrubbed.
  - Documented as not redacted: streams captured at import, a secret straddling the 8 KiB hold,
    and held text on a SIGTERM over stdio.
- **B5 (reproduced, mitigated):** a tool writing to every descriptor from 3 to 255 found the CLI's
  saved stdout and put a forged envelope first. The saved descriptor is now close-on-exec and
  above 1024 (the soft limit is raised if needed). Deliberate code in the same process can still
  walk every descriptor; no in-process design prevents that.
- **B6 (reproduced, fixed):** health answers 503 for 3 s before a stuck server exits with 7.
- **W-B (reproduced, fixed):** remote `--url` read a whole event-stream line before checking the
  cap. It now reads with a limit.
- **W-C (fixed):**
  - `--host LOCALHOST` is loopback.
  - A malformed `--url` is WC110, exit 2.
  - The `--no-token` warning said "no token: any ...", which the credential pattern `token:
    <value>` masked. It is reworded.

**Review round 3 (2.11): the shared guard, re-synced.** `_core.py`, `_lint.py` and the vectors are
Jongo's round-3 re-freeze (78dc776), byte-identical.
- **H1:** a strict ATTACH or VACUUM INTO (and a strict `sqlite3.connect`) allows only `""`,
  `:memory:` or a plain path inside a write root. Every URI form is refused.
- **H2:** a cross-origin 307/308 with a body is refused, never re-sent. This doesn't apply to the
  Rust proxy, which follows no redirect.
- **H3:** the wrapped-base64 scan is linear. That holds in Rust too: the round-3 timing vector
  ("QUFB" x 250,000 + "\n") passes.
- **H4:** the lint catches keyword SQL and execute aliases, follows helpers to any depth, and
  says in its output that it is a best-effort aid, not a proof (`webcortex check` prints the
  note).

**Review round 3 (2.11), WebCortex items.** Repros are in `test_review_round3.py` and in
`app.rs` (`ipv6_peers_are_counted_by_their_64`).
- **K1 (reproduced, fixed):** the per-peer cap counted each IPv6 address separately. It now keys
  IPv6 by /64; IPv4 keeps one key per address, and IPv4-mapped addresses fold into IPv4.
- **K2 (reproduced, fixed):** the redacting stream wrote out a partial line on `flush()`, so a
  secret written in two pieces left the process whole. A partial line is now held until a
  newline, 8 KiB or exit (an atexit handler writes it).
- **K3:** the docs list every write that is not redacted (tool-servers.md, "Not redacted").
- **J5 (reproduced, fixed):** a tool module's atexit handler could write a forged envelope after
  the CLI restored descriptor 1. Process entries (a ToolServer's `main`, the starters' `main`,
  `webcortex cli`) now keep descriptor 1 and `sys.stdout` on stderr after the envelope, until
  exit.

**Review round 2 (2.11): the shared guard, re-synced.** `_core.py` and `_lint.py` and the vectors
are Jongo's round-2 re-freeze (08e3c70), byte-identical. Changes:
- **ATTACH:** an ATTACH whose filename is an expression is denied, as is VACUUM INTO, and
  `_sqlite3.connect` is guarded.
- **Invisible set:** every Default_Ignorable_Code_Point (G2).
- **Redirects:** a cross-origin redirect keeps only Accept, Accept-Language, Content-Type and
  User-Agent.
- **Dot segments:** nothing but dots and blanks after decoding, NFKC and invisible removal is
  refused.
- **Root:** writes past `max_bytes` through `seek()` or `truncate()` are refused, and `exists()`
  is False for a FIFO.
- **Program:** argv[0] is the path found, and the process group is killed after a normal exit.
- **Redaction:** MIME/PEM base64, HTML references and double percent-encoding are masked.
- **Lints:** more evasions are caught, and J526/WC746 follows same-package imports.
- **Tripwire:** more bypasses are closed and the rest are documented.

In Rust:
- `hygiene.rs` uses the G2 set (tested against `invisible_ranges`).
- The redactor matches the G7 forms: `%25XX`, decimal, hex and named HTML references, and
  line-wrapped base64. It passes every redaction vector, the round-2 ones included.
- The proxy's path-value rule is the core's: decoded four times (`%uXXXX` too), NFKC, invisible
  characters removed, no dot segment. It passes `path_vars`.

**Review round 2 (2.11).** Each item has a repro in `test_review_round2.py`, written against
WebCortex before any fix.

- **J1 (reproduced, fixed):** one peer's idle connections could hold all 64 slots of a tool server.
  A peer now holds at most 8 (`max_connections_per_peer`; loopback is a peer too), and the
  pre-auth header deadline is 5 s. The docs recommend a reverse proxy for any non-loopback
  exposure and list what the built-in server does and does not withstand.
- **J2 (reproduced, fixed):** over HTTP a tool's `print()` reached stdout raw, and anywhere a
  write to `sys.__stdout__` or `sys.__stderr__` did. Standalone, both now point at the redacting
  stream. A raw `os.write(1, ...)` is not covered.
- **J3 (reproduced, fixed):** the output cap was measured on the handler's body, but a result is
  sent twice (text and structured) and JSON-escaped, so 2-4x the cap went out. The cap is now
  measured on the bytes sent, for tools, resources and prompts.
- **J4:**
  - An untrusted resource's own error now carries `"untrusted": true` in the JSON-RPC
    `error.data` (reproduced, fixed).
  - A strict-mode refusal in a prompt already kept its code, WC719 (not reproduced).
- **G4 (reproduced, fixed):** the Rust proxy refused `..`-containing values but sent ". ",
  ".%20" and ".\u00ad". A value of only dots and spaces, once invisible characters are gone, is
  now refused.
- **G3 (not reproduced):** the Rust proxy's client never follows a redirect, so no header reaches
  another origin. A test pins it.

**Review round 1 (2.11): D4 and D8 checked on WebCortex.** These were demonstrated on Jongo.
Each has a repro in `test_review_framework.py`.
- **Reproduced and fixed:**
  - `mcp serve --http --scopes` was ignored. It now caps every principal's scopes (the token's,
    the app's keys and tokens, and the anonymous caller's with `--no-token`).
  - A tool's write to descriptor 1 could forge the CLI's envelope. Descriptor 1 now points at
    stderr during an in-process call.
  - An `open_world` tool's errors were not marked untrusted. MCP results now also carry a
    top-level `"untrusted"` beside `structuredContent`.
  - The starter's publish job ran `pip install` and `python -m build` with `id-token: write`. Now
    a pinned `uv build` runs in a job without it, and only a publish job with no build tooling can
    request the token.
- **Not reproduced (kept as tests):**
  - The definitions digest covers definitions only; WebCortex has no dynamic resource lists.
  - `--audit-log -` already went through the non-blocking writer, and drops are reported.
  - A timed-out destructive call already answers `retryable: false`.

**Log output cannot stop a server (2.11).** The raw-socket fuzz of `mcp serve --http` found that
every log line was written on the request's own thread, so once stdout or stderr was a pipe nobody
read (a harness that never drains it), a few hundred unauthenticated requests (one refusal line
each) stopped the server answering anyone. Every line now goes to a writer thread through a
bounded queue and is dropped and counted when the queue is full (`logpipe.rs`); lines a caller
without a credential can cause (the Host and origin refusals, failed credentials, rate limits, any
error answered to an unauthenticated caller, a failed accept, and on the Python side an unhandled
handler exception's traceback) have a per-kind budget (a burst of 20, then one a second), with
what was held back reported inline and every 5 seconds. An audit log written to `-` (stderr) goes
the same way. `test_log_backpressure.py` sends 4,000 requests to a server whose output pipes are
never read, at info level, and an authorised request still answers within 2 s (with the old
writer it timed out by the 700th).

**Fixed before release** (found by building a standalone tool server with the 2.11 branch; each
has a repro that failed before the fix and a regression test):

- The CLI's own HTTP requests (`--url` remote mode, `webcortex mcp ... --url`, and the operator
  commands `status`, `trace`, `halt`, `release` and `doctor`) followed redirects with
  `urllib`'s default opener, sending the API key, bearer token or admin key to whatever host a
  3xx named. They now refuse every redirect (WC108) and name its origin; the credential goes only
  to the URL given (`webcortex/_http.py`; `test_mcp_cli.py`).
- The log line for an unhandled handler exception printed the exception text verbatim, so a
  client library's `401 from https://api...?api_key=<token>` put the token in the server log
  and, over stdio, on the harness's stderr. Tracebacks now pass through the guard's shared
  redactor first (`REDACTOR.scrub`: declared secret values and their encodings, Authorization
  values, `key=`/`token=`/`secret=` parameters, URL passwords; linear time on hostile text,
  timed by the shared vectors) (`test_agent_cli.py`). The caller's WC002 stays opaque and gains
  `"type"`, the exception class.

**Limits and hygiene on every agent surface (2.11, tool servers).** One place in `surface.rs`,
so MCP over HTTP and stdio, the CLI and the test client are held to the same rules:

| Control | How it holds | Tests |
|---|---|---|
| Output cap | the encoded result is measured before it is parsed; over `max_output` (1 MiB default) it is `WC716` (or cut, `on_overflow="truncate"`, and marked); resources too | `test_tool_limits.py` (a 50 MB result: an error, no line near that size on stdout, the server's peak RSS bounded, the next call answered), `surface.rs` unit tests |
| Concurrency cap | a semaphore of `tool_max_concurrent` (8) around each tool call; a refused call is `WC717`, retryable | `test_tool_limits.py` (the third of three concurrent calls on a cap of 2) |
| Per-tool timeout | the route's `timeout` replaces the server's in `time_limit`; the guard's deadline stops upstream calls and programs with it | `test_tool_limits.py`, `test_guard_scope.py` |
| Secret values never leave | the declared secrets are read at boot (env, else `NAME_FILE`) into `hygiene.rs`, and every result string (keys too), resource text, prompt message and error message has them, their base64 and URL-encoded forms, and credential-shaped text replaced | `test_secret_hygiene.py` (in-process, stdio stdout and stderr, HTTP and the server log, the CLI), `hygiene.rs` against the shared vectors, a property (`no_registered_value_survives`) |
| Invisible text | the tag block, bidi controls, zero-width characters and C0/C1 controls are removed from results, resources, prompts, errors, descriptions and titles (a ZWJ between emoji kept) | `test_untrusted.py`, the shared `invisible` vectors in Rust and Python, a property |
| Untrusted marking | `open_world` tools and every resource carry `_meta["webcortex/untrusted"]` and `"untrusted": true` in the CLI envelope; `"wrap"` fences the text with a per-call nonce. Advice to the model, not a control | `test_untrusted.py` |
| Terminal escapes | `--text`/`--raw` on a terminal show ESC and C0/C1 controls as `\xNN` | `test_untrusted.py` |
| Host check, MCP only | see "DNS rebinding" above; a `ToolServer` answers 404 for its tool routes and the control plane | `test_host_check.py` (the Host matrix, WebSocket upgrade and preflight from a rebinding page, every non-MCP path), `middleware.rs` unit tests and a property |

| Audit trail | one JSONL record per call on every agent surface (`audit.rs` `CallLog`): 0600, appended, a symlink refused, values digested unless `audit_args="redacted"` (then cleaned); never a secret or a result | `test_audit.py` (records validate against the shared schema, a planted secret absent, the digest equals the shared canonical form, mode, a failing sink) |
| Proxy upstreams of a tool server | per-upstream clients whose resolver refuses non-public answers (`netguard.rs`, the shared core's address classes, every answer checked); a private literal is a boot error; path values one segment, dot segments encoded | `test_proxy_tools.py`, `netguard.rs` against the shared `classify_ip` vectors, a property (`proxy_path_values_stay_one_segment`, which found the dot-segment case) |

The scanners in `hygiene.rs` are hand-written with bounded runs: cleaning is linear in the text
(a test cleans 200 KB of each hostile pattern within the time budget).

**Trust statement for in-process surfaces.** The stdio server and the agent CLI without `--url`
run with the operating-system user's authority: they hold the app's secrets and database already,
and whoever can run them can import the module and call the function. Scopes, `--yes` and the
approval gate are guard rails there, not a boundary. The boundary is the served app; `--url`
mode and MCP over HTTP are held to it.

**Not changed, on purpose:** no OAuth resource-server mode yet (clients send an API key or a
bearer JWT); no sampling or elicitation (a second model path, and a way to move the human check
to the client).

## Reporting

Report a vulnerability privately through
[GitHub's private vulnerability reporting](https://github.com/slimboi34/web_cortex_framework/security/advisories/new)
rather than a public issue. This is a personal project: there is no bounty and
no fixed response time, but reports are read.
