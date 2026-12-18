# Error code reference

Every error WebCortex reports carries a stable code. A code keeps its meaning once released, so
clients, tests and coding agents can branch on `WC402` rather than on a message's wording. The
table lives in the Rust core (`crates/webcortex-core/src/errors.rs`); this page lists the same
entries. `webcortex explain CODE` prints one from the command line, and the built-in MCP tool
`webcortex_explain` answers the same question for an agent.

Where a code appears: the `code` and `hint` fields of an HTTP error body (and the
`x-webcortex-error` response header), `code`/`hint` on an agent run that did not complete and
`code` on its failed steps, `structuredContent.error` of an MCP tool error, the `errors.recent`
ring of [`/_webcortex/status`](diagnostics.md#the-live-status-view), `webcortex doctor` checks,
and CLI failures (`error[WC101]: …`).

**One exception: HTTP/1 protocol errors.** A request that does not parse as HTTP/1 at all is
answered by hyper, the HTTP library under WebCortex, before WebCortex sees it: a malformed
request line or header line (400 Bad Request), a header section over hyper's limit (431
Request Header Fields Too Large) and a request target over its limit (414 URI Too Long). These
responses have an empty body, no `code`, no `x-webcortex-error`, no `x-request-id` and none of
the security headers, and the connection is closed. hyper offers no hook for the body of its
own error responses, so this is a known limit rather than a bug; nothing about the request
reached the app, and a client that sends well-formed HTTP never meets it. (Found by the 2.9.0
fuzzing; see `SECURITY.md`, "Review — 2.9.1".)

## Internal faults (WC0xx)

### WC001 — Internal error {#wc001}

*internal · HTTP 500*

Something failed inside the server. The server log has the full error under this response's x-request-id; set WEBCORTEX_DEBUG_ERRORS=1 locally to return Python tracebacks.

### WC002 — Python handler raised {#wc002}

*internal · HTTP 500*

An unhandled exception escaped a Python handler; its traceback is in the server log. Raise webcortex.HTTPError(status, message) for failures the caller should see.

### WC003 — Behaviour failed {#wc003}

*internal · HTTP 500*

A behaviour raised an exception; its traceback is in the server log. Use ctx.halt(reason) to stop a behaviour on purpose.

### WC004 — Template failed to render {#wc004}

*internal · HTTP 500*

A page template is missing or raised while rendering; check the template name and the data the page binds.

## Configuration and environment (WC1xx)

### WC101 — Invalid application {#wc101}

*config*

The app's declarations do not validate. The message names the declaration; fix it in api.py and run `webcortex check`.

### WC102 — App failed to load {#wc102}

*config*

Importing the app module raised, or it does not define `app`. Run `python api.py` to see the traceback, or pass module:attr.

### WC103 — Core extension mismatch {#wc103}

*config*

The compiled extension (webcortex._core) is missing or from a different version than the Python package. Reinstall the wheel, or run `maturin develop` in a working copy.

### WC104 — Port already in use {#wc104}

*config*

Another process is listening on the app's port. Stop it, or choose another with --port or WEBCORTEX_PORT.

### WC105 — No database configured {#wc105}

*config · HTTP 500*

A route needs SQL but WebCortex(...) was given no database=. Pass database="sqlite://./app.db" or set WEBCORTEX_DATABASE_URL.

### WC106 — Environment variable not set {#wc106}

*config*

A declaration names an environment variable that is unset (an API key, a bearer token, a provider key). Export it or add it to .env; values are never printed.

### WC107 — Path does not exist {#wc107}

*config*

A configured directory or database path does not exist. Create it or correct the path.

### WC108 — Running app not reachable {#wc108}

*config*

Nothing answered at the app's address. Start it with `webcortex dev`, or point the command at it with --url or WEBCORTEX_HOST/WEBCORTEX_PORT.

### WC109 — Client config not written {#wc109}

*config*

`webcortex mcp install` could not write the MCP client's config file. The message names the file; check it is writable and valid JSON or TOML, or run `webcortex mcp config` and add the entry by hand.

