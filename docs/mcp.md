# MCP server

Every WebCortex app is a [Model Context Protocol](https://modelcontextprotocol.io) server. A route,
agent, behaviour or flow declared with `tool=True` is an MCP tool; `@app.mcp_resource` and
`@app.mcp_prompt` add resources and prompts. The same declarations are HTTP endpoints and
[agent CLI](agent-cli.md) commands: one definition, three surfaces, and one place in the runtime
(`surface.rs`) where a call is checked and made.

```python
from typing import TypedDict
from webcortex import WebCortex

app = WebCortex("notes", description="A small notes service.")
app.api_key("NOTES_AGENT_KEY", id="agent", scopes=["webcortex:mcp", "notes:read", "notes:write"])
app.mcp(instructions="Notes for the team. Search before you add.")

class Note(TypedDict):
    id: int
    title: str
    body: str

@app.tool("search_notes", read_only=True, scopes=["notes:read"])
def search_notes(query: str, limit: int = 10) -> list[Note]:
    """Search note titles and bodies. Returns at most `limit` notes."""

@app.get("/notes/{id}", tool=True, tool_name="get_note", scopes=["notes:read"],
         resource="notes://{id}", title="Get a note")
def get_note(id: int) -> Note:
    """Return one note by id."""

@app.tool("add_note", destructive=False, scopes=["notes:write"])
def add_note(title: str, body: str) -> Note:
    """Create a note."""

@app.mcp_resource("notes://recent", title="Recent notes", scopes=["notes:read"])
def recent() -> list[Note]:
    """The ten most recently edited notes."""

@app.mcp_prompt("summarise_note", title="Summarise a note")
def summarise_note(id: str, style: str = "short") -> str:
    """Ask for a summary of one note."""
    return f"Read notes://{id} and summarise it in a {style} paragraph."
```

## Transports and revisions

| | |
|---|---|
| Streamable HTTP | `POST {control_prefix}/mcp` (`/_webcortex/mcp`) on the running app; `app.mcp(mount="/mcp")` adds a second path |
| stdio | `webcortex mcp serve api.py --stdio`, or `<your-script> mcp serve --stdio` |

The server speaks **MCP 2026-07-28** (stateless: the revision and client capabilities travel in each
request's `_meta`, with `server/discover`) and the **`initialize` handshake** of 2025-11-25,
2025-06-18, 2025-03-26 and 2024-11-05, on the same endpoint. The era is decided per message; no
session is ever minted.

| | 2026-07-28 | handshake revisions |
|---|---|---|
| `resultType: "complete"`, serverInfo in `_meta` | every result | `initialize` only |
| `ttlMs` / `cacheScope` | list and discover results (300 s; `private` when auth is configured); `resources/read` 0 | none |
| `structuredContent`, `outputSchema` | the tool's value and schema as declared | an object: a list or scalar is `{"result": value}`, its schema wrapped the same way |
| resource not found | `-32602` | `-32002` |
| unknown method over HTTP | 404, `-32601` | 200, `-32601` |
| a JSON-RPC batch | refused (400, `-32600`) | up to 32 messages, one rate-limit token per `tools/call` |

Over HTTP a 2026-07-28 request must also send `MCP-Protocol-Version`, `Mcp-Method` and (for
`tools/call`, `resources/read`, `prompts/get`) `Mcp-Name` headers equal to the body (the
`=?base64?…?=` form is decoded first); a mismatch is `-32020` (`WC221`). An unknown revision is
`-32022` (`WC220`) with the supported list. `GET` and `DELETE` on the endpoint are 405. An
`initialize` asking for a revision the server does not have is answered with 2025-11-25.

The official Python SDK (`mcp` 2.x) is tested against both eras over both transports
(`tests/test_mcp_interop.py`).

## Who may reach it

- No authentication configured: open, like every route (`webcortex security` says so).
- Authentication configured: the endpoint needs **`webcortex:mcp`** (or `webcortex:admin`).
  `webcortex:mcp` reaches the MCP endpoint and nothing else on the control plane. Give an MCP
  client a key with `webcortex:mcp` and the tools' own scopes, never an admin key.
- Tools, resources and prompts are each held to their own scopes. A caller sees only what it
  could use; one it lacks the scopes for is not listed (a resource or prompt is "not found").
- The built-ins (`webcortex_status`, `webcortex_explain`, `webcortex_trace`, `webcortex://status`,
  `webcortex://errors`) need `webcortex:admin` once auth is on. `app.mcp(builtins=False)` hides
  them.
- To let anonymous callers use MCP on an app with auth: `app.anonymous_scopes("webcortex:mcp")`.
- Browser cross-origin POSTs are refused unless `app.cors(...)` allows the origin (WC605).
- Over stdio, identity comes from the environment: `WEBCORTEX_API_KEY` / `WEBCORTEX_TOKEN`
  through the app's authenticator (a refused credential stops the server, WC603), else
  `--scopes a,b`, else anonymous. `webcortex:admin` is never implied.

OAuth (the spec's optional authorization) is not implemented: clients send the API key header or
a bearer JWT, which already authenticate on `/mcp`.

## Tools

A tool's descriptor carries `name`, `title` (`title=`, else the summary), `description` (the
docstring), `inputSchema` (from the signature, always an object), `outputSchema` (from the return
annotation, when there is one), `annotations` and `_meta`:

```json
"annotations": {"title": "Get a note", "readOnlyHint": true, "idempotentHint": true,
                "destructiveHint": false, "openWorldHint": false},
"_meta": {"webcortex/approval": "never", "webcortex/actuator": false, "webcortex/op": "python",
          "webcortex/destructive": false}
```

`requiresApproval` and `actuator` are also still inside `annotations`, deprecated: read
`_meta`. Examples (`examples=[...]`) appear in `_meta["webcortex/examples"]`, never in a
description. Tools are listed in declaration order, then the built-ins, `page_size` (200) per page.

### Destructive tools

One rule decides whether a tool may destroy something, for MCP, the CLI and `webcortex check`:

1. `destructive=` declared: that.
2. `read_only=True` (the default for GET): no.
3. An actuator, or a DELETE: yes.
4. An agent, behaviour or flow: yes when any tool it can reach is destructive or undeclared.
5. Anything else: **not declared**. MCP leaves `destructiveHint` out, so clients assume `true`; the
   CLI asks for `--yes`; `check` warns. Declare `destructive=False` on a tool that only adds.

`app.resource(..., tools=True)` declares create as non-destructive and update and delete as
destructive.

### Results and errors

A result is `structuredContent` (the value) plus the value as text for the model; images a tool
returns become MCP image items. When a tool declares an output schema the result is checked
against it before it is sent; a mismatch is an error result, **WC326**, naming the failing path
(`app.mcp(output_schemas=False)` turns checking and advertising off). A failing tool is an
`isError` result with `structuredContent.error = {code, message, hint, status}`; an unknown tool
is a JSON-RPC `-32602` (WC314).

Approval-gated tools (`approval="required"`), and flows that would run one, are refused with WC309,
whatever the caller holds: approving happens on the served app (`POST /_webcortex/approvals/{id}`
with admin) for a run an agent suspended. An agent exposed as a tool still suspends at a gated tool
and returns `awaiting_approval`.

Agents, behaviours and flows called over MCP get `agent_timeout`; other tools `request_timeout`, or
their own `timeout=`.

**Limits and hygiene (2.11).** On every agent surface (MCP over HTTP and stdio, the agent CLI, the
test client):

- A result whose encoding is over the tool's `max_output` (default `tool_max_output`, 1 MiB) is an
  error, **WC716**, naming its size and the limit; with `on_overflow="truncate"` a string or a
  list is cut to fit and the result carries `_meta["webcortex/truncated"] = true`.
- At most `tool_max_concurrent` calls (default 8) run at once; another is **WC717**, `retryable`,
  `retry_after: 1`.
- Every string of a result (keys too), every resource text, prompt message and error message is
  cleaned once, in `surface.rs`: the values of the app's declared secrets (`app.secret`, the
  environment or `NAME_FILE`) and their base64 and URL-encoded forms become `[secret:NAME]`;
  credential-shaped text (`Authorization` values, bearer tokens, `api_key=`/`token=` parameters, URL
  passwords) becomes `[redacted]`; characters a reader cannot see but a model reads (the Unicode tag
  block, bidi controls, zero-width characters, C0/C1 controls but newline and tab) are removed. A
  zero-width joiner between emoji survives.
- Results of an `open_world` tool, and every resource, are content from outside the server's
  control: `_meta["webcortex/untrusted"] = true` (`untrusted=` overrides). `untrusted="wrap"` also
  fences the text block between `[untrusted content from <tool>: begin <nonce>]` and
  `[end <nonce>]`, with a nonce fresh per call. The marker is advice to the model, not a control:
  what limits a steered model is what the server's capabilities let a tool reach.

### The audit log

`WebCortex(audit="audit.jsonl")` (or `<prog> mcp serve --audit-log PATH`, or
`WEBCORTEX_AUDIT_LOG`; `"-"` is stderr) writes one JSON line per tool call, resource read and prompt
get on an agent surface, in the shape the agent-CLI contract shares with Jongo (`"audit": 1`):

```json
{"audit": 1, "id": "3f2a9c1d0b7e4a65", "ts": "2026-11-24T17:02:03.456Z",
 "server": {"name": "acme", "version": "1.2.0"}, "surface": "mcp-stdio", "principal": "stdio",
 "tool": "get_issue", "arguments_sha256": "…", "argument_keys": ["issue_id"], "destructive": false,
 "dry_run": false, "outcome": "ok", "duration_ms": 41.2, "output_bytes": 812}
```

`outcome` is `ok`, `error`, `refused` (scopes, the gate, a limit or a guard refusal) or `timeout`;
a failure adds `code` and, for a guard refusal, `capability`. Argument values are written only for a
tool declared with `audit_args="redacted"`, through the same cleaning as results and cut to 500
characters each; otherwise only their digest and keys. Never a result body, never a secret. The file
is created 0600 and appended to, one write per record; a symbolic link is refused; a sink that fails
is reported once and never fails a call. The result's `_meta["webcortex/audit_id"]` (and the CLI's
`"audit_id"`) names the record. Upstream calls made through a Python upstream handle are not yet in
the record.