### WC110 — Command-line usage {#wc110}

*config*

The command, a flag or an argument was not understood. `<prog> --help` lists the commands and `<prog> <tool> --help` a tool's flags; the message suggests the closest match.

### WC111 — Model endpoint refused {#wc111}

*config*

A model provider's base URL is not https:// and is not this machine, and an API key would be sent to it in plaintext (or the URL is not http(s) at all). Use https://; http:// is accepted for localhost, 127.0.0.1 and ::1. For a declared provider on a network you trust, pass allow_insecure=True to app.provider(...).

Checked when the app is declared (`app.provider`, `app.models_from_env`) and again when the
runtime builds its providers from `ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL` and declared base
URLs: a refused provider answers every call with this error rather than sending the key. A
provider is also never redirected: a 3xx answer is an error naming the status (2.11).

## Routing, HTTP and request input (WC2xx)

### WC200 — Request failed {#wc200}

*http*

The handler answered with an error status and no more specific code. Read the message; a handler can raise HTTPError(status, message, code=..., hint=...) to say more.

### WC201 — No such route {#wc201}

*http · HTTP 404*

No route matches this path. `webcortex check` lists every route, and GET /_webcortex/routes lists them on a running app.

### WC202 — Method not allowed {#wc202}

*http · HTTP 405*

The path exists but not for this method; the `allow` header lists the methods it takes.

### WC203 — Request timed out {#wc203}

*http · HTTP 504*

The handler ran past request_timeout (or agent_timeout for agents, behaviours and flows). Raise the limit on WebCortex(...) or make the handler faster.

### WC204 — Request body too large {#wc204}

*http · HTTP 413*

The body is over the 32 MB limit. Send large files to a static or device ingest route in pieces, or reference them by URL.

### WC205 — Bad request {#wc205}

*http · HTTP 400*

The request could not be used as sent: check the JSON body and parameter types against the route's schema in /_webcortex/openapi.json.

### WC206 — Missing or invalid parameter {#wc206}

*http · HTTP 422*

A required parameter was absent or could not be read. Send every required field named in the route's input schema (path, query string or JSON body).

### WC207 — Not found {#wc207}

*http · HTTP 404*

The route exists but the thing it looks up does not: check the id or key you sent.

### WC208 — Tool arguments address another route {#wc208}

*http · HTTP 400*

A path argument would have routed this tool call to a different route. Pass a plain value for the path parameter, not a path.

### WC209 — Invalid path parameter {#wc209}

*http · HTTP 400*

A path parameter contained a slash, '..', or a control character. Path parameters are single segments.

### WC210 — Upstream failed {#wc210}

*http · HTTP 502*

A proxied upstream or a pulled camera did not answer properly. Check that it is reachable from the server and that its bearer_env is set.

### WC211 — Database rejected the query {#wc211}

*http · HTTP 400*

SQLite refused the statement or its values (a constraint, a type). The message is SQLite's; check the values you sent.

### WC212 — No such control endpoint {#wc212}

*http · HTTP 404*

That path is not part of the control plane. GET /_webcortex/health, /status, /routes, /tools, /usage and /audit are the common ones.

### WC213 — WebSocket required {#wc213}

*http · HTTP 426*

This route is a WebSocket. Connect with `Upgrade: websocket` (webcortex.client.WebSocket or DeviceConnection).

### WC214 — Conflict {#wc214}

*http · HTTP 409*

The request conflicts with the current state of the resource; re-read it and retry.

### WC215 — Unavailable {#wc215}

*http · HTTP 503*

A subsystem this route needs is not running in this process (for example the agent runtime), or has no room: at most max(32, workers × 8) behaviour runs go at once, and a run past that is refused rather than queued. Check the server log at boot; for behaviours, retry shortly or raise WEBCORTEX_MAX_BEHAVIOURS.

### WC216 — Request body too slow {#wc216}

*http · HTTP 408*

The client announced a body but did not finish sending it within request_timeout (agent_timeout on agent, behaviour and flow routes). Send the whole body promptly, or raise the limit on WebCortex(...).

### WC217 — Upstream response too large {#wc217}

*http · HTTP 502*

A proxied upstream answered with a body over its max_response_bytes (64 MiB by default). Raise it on app.upstream(..., max_response_bytes=...) or page the upstream's response.

### WC218 — Too many connections {#wc218}

*http · HTTP 503*

The server already holds max_connections open connections (10,000 by default), WebSockets included. Retry shortly, close idle connections, or raise max_connections on WebCortex(...).

### WC219 — Trace not found {#wc219}

*http · HTTP 404*

No trace with that id is held. Traces are kept in memory, newest first, up to app.tracing(keep=...) and not across a restart; GET /_webcortex/traces (or `webcortex trace`) lists the ones there are, and "latest" names the newest.

### WC220 — Unsupported MCP protocol version {#wc220}

*http · HTTP 400*

The client asked for an MCP revision this server does not speak. The error's data lists the supported revisions: 2026-07-28 per request, or the initialize handshake for 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05.

### WC221 — MCP header mismatch {#wc221}

*http · HTTP 400*

An MCP 2026-07-28 request over HTTP must send MCP-Protocol-Version, Mcp-Method and (for tools/call, resources/read and prompts/get) Mcp-Name headers equal to the body's values. Use an MCP client library, or send the headers it would.

## Agents, behaviours, flows and providers (WC3xx)

### WC300 — Agent run failed {#wc300}

*agent · HTTP 502*

The run stopped on an error. The last step's `error` says which call failed; GET /_webcortex/status shows recent runs.

### WC301 — Provider key not set {#wc301}

*agent · HTTP 502*

The model's provider needs an API key that is not set. Export ANTHROPIC_API_KEY or OPENAI_API_KEY (or the provider's api_key_env), use a local ollama/<model>, or set WEBCORTEX_FAKE_PROVIDER=1 for tests. `webcortex doctor` checks every model.

### WC302 — Undeclared provider {#wc302}

*agent · HTTP 502*

The model name has a prefix no provider answers to. Declare it with app.provider(name, base_url=...), or use ollama/, openai/ or anthropic/.

### WC303 — Provider unreachable {#wc303}

*agent · HTTP 502*

The model provider could not be reached. Check the base URL and network; for Ollama run `ollama serve` (OLLAMA_HOST). `webcortex doctor --online` probes each provider.

### WC304 — Provider returned an error {#wc304}

*agent · HTTP 502*

The model provider answered with an error status (bad model name, overloaded, invalid request). The message carries the provider's own detail.

### WC305 — Unreadable provider response {#wc305}

*agent · HTTP 502*

The provider answered with something that is not its wire format. Check that the base URL points at the API, not a web page.

### WC306 — Malformed agent request {#wc306}

*agent · HTTP 400*

An agent route takes {"input": str, "session_id"?: str, "reset"?: bool, "images"?: [...]}; `input` is required and must be a string.

### WC307 — Tool not available to agent {#wc307}

*agent*

The model asked for a tool this agent was not given. Add it to the agent's tools=[...] if it should have it.

### WC308 — Tool call failed {#wc308}

*agent*

A tool the agent called answered with an error; its code and message are in the step. The model sees the error and may retry.

### WC309 — Approval required {#wc309}

*agent*

This tool is gated with approval="required". A human decides with POST /_webcortex/approvals/{id}; it cannot be called directly over MCP.

### WC310 — Approval not found {#wc310}

*agent · HTTP 404*

No pending approval has that id: it was already decided, or it expired (approval_ttl_secs). GET /_webcortex/approvals lists the pending ones.

### WC311 — Context provider failed {#wc311}

*agent · HTTP 502*

A context provider named in context=[...] failed while the run started. Check its SQL or Python handler.

### WC312 — Response cut off at max_tokens {#wc312}

*agent*

The model ran out of max_tokens mid-answer, and no tool call in that response was run. Raise max_tokens, or reasoning="none" for local thinking models.

### WC313 — Invalid image input {#wc313}

*agent · HTTP 400*