### Proxy tools

`app.proxy("GET", "/issues/{id}", upstream="acme", tool=True, tool_name="get_issue")` is a tool with
no handler: each `{name}` in the path is a required string argument (`get_issue --id 7`), sent to the
upstream as one encoded segment (`..` and a `/` are refused, WC209). On a `ToolServer` each upstream
has its own client whose resolver refuses a name that resolves to a loopback, private, link-local or
metadata address (WC702) unless the upstream says `allow_private=True`, and a header value may come
from `app.secret(...)`.

## Resources and prompts

`@app.mcp_resource(uri, ...)` serves a fixed URI (`notes://recent`) or an RFC 6570 level-1
template (`notes://{id}`, one path segment per variable, percent-decoded once). It is an ordinary
GET route underneath, held to its scopes. `resource="notes://{id}"` on a GET route does the same
for an existing route. Fixed URIs are matched before templates. Returning `str` gives text,
`bytes` a base64 blob, anything else JSON. There is no dynamic enumeration of resources, so
runtime data never reaches a name or a title. The `webcortex://` scheme is reserved; a gated route
cannot be a resource.

`@app.mcp_prompt(...)` takes `str` parameters (MCP prompt arguments are strings) and returns a
`str` (one user message) or a list of `{"role": "user" | "assistant", "content": str}`.