An image in `images` is not a supported {"$image": ...} marker, is too large, or names an internal host. Use webcortex.Image.

### WC314 — Unknown tool {#wc314}

*agent*

No exposed tool has this name. tools/list (MCP) or GET /_webcortex/tools shows the names this caller can use.

### WC315 — Flow step failed {#wc315}

*agent · HTTP 500*

A step of the flow failed or was refused; the message names the step. Run that tool alone to see its error.

### WC316 — Watcher run failed {#wc316}

*agent*

A watcher's agent run failed; the insight carries the error. GET /_webcortex/status shows the watcher's recent runs.

### WC317 — Malformed tool call {#wc317}

*agent*

The model asked for a tool with arguments that are not a JSON object (cut off, garbled, or a bare value), so the tool was not run. The model is told and may retry; a small local model that keeps doing it needs a larger max_tokens or a simpler input schema.

### WC318 — Answer does not match the output schema {#wc318}

*agent · HTTP 502*

The agent has an output schema and its answer still did not match after being corrected twice. The failing steps list what was wrong. Simplify the schema, say in the system prompt what each field means, raise max_tokens if the answer is being cut off, or use a stronger model. A problem saying checking stopped after some number of steps means the schema's alternatives multiply at one place; give the union fewer, flatter members.

### WC319 — No recorded response to replay {#wc319}

*agent · HTTP 502*

A run replayed from a cassette asked for a model response the cassette does not hold: the agent's system prompt, model, tools or options changed since it was recorded, or the run now takes a different path. If the change is intended, record again with `webcortex eval --record`.

### WC320 — Unreadable cassette or eval {#wc320}

*agent*

An eval could not be run: its cassette file is not valid JSON or not a cassette this version reads, or the eval names a target that is not a tool. Delete the cassette and record again with `webcortex eval --record`, or fix the target in app.eval(...).

### WC321 — Nothing to fan out over {#wc321}

*agent · HTTP 500*

A map flow found no list where it looked, or a list longer than its max_items. over= names where the list is ("$.topics" in the plan's output, "$input.items" in the flow's input); without it the value itself must be a list or hold one under "items". Give a planner agent an output= type so its list is a real list, and raise max_items if the list is meant to be that long.

### WC322 — Critic gave no verdict {#wc322}

*agent · HTTP 500*

A refine flow's critic must answer an object with a boolean "passed" ("pass" is read too) and, when it is false, a "feedback" string. Give a critic agent an output= type with those two fields, or return that object from the critic's handler.

### WC326 — Tool result does not match its output schema {#wc326}

*agent · HTTP 500*

The tool returned a value its declared output schema does not allow, so the value was not sent (MCP requires structured results to conform). Fix the handler or its return annotation, or turn checking off with app.mcp(output_schemas=False).

### WC327 — Confirmation required {#wc327}

*agent*

The tool may destroy something and this run cannot ask (no terminal). Pass --yes to run it, or --dry-run to see what it would do. Declare destructive=False on a tool that only adds or reads.

### WC328 — Model refused {#wc328}

*agent · HTTP 502*

The model declined the request (Anthropic stop_reason "refusal"); the step's error names the policy category, and nothing it produced was used. Reword the request, or retry on another model: on the Claude API, betas=["server-side-fallback-2026-07-01"] with options={"fallbacks": "default"} lets the API retry on a recommended model. A reasoning_extraction refusal means a prompt or schema asks the model to write out its reasoning; ask for a short explanation instead.