## Progress and cancellation

A `tools/call` with `params._meta.progressToken` gets `notifications/progress` with an increasing
`progress`:

- an agent: the step number of `max_steps`, and the tool's name (never model text or output);
- a behaviour: each `ctx.progress(done, total=None, message="")`;
- a flow: each step.

Plain Python tools do not report progress. Over HTTP the answer is Server-Sent Events when the
call asked for progress, the client's `Accept` lists `text/event-stream`, and the tool is an agent,
behaviour or flow: progress, then the result, with a keep-alive comment at least every 15 s. Over
stdio the notifications are lines; in `MCPTestClient`, `result.progress`.

Cancelling: over HTTP, close the connection or the SSE stream; a handshake-era client may also
send `notifications/cancelled`, which is honoured from the same authenticated caller only (one
caller cannot cancel another's call, and anonymous callers cannot tell their ids apart). Over
stdio, `notifications/cancelled {requestId}`. A cancelled run stops at its next model or tool
call; a synchronous Python handler already running finishes, and its result is discarded.

## Not supported, on purpose

| | why |
|---|---|
| sampling, elicitation | a second model path, and a way to move the human check to the client the gate exists to constrain |
| roots, completion | nothing in a WebCortex app uses them |
| `subscriptions/listen`, resource subscriptions, `listChanged` | nothing changes while a process runs |
| the tasks extension | long runs are agents and approvals, already |
| MCP logging | deprecated in 2026-07-28; logs go to stderr (stdio) or OTLP |
| the old HTTP+SSE transport, sessions | stateless by design |
| OAuth authorization | optional in the spec; WebCortex does not run an authorization server |

## Client setup

`webcortex mcp config` prints an entry; `webcortex mcp install` writes it. Neither puts a key in a
file: each writes a reference to `WEBCORTEX_API_KEY` in the client's own syntax, and
`--show-secrets` embeds the value on stdout only.

```console
$ webcortex mcp install api.py --client claude-code --stdio --yes     # .mcp.json
$ webcortex mcp install api.py --client claude-code --scope user       # prints `claude mcp add --scope user ...`
$ webcortex mcp install api.py --client claude-desktop --yes           # claude_desktop_config.json
$ webcortex mcp install api.py --client cursor --http --yes            # .cursor/mcp.json
$ webcortex mcp install api.py --client codex --scope user --yes       # ~/.codex/config.toml
```

| client | project | user | the key |
|---|---|---|---|
| Claude Code | `.mcp.json` | `claude mcp add --scope user …` (printed) | `${WEBCORTEX_API_KEY:-}` |
| Claude Desktop | — | `claude_desktop_config.json` (stdio) | not expanded: add it to `env`, or `--scopes` |
| Cursor | `.cursor/mcp.json` | `~/.cursor/mcp.json` | `${env:WEBCORTEX_API_KEY}` |
| Codex | `.codex/config.toml` (trusted projects) | `~/.codex/config.toml` | `env_vars` / `env_http_headers` |

`install` shows the change first, writes off a terminal only with `--yes`, keeps every other server
in the file and a `.bak` of it, and refuses to replace a different entry of the same name without
`--force` (WC109). A Codex table is appended, never rewritten. stdio entries for a file target use
absolute paths and `--cwd`, since only Codex has a working-directory field; a module target
(`acme_tools.server:app`, an installed package) is passed by name with no `--cwd`, so it imports
from the interpreter's own site-packages wherever the client starts it. Claude Desktop takes a remote server as a
custom connector in its settings, not in the file. `--dry-run` writes nothing.

`webcortex mcp list | call | read | prompt` speak JSON-RPC from the command line, in-process or to
a running app with `--url`, and print the protocol's own result. `--url` names the endpoint
itself: an answer that redirects is an error (WC108) that names where it pointed, and nothing is
sent there, so the key or token goes only to the URL given.

## Testing

```python
from webcortex.testing import MCPTestClient

def test_search():
    with MCPTestClient(app, scopes=["notes:read"]) as mcp:       # or key="…", protocol="2025-06-18"
        assert "search_notes" in [t["name"] for t in mcp.list_tools()]
        res = mcp.call("search_notes", query="invoice")
        assert not res.is_error and isinstance(res.data, list)
        assert mcp.call("purge_notes", older_than_days=1).error_code == "WC309"
        assert mcp.read("notes://recent").text
        assert mcp.get_prompt("summarise_note", id="3").messages
        raw = mcp.rpc("tools/list", {})                          # the JSON-RPC result
```

The app is built once per `with` block, in this process, behind the real MCP handler: no port.
Actuators are refused unless `actuators=True`; agents run against `WEBCORTEX_FAKE_PROVIDER=1` or
a cassette (`mode="replay", cassette=...`).

## In-process surfaces

stdio, `webcortex mcp call` without `--url`, the agent CLI and the test client build the app in
their own process. That process has no control plane, so it is built **permanently halted**:
actuator tools are left out of its lists and refused (WC507), approvals cannot be granted there,
and rate limits and in-memory sessions last as long as the process. Whoever can run it already
holds the app's secrets and database: scopes, `--yes` and the gate are guard rails there, not a
boundary. The boundary is the served app.