A refusal is never taken for an answer: an agent run is `failed` with the category in its last step's
`error` (`model "claude-fable-5-2" refused to answer (WC328, category cyber): …`), nothing the
model sent with it is kept in the session, `ctx.ask` raises a `RuntimeError` with `code` and `category`, and a
flow whose classifier refused answers 502 with this code. See
[Models](models.md#refusals-and-server-side-fallback).

### WC329 — Model did not call the required tool {#wc329}

*agent · HTTP 502*

Structured output needs the answer as a tool call. This model does not accept a forced tool_choice, so it was asked with tool_choice auto and an instruction, answered in text, was asked once more, and answered in text again. Say in the system prompt that the answer goes through the tool, simplify the schema, or use a model that accepts forced tool use.

Raised for an agent's `output=`, `ctx.ask(schema=...)` and a flow's classifier on Claude Opus 5.5,
Sonnet 5.5, Fable 5.1/5.2 and Mythos 5.1/5.2 (or any model that answered a forced call with the
API's 400). See [Structured output](structured-output.md#models-that-refuse-forced-tool-use).

### WC330 — Response filled the context window {#wc330}

*agent*

The model stopped because the conversation filled its context window (model_context_window_exceeded), before max_tokens; no tool call in that response was run. Send less: set context_window= so older turns are compacted, lower tool_result_limit, or start a new session.

The run's status is `max_tokens`, as for any response that was cut off; the code tells the two apart.

## Budgets and limits (WC4xx)

### WC401 — Rate limited {#wc401}

*limits · HTTP 429*

Too many requests from this caller. Wait for retry-after seconds, or raise app.rate_limit(per_second=..., burst=...).

### WC402 — Token budget exhausted {#wc402}

*limits*

The run hit its token_budget (its own, or the request tree's shared one). Raise token_budget, use a cheaper model alias, or bound context with tool_result_limit / context_window.

### WC403 — Nesting too deep {#wc403}

*limits · HTTP 508*

Agents, behaviours or flows called each other past max_invocation_depth: usually something calling itself. Break the cycle.

### WC404 — Step limit reached {#wc404}

*limits*

The run used max_steps before the model stopped asking for tools. Raise max_steps, or give the agent fewer, sharper tools.

### WC405 — MCP batch too large {#wc405}

*limits*

A JSON-RPC batch may hold at most 32 messages. Split it.

### WC406 — Returned generator too large {#wc406}

*limits · HTTP 500*

A handler, behaviour or tool returned a generator (or other lazy iterable) that went past WEBCORTEX_MAX_RESULT_ITEMS (default 100000) or WEBCORTEX_MAX_RESULT_BYTES (default 64 MiB). A response is sent whole, so return a bounded result: page it, or raise the limits.

### WC407 — Tool-call limit reached {#wc407}

*limits*

The request tree used its max_tool_calls: every flow step, agent tool call, handoff and behaviour ctx.call in one tree counts, together (default 2000, set by the tree's root as token_budget is). Raise max_tool_calls on the flow, agent or behaviour that starts the tree, lower a map's max_items, or check for agents passing a conversation back and forth.

The allowance is taken atomically before a call starts, so concurrent workers in a map never
make more calls than the limit. An agent run stops with status `budget_exhausted` and this
code; a flow returns what finished, with status `budget_exhausted`. In
`app.agent_tools(max_tool_calls=...)` the limit is per tool set and the refused call comes back
as an error result.

### WC408 — Time limit reached {#wc408}

*limits*

The request tree ran past its max_seconds, so no further model call or tool call was started; what finished is returned. Raise max_seconds on the flow, agent or behaviour that starts the tree, or lower a map's max_items or concurrency.

## Devices, actuators and the emergency stop (WC5xx)

### WC501 — Unknown device {#wc501}

*devices · HTTP 404*

No device has that name. Declare it with app.camera(name) or app.sensor(name); GET /_webcortex/devices lists them.

### WC502 — Actuators halted {#wc502}

*devices · HTTP 423*

The emergency stop is engaged, so nothing that moves hardware runs. An operator releases it with `webcortex release` or POST /_webcortex/release (admin scope).

### WC503 — No frame yet {#wc503}

*devices · HTTP 404*

The device has not sent a frame. Open /devices/<name>/connect on the camera, or push frames to its ingest route.

### WC504 — Frame faster than max_fps {#wc504}

*devices · HTTP 429*

The device is sending faster than its max_fps; the frame was dropped. Slow the sender or raise max_fps.

### WC505 — Invalid frame or telemetry {#wc505}

*devices · HTTP 422*

The frame is not a PNG/JPEG/GIF/WebP, is over max_frame_bytes, or the telemetry is not a JSON body (a body that is not JSON at all is answered 400; the rest 422).

### WC506 — Camera unreachable {#wc506}

*devices · HTTP 502*

A pulled IP camera did not answer with a snapshot. Check its URL, its bearer_env, and that it is reachable from the server.

### WC507 — Actuators run only in the served app {#wc507}

*devices · HTTP 423*

This process (stdio MCP, the in-process CLI or a test client) has no emergency stop anyone could reach, so actuator tools are refused here. Call the served app instead: --url, or MCP over HTTP.

## Authentication and security (WC6xx)

### WC601 — Authentication required {#wc601}

*auth · HTTP 401*

This route needs a credential. Send the API key in the x-api-key header (or Authorization: Bearer <jwt>).

### WC602 — Missing scope {#wc602}

*auth · HTTP 403*

The caller is authenticated but lacks a scope this route requires; the message names it. Use a key whose app.api_key(..., scopes=[...]) includes it.

### WC603 — Invalid credential {#wc603}

*auth · HTTP 401*

The API key or token was not accepted (unknown, expired or malformed). Check the key, or mint one with `webcortex keygen` and register it with app.api_key(env_var, ...).

### WC604 — Admin scope required {#wc604}

*auth · HTTP 401*

The /_webcortex control plane needs the 'webcortex:admin' scope once any auth is configured. Use an admin key: app.api_key(env, id=..., scopes=['webcortex:admin']).

### WC605 — Cross-origin request refused {#wc605}

*auth · HTTP 403*

A browser on another origin sent a state-changing request or a WebSocket upgrade. List that origin in app.cors(...) if it should be allowed.

### WC606 — CORS origin not allowed {#wc606}

*auth · HTTP 403*

The preflight's Origin is not in app.cors(...). Add it there.

### WC607 — Needs an authenticated caller {#wc607}

*auth · HTTP 401*

Anonymous callers share one identity, so @principal-scoped data and agent sessions need a real credential.

### WC608 — No authentication configured {#wc608}

*auth*

Every route is public. Add app.api_key('WEBCORTEX_API_KEY', id='service', scopes=[...]) before exposing the app beyond localhost.

### WC609 — Unauthorized (raised by the app) {#wc609}

*auth · HTTP 401*

The app's own code answered 401 (for example a wrong password at login); its message says why. WebCortex's own credential checks answer WC601, WC603 or WC604 instead.

### WC610 — Forbidden (raised by the app) {#wc610}

*auth · HTTP 403*

The app's own code refused this caller with 403; its message says why. A missing WebCortex scope answers WC602 and a cross-origin refusal WC605 instead.

## Tool servers: the guard, serving, installing and lints (WC7xx)

Refusals of the guard helpers (`app.upstream`, `app.files`, `app.program`, `app.secret`), the
strict-mode tripwire, the limits on tool results, `mcp serve --http`, `mcp install` and `mcp pin`, and
the security lints `webcortex check` runs over tool modules (WC740 to WC753, WC755, WC756: WC740, WC743,
WC744, WC746, WC752, WC755 and WC756 are problems, the rest warnings).

### WC700 — Capability not declared {#wc700}

*guard · HTTP 403*

A tool used something its server does not declare. Declare it (app.upstream, app.files, app.program or app.secret) and use that handle; `<prog> manifest` lists what is declared.

### WC701 — Origin not allowed {#wc701}

*guard · HTTP 403*

The URL's scheme, host or port is not a declared upstream, or the URL is malformed (user info, a backslash, an IPv4 shorthand such as 0x7f.1). Declare the API with app.upstream(name, "https://host") and call it through that handle.

### WC702 — Address refused {#wc702}

*guard · HTTP 403*

The host is, or resolves to, a loopback, private, link-local or cloud-metadata address. For a local service pass allow_private=True to app.upstream(...); metadata addresses are never reachable.

### WC703 — Redirect refused {#wc703}

*guard · HTTP 403*

The upstream answered with a redirect, which is not followed (or it left the declared origins, or went from https to http). Point the upstream at the final URL, or pass redirects=N to app.upstream(...).

### WC706 — Upstream answered an error {#wc706}

*guard · HTTP 502*

The upstream API answered with an error status; the message names it. 401/403: check the secret it is called with; 404: the record does not exist; 429: retry after retry_after seconds; 5xx: the upstream failed.

### WC707 — Path refused {#wc707}

*guard · HTTP 403*

Give a file name relative to the root: no '..', no absolute path, no drive letter, stream, '~' or reserved device name (CON, NUL).

### WC708 — Link or special file refused {#wc708}

*guard · HTTP 403*

Symbolic links, FIFOs, devices and other mounts are refused under a root. Declare the root with symlinks=True to follow links that stay inside it.

### WC709 — File too large {#wc709}

*guard · HTTP 413*

The file is over the root's max_bytes (1 MiB by default). Read a smaller file, or raise max_bytes on app.files(...).

### WC710 — Root is read-only {#wc710}

*guard · HTTP 403*

The root was declared without write=True, so nothing under it can be written. Declare it with app.files(name, path, write=True) if the tool should write.

### WC711 — Program not declared {#wc711}

*guard · HTTP 403*

Run programs through a declared handle, app.program("name"), with a list of arguments. A command string (a shell) is never run; a value that starts with '-' goes after '--'.

### WC712 — Program timed out or wrote too much {#wc712}

*guard · HTTP 504*

The program ran past its timeout or wrote more than max_output bytes, and its process group was killed. Raise timeout= or max_output= on .run(...), or narrow what it does.

### WC714 — Secret file permissions {#wc714}

*guard*

The --env-file (or a secret file) is readable by group or others. Make it private: chmod 600 <file>.

### WC716 — Tool output too large {#wc716}

*guard · HTTP 502*

The tool's result is larger than its max_output (1 MiB by default). Page it or narrow the query; raise max_output on the tool, or set on_overflow="truncate", if a large answer is intended.

### WC717 — Too many concurrent tool calls {#wc717}

*guard · HTTP 429*

The server is already running tool_max_concurrent calls (8 by default). Retry shortly; the error's retry_after says when.

### WC719 — Strict mode refused an action {#wc719}

*guard · HTTP 403*

A tool opened a connection, ran a program or wrote a file its server does not declare, and strict mode stopped it. Use the guard helper (app.upstream, app.files, app.program) or declare the capability. The tripwire is not a sandbox.

### WC720 — File not found {#wc720}

*guard · HTTP 404*

No file or directory by that name exists under the root. List the directory to see what is there.

### WC721 — Declared program not found {#wc721}

*guard · HTTP 503*

The declared program is not installed or not executable on this machine. Install it, or give its absolute path: app.program(name, path=...).

### WC722 — Invalid value for a guard helper {#wc722}

*guard · HTTP 400*

A path variable, header or argument handed to a guard helper was empty, held a control character or NUL, or was not a str. Check the value the tool passes.

### WC730 — HTTP on a non-loopback address needs a token {#wc730}

*guard*

`mcp serve --http` was asked to listen beyond this machine without a bearer token. Pass --token-env VAR (a variable holding the token clients must send), or bind 127.0.0.1.

### WC731 — Host not allowed {#wc731}

*guard · HTTP 403*

The Host header does not name this machine (localhost, 127.0.0.1, [::1]) or a name in allowed_hosts=. A page that rebinds its own name to 127.0.0.1 sends its own Host, and is refused.

### WC732 — Tool definitions changed {#wc732}

*guard*

The server's tool definitions no longer match the pinned digest. Review what changed (`<prog> mcp verify`), then re-pin with `<prog> mcp pin --write` and install again.

### WC733 — Install entry cannot be pinned {#wc733}

*guard*

The command comes from a local or editable install, so the entry runs it by absolute path. Publish the package (or install a released version) for a pinned uvx or pipx entry.

### WC734 — Install target refused {#wc734}

*guard*

Refusing to write an MCP client config inside site-packages (or another installed location). Run the command from your project directory.

### WC740 — Lint: a shell in a tool module {#wc740}

*guard*

subprocess with shell=True, os.system or os.popen runs a command string through a shell. Declare the program (app.program) and pass a list of arguments.

### WC741 — Lint: network call outside the guard {#wc741}

*guard*

urllib, http.client, socket, requests, httpx, aiohttp or urllib3 used directly in a tool reaches any host. Declare the API with app.upstream(...) and call it through the handle, or mark the line `# guard: allow WC741 <reason>`.

### WC742 — Lint: a parameter reaches a file path {#wc742}

*guard*

A tool parameter flows into open(), Path(), os.path.join or shutil without a root, so '..' or an absolute path reads anywhere. Use app.files(...) and its read/write methods.

### WC743 — Lint: SQL built from strings {#wc743}

*guard*

An f-string, %-format, .format() or concatenation builds the SQL a tool runs. Pass values as parameters (`execute(sql, params)`).

### WC744 — Lint: code or object loading {#wc744}

*guard*

eval, exec, compile, pickle.loads, marshal.loads or yaml.load without SafeLoader run or rebuild whatever the input says. Parse data with json, or yaml.safe_load.

### WC745 — Lint: secret from os.environ, or a literal secret {#wc745}

*guard*

Read secrets with app.secret("NAME"), which registers the value for redaction and lists the name in the manifest; never write a credential in the source.

### WC746 — Lint: stdout in a tool module {#wc746}

*guard*

print() without file=, sys.stdout.write or os.write(1, ...) in a tool module. Over stdio, stdout is the protocol; log to stderr (logging) or return the data.

### WC747 — Lint: instruction-like or invisible text {#wc747}

*guard*

A description, title, schema text or instructions holds text a model may read as an instruction ("ignore previous", <system>) or characters a reader cannot see. Rewrite it as a plain description.

### WC748 — Lint: a read-only tool that writes {#wc748}

*guard*

A tool declared read_only=True calls a non-GET upstream method, a write root or a program. Drop read_only, or move the write into another tool.

### WC749 — Lint: open_world does not match {#wc749}

*guard*

A tool that calls an upstream should say open_world=True (its results come from outside), and one that says open_world=True should reach something outside.

### WC750 — Lint: definitions lock missing or stale {#wc750}

*guard*

tools.lock does not match the server's definitions. Review the change and run `<prog> mcp pin --write`.

### WC751 — Lint: framework dependency not pinned {#wc751}

*guard*

pyproject.toml depends on web-cortex-framework without an upper bound. Pin it, e.g. "web-cortex-framework>=2.11,<2.12", so a new release cannot change the server under its users.

### WC752 — Lint: the caller's Authorization read in a tool {#wc752}

*guard*

A tool reads the request's Authorization header, which is the MCP client's token for this server, not a credential for anything else (token passthrough). Call upstreams with their own secret: app.upstream(..., bearer=app.secret("NAME")).

### WC753 — Lint: tool server with nothing declared {#wc753}

*guard*

A ToolServer with strict mode off and no capabilities declared: nothing limits what its tools reach. Declare what it uses (app.upstream, app.files, app.program) and keep strict mode on.

### WC754 — Tool server exposure or file permissions {#wc754}

*guard*

doctor found the audit log or env file readable by others, or an HTTP endpoint with tools and no token. Make the files 0600, and serve HTTP with --token-env (or bind 127.0.0.1).

### WC755 — Lint: a tool argument reaches a program before "--" {#wc755}

*guard*

A value a model chooses is passed to a declared program's run() with no "--" before it, so a value starting with "-" is read as an option (sort -o<file> writes a file). Put "--" before the model's arguments: sort.run("-f", "--", name), or refuse values that start with "-". A declared shell or interpreter run with -c is flagged too.

### WC756 — Lint: a tool file could not be checked {#wc756}

*guard*

webcortex check could not parse this file (an expression nested too deeply for the parser), so none of its lints ran; Python cannot import such a file either. Split the deeply nested expression into steps.
