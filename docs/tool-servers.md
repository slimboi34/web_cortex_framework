# Tool servers: MCP servers and CLIs for other systems

A tool server is a small package that wraps something else (an HTTP API, a directory, a local
program) and is its own command. There is no web app. Any MCP harness starts it, and an agent
without MCP runs the same tools from a shell:

```console
$ uvx --from acme-tools==1.2.0 acme mcp serve          # what an MCP client launches (stdio)
$ acme get_issue --issue-id 7                          # the same tool from a shell
$ acme mcp install --client claude-code --write        # a pinned, secret-free entry
$ acme doctor
```

The framework, not the developer, supplies the parts that are easy to get wrong: the outbound HTTP
client, path handling, subprocesses, secrets, limits, the audit log and the transport defaults.
Every helper refuses what was not declared, every capability is declared in code and published in
the manifest, and `webcortex check` flags the common ways around the helpers (not every one: it
reads source, it does not prove anything). What is enforced, and what is not, is listed under
[Strict mode](#strict-mode-a-tripwire-not-a-sandbox) and [What is not protected](#what-is-not-protected).

```console
$ webcortex new acme -t tool-server
```

## The server

```python
# src/acme_tools/server.py
from typing import TypedDict
from webcortex import ToolServer

app = ToolServer("acme", instructions="Acme tracker tools.")
token = app.secret("ACME_API_TOKEN")
acme = app.upstream("acme", "https://api.acme.com/v1", bearer=token)
data = app.files("data", "~/acme-data")


class Issue(TypedDict):
    id: int
    title: str
    state: str


app.proxy("GET", "/issues", upstream="acme", tool=True, tool_name="list_issues", read_only=True,
          open_world=True)                               # no handler: Rust makes the call


@app.tool(read_only=True, open_world=True)
def get_issue(issue_id: int) -> Issue:
    """One issue by id."""
    return acme.get("/issues/{id}", id=issue_id).json()


@app.tool(read_only=True)
def read_note(name: str) -> str:
    """Read a note from the data folder."""
    return data.read_text(name)


main = app.main                                          # [project.scripts] acme = "acme_tools.server:main"
```

Nothing in that file can read outside `~/acme-data`, reach a host other than `api.acme.com`, run
a program, print the token, run for ever or return 100 MB, and `acme manifest` says so.

`ToolServer(name, *, version=None, description="", instructions=None, package=None,
request_timeout=60, tool_max_output=1_048_576, tool_max_concurrent=8, audit=None,
allowed_hosts=None)` is a `WebCortex` app with the tool-server defaults: the version is the owning
distribution's (`"0+local"` when it is not installed), the built-in `webcortex_*` tools are off,
strict mode is on, over HTTP it serves only MCP and always checks `Host`, and an upstream that
needs `allow_http` or `allow_private` without saying so is a declaration error.

## Proxy tools and handler tools

A **proxy tool** (`app.proxy(..., tool=True)`) has no code: Rust calls the upstream, injects its
credentials, never follows a redirect, caps the response, and sends each `{name}` of the path as
one encoded segment (`list_issues`, or `get_issue --id 7` for `/issues/{id}`); `.` and `..` are
refused, raw or percent-encoded. It takes the arguments it declares and nothing else: any other is
WC206, never an upstream query parameter (declare query parameters with `input_schema=`). On a
tool server each upstream resolves through a resolver that refuses loopback, private, reserved
and metadata addresses unless the upstream says `allow_private=True` (WC702; metadata and reserved
never).

A **handler tool** is a Python function that calls the declared helpers. Use one when the tool
shapes the answer, combines calls or reads files.

## Capabilities

| Declaration | The helper | Refuses |
|---|---|---|
| `app.upstream(name, base_url, bearer=, redirects=0, allow_private=False, allow_http=False, ca_file=None)` | `acme.get/post/put/patch/delete("/path/{id}", id=..., params=, json=)` | any other origin (WC701); private, loopback, link-local or metadata addresses, after resolution, every answer checked (WC702); redirects unless `redirects=N`, and credentials never cross an origin change (WC703); responses over the smaller of `max_response_bytes` and the tool's `max_output` (WC217); non-2xx answers become WC706 with the status mapped (401/403 exit 4, 404 exit 3, 429 exit 6) |
| `app.files(name, path, write=False, max_bytes=1 MiB, symlinks=False, create=False)` | `data.read_text(name)`, `read_bytes`, `write_text`, `write_bytes`, `list`, `exists`, `open`, `resolve` | `..`, absolute paths, drives, streams, `~` and reserved names (WC707); symbolic links unless `symlinks=True` (and then only links that stay inside), FIFOs, devices and other mounts (WC708); files over `max_bytes` (WC709); any write without `write=True` (WC710). On POSIX each component is opened with `O_NOFOLLOW` relative to the one before, so a link swapped in after a check cannot redirect the read |
| `app.program(name, path=None)` | `git.run("log", "-n", "5")` | anything but a list of arguments: there is no shell (WC711); an undeclared program; it runs with a rebuilt environment, its process group killed at the timeout or past `max_output` (WC712) |
| `app.secret(NAME, required=True, min_length=8)` | `token.reveal()` | a missing, short or placeholder value (WC106, exit 8); it never prints, cannot be pickled, and its value (and its URL-encoded, hex, JSON-escaped and base64 forms, base64 at any offset as in a Basic credential) is scrubbed from every result, error, resource (binary ones too) and, standalone, from what tool code writes to stderr or logs; a value reloaded later (`token.reload()`, a rotated `NAME_FILE`) is scrubbed from then on. Not covered: transformed copies (reversed, split across fields) and the writes listed under [Not redacted](#not-redacted) |
| `app.capabilities(strict=True)` | the tripwire | see below |

Declarations are made at module level; one made inside a tool call is WC700. A refusal says what
to declare, in one line (`declare the API with app.upstream(...)`), and carries `capability`
(`net`, `fs`, `proc`, `secret`, `limit`, `policy`) and `retryable` in the error.

The manifest (`acme manifest`) publishes the declaration (names, never a value):

```json
"capabilities": {"enforce": "strict",
                 "net": [{"origin": "https://api.acme.com", "allow_private": false}],
                 "fs": [{"name": "data", "path": "~/acme-data", "write": false}],
                 "programs": [],
                 "secrets": [{"name": "ACME_API_TOKEN", "required": true}]}
```

### Strict mode: a tripwire, not a sandbox

Python cannot sandbox itself. Strict mode adds a PEP 578 audit hook (and wraps a few functions that
raise no audit event) that, during a tool call and outside the guard's own helpers, refuses
(WC719):

- a connection or UDP send to an address no declared origin covers (checked after name
  resolution, so a vendor SDK and a rebinding name are caught), a lookup of an undeclared host,
  every reverse lookup, and a listening socket on anything but loopback;
- starting any program but a declared one (`subprocess`, `os.system`/`exec`/`spawn`/`fork`,
  `multiprocessing`, a raw `fork_exec`);
- a write, creation, rename, removal, mode change or FIFO outside the write roots and the temp
  directory captured when strict mode starts, judged on the real path (a `dir_fd`-relative path
  against that directory's real path), and `os.chdir`;
- `sqlite3.connect` to a file outside the write roots, and `ATTACH` of one;
- loading a native library.

Threads the call starts (`threading.Thread`, a `ThreadPoolExecutor`, asyncio's executor) and the
steps of a generator tool carry the call's scope; a thread may start inside a call only through
`threading.Thread.start`, a fresh import of a module whose functions are wrapped (`posix`,
`_posixsubprocess`, `_sqlite3`, ...) is refused, and a bytecode cache written in a call must hold
what its source compiles to. A refusal the tool catches and swallows still fails the call.
Outside a tool call the hook costs one ContextVar read.

What it does **not** stop:
- reading (strict mode does not limit reads; `app.files` does);
- C code that acts without an audit event (a C extension, `ctypes` after loading, writes to a
  descriptor opened before the call, a raw `os.write(1, ...)`);
- functions captured before strict mode started (`os.open` or `posix.open` kept in a variable,
  then used with `dir_fd`; `posix.mkfifo` likewise);
- work handed to a thread or pool started before the call;
- a sqlite connection's own `set_authorizer`, which replaces the ATTACH check;
- listening on loopback, which is allowed;
- whatever a permitted child process does;
- anything the model is talked into doing with the capabilities the server does declare. For isolation, run the server in a container or under
your platform's sandbox (a dedicated user, `sandbox-exec`, Landlock, a seccomp profile) with only
the network and files it declares. The Rust proxy client does not pass through Python audit
hooks; it is vetted by its own resolver.

## Limits

| Limit | Default | Set with | Over it |
|---|---|---|---|
| A tool call's time | `request_timeout` (60 s on a ToolServer) | `timeout=` per tool | WC203, "it may still be running": the guard's upstream calls and programs stop at the same deadline, but Python code cannot be stopped, so the body keeps its slot until it returns; `retryable` only for a read-only or idempotent tool; the audit log records `timeout_still_running`, then `finished_after_timeout` |
| A result's (or prompt's, or resource's) size as sent | 1 MiB | `tool_max_output=`, `max_output=` per tool | WC716 ("page it or narrow the query"), or cut with `on_overflow="truncate"` (a string or a list) and marked `truncated`. Measured on the bytes that go out: the text block JSON-escaped plus the structured copy (a result is sent twice), so a result of more than about half the cap does not fit |
| Tool calls, resource reads and prompts at once | 8 | `tool_max_concurrent=` | WC717, `retryable`, `retry_after: 1`; bodies past their timeout count until they return |
| Every slot held by bodies past their timeout | 60 s (served standalone) | `ToolServer(stuck_grace=)`, `None` for never | health answers 503, then the server exits with status 7 and one stderr line, so the client restarts it |
| A file read | 1 MiB | `max_bytes=` on `app.files` | WC709 |
| An upstream response | the smaller of `max_response_bytes` and the tool's `max_output` | `app.upstream(max_response_bytes=)` | WC217 |
| A stdio line | 32 MiB | | a JSON-RPC parse error, and the server keeps reading |

## Untrusted results

Results of an `open_world` tool, and every resource, are content from outside the server's
control: an issue body can say "ignore all previous instructions". They carry
`_meta["webcortex/untrusted"] = true` and a top-level `"untrusted": true` beside `structuredContent`
over MCP, and `"untrusted": true` in the CLI envelope, errors included;
`untrusted="wrap"` also fences the text block with a nonce fresh per call. Every result, resource,
prompt and error loses the characters a reader cannot see but a model reads (the Unicode tag block,
bidi controls, zero-width characters, C0/C1 controls), before secrets are looked for, so a secret
interleaved with zero-width spaces is found whole. A result Python cannot encode as strict JSON (a
NaN, a lone surrogate) is read leniently and cleaned like any other. The marker is advice to the model, not a
control: no framework can stop a model obeying text. What limits a steered model is what the
capabilities let a tool reach.

## The audit log

`ToolServer(audit="audit.jsonl")`, `acme mcp serve --audit-log PATH` (or `-` for stderr), or
`WEBCORTEX_AUDIT_LOG`: one JSON line per tool call, resource read and prompt get, in the shape
shared with Jongo (`"audit": 1`): surface, principal, target, argument digest and keys, outcome,
code, capability, duration and output size. Argument values are written only for a tool declared
`audit_args="redacted"`, cleaned like a result. Never a secret, never a result body. The file is
created 0600 and appended to. See [MCP server](mcp.md#the-audit-log).

Not yet recorded: the requests a tool makes through an `app.upstream(...)` handle (the record's
optional `upstream` list in the shared shape). The record says which tool ran, with which
arguments' digest, and how it ended; what it fetched is in the upstream's own logs. Written to
`-`, the log shares stderr's writer and drops records under a flood (counted); a file keeps them
all.

## Serving

```console
$ acme mcp serve                                         # stdio (the default)
$ acme mcp serve --http --port 8765 --token-env ACME_MCP_TOKEN
$ acme mcp serve --read-only --tools list_issues,get_issue
$ acme mcp serve --env-file ~/.config/acme/acme.env      # must be chmod 600
```

Over stdio, stdout is the protocol: descriptor 1 points at stderr before the app runs, so a
`print()` or a C extension cannot corrupt it, and a refusal to start goes to stderr with exit 8.
Over HTTP the server serves only the MCP endpoint (and health): no tool routes, no control plane.
It needs a token (`--token-env VAR`; clients send `Authorization: Bearer <token>`) or `--no-token`
on a loopback bind; a non-loopback bind without a token is WC730, exit 8. On a loopback bind the
`Host` header must name this machine (WC731): a page that rebinds its own name to 127.0.0.1 is
refused, and so is a cross-origin browser request, with or without the token. `--host` takes
`127.0.0.1`, `::1`, `[::1]` or `localhost` for a loopback bind. The same rule holds however the
server is started (`mcp serve --http`, `webcortex run`, `app.run()`, `WEBCORTEX_HOST`): a tool
server bound beyond this machine without a token or the app's own keys refuses to start (WC730).
A tool server accepts at most 64 connections at once (`ToolServer(max_connections=...)`) and at
most 8 from one peer address, loopback included (`max_connections_per_peer=`), closes a refused
one at once, and gives a connection 5 seconds to send its headers; its unauthenticated
`/_webcortex/health` answers `{"ok": true}` and nothing else.

What the built-in server withstands:
- Connections that never authenticate. Each peer holds at most 8 (32 for loopback, which every
  local client shares), and each connection gets 5 seconds from its accept to present a
  credential.
- Exhausted places. The oldest unauthenticated connection is evicted for a new one, sparing
  connections younger than half a second so a client that sends at once can authenticate first.
  Authenticated connections are never evicted.
- Header and body floods (bounded, and the body is read only after authentication), request
  smuggling, and refused-request log lines (budgeted, never blocking).

Measured against one address shared with the attacker (`127.0.0.1`), with a token required:
- **Keep-alive client:** 100% of calls succeed against idle sockets and against a non-stop flood
  of new connections.
- **Client opening a new connection per call:** 100% against eight idle sockets, but about a third
  against a non-stop flood, and 40% against bursts timed to its own connects. Until a connection
  authenticates, nothing tells the client and the attacker apart on one address.

What it does not withstand:
- an unauthenticated flood from the client's own address, against clients that open a
  connection per call;
- many peers at once (64 addresses take every place);
- volumetric traffic.

So:
- For a local harness, use stdio (`acme mcp serve`, what MCP clients launch). There is no socket
  to flood.
- Over HTTP on loopback, keep connections alive.
- For anything beyond this machine, put a reverse proxy in front (Caddy, nginx) that terminates
  TLS and limits connections and rates per client, and bind the tool server to loopback behind it.

With `--no-token` there is no credential to tell clients and attackers apart: any local process
can already call every tool, so a local denial of service is in scope only in token mode. A
loopback peer's 32 places keep a few busy local clients from crowding each other out. All flags:
[Agent CLI](agent-cli.md#mcp-serve-config-install-pin-verify).

Log output never holds up a request. Lines go to a writer thread through a bounded queue; when
the output is a pipe nobody reads, lines are dropped and counted (`dropped N log lines`) instead
of stopping the server. Lines a caller without a credential can cause (a refused Host or origin,
a failed credential, a rate limit, any error answered to an unauthenticated caller, an unhandled
handler exception over stdio) have a budget per kind: 20 at once, then one a second, with what
was held back reported on the next line (`suppressed=N`) and every 5 seconds (`suppressed N
similar log lines (host)`). Before this, a few hundred refused requests could stop a server whose
output nobody read (found by the raw-socket fuzz). Point stderr at a file or a log collector if you
need every line: an audit log written to `-` (stderr) drops records the same way; a file path
keeps them all.

## Installing in each harness

`acme mcp install --client NAME[,NAME] --write` (or `mcp config` to print):

| Client | Where | Secrets |
|---|---|---|
| `claude-code` | `.mcp.json` (project); user scope: the printed `claude mcp add` line | `${ACME_API_TOKEN}` |
| `claude-desktop` | `claude_desktop_config.json` (user) | none expanded: the entry passes `--env-file`, and the notes say which file to create (0600) |
| `cursor` | `.cursor/mcp.json` or `~/.cursor/mcp.json` | `${env:ACME_API_TOKEN}` |
| `codex` | `~/.codex/config.toml` | `env_vars = ["ACME_API_TOKEN"]` |
| `vscode` | `.vscode/mcp.json` | `${input:ACME_API_TOKEN}` with a password prompt |
| `gemini` | `.gemini/settings.json` or `~/.gemini/settings.json` | `${ACME_API_TOKEN}` |
| `windsurf`, `goose`, `agent-sdk`, `json` | printed, with where it goes | each client's own reference syntax |

The launcher is pinned when the command belongs to a published distribution:
`uvx --from acme-tools==1.2.0 acme mcp serve` (or `--launcher pipx`); a local or editable install
cannot be pinned, so the entry runs the console script by path and a WC733 warning says so. Writes
merge, keep a `.bak`, are idempotent, refuse to replace a different entry without `--force`
(WC109), never land inside site-packages (WC734), refuse symbolic links and keep user files 0600.
The emitters are shared with Jongo.

## Pin and lock

`acme mcp pin --write` writes `tools.lock`: the agent-defs-v1 digest of every tool, resource and
prompt definition (name, title, description, schemas, annotations), the same algorithm as Jongo's.
Review it in pull requests: a changed description is a changed hash. `acme mcp verify` exits 8
(WC732) and names what changed; `mcp install --lock tools.lock` adds `--expect-digest` to the
entry, so a new version whose definitions changed refuses to start until it is installed again.
`webcortex check` warns when the lock is missing or stale (WC750).

## Check and doctor

`webcortex check src/acme_tools/server.py` lints the files that hold the tools (WC740-WC753,
[CLI](cli.md#webcortex-check)): a shell, SQL built from strings, `eval`/`pickle`, stdout in a tool
module or the caller's token read in a tool fail the check; network or file use around the
helpers, a secret from `os.environ`, instruction-like descriptions, a read-only tool that writes,
`open_world` that does not match, an unpinned framework dependency and a stale lock warn. The lint
is a best-effort aid, not a proof: it reads source, follows helpers and aliases it can see, and says
so in its output; code it can't follow (dynamic imports, `getattr` with computed names) passes it.
`acme doctor` checks the running conditions: each secret (never its value), root, program,
upstream, strict mode, the audit log's permissions, the lock and the pin.

## Testing

```python
from webcortex.testing import FakeUpstream, MCPTestClient
from acme_tools import server

def test_get_issue(monkeypatch):
    monkeypatch.setenv("ACME_API_TOKEN", "test-token-0123456789")
    server.token.reload()
    with FakeUpstream({"GET /v1/issues/7": {"id": 7, "title": "x", "state": "open"}}) as fake:
        monkeypatch.setattr(server, "acme", server.acme.replace(fake.url + "/v1", allow_private=True,
                                                                allow_http=True))
        with MCPTestClient(server.app) as mcp:
            assert mcp.call("get_issue", issue_id=7).data["id"] == 7
        assert fake.requests[-1]["headers"]["authorization"] == "Bearer test-token-0123456789"
```

`Upstream.replace` is refused outside pytest unless `WEBCORTEX_TESTING=1`.

## Publishing

The starter's `.github/workflows/publish.yml` runs the tests, `webcortex check` and `mcp verify`;
builds with a pinned `uv build` in a job of its own; and publishes with PyPI trusted publishing (no
token in the repository) from a third job, the only one that may request the OIDC token
(`id-token: write`) and which runs no build tooling. Every action is pinned by commit SHA. Pin the framework (`web-cortex-framework>=2.11,<2.12`) so a new release, with
new refusals or defaults, does not install itself under your users.

## Threats and the control for each

| Threat | Control |
|---|---|
| Prompt injection through results | untrusted marking and invisible-character removal; capabilities bound what an obeying model can reach |
| A tool wider than its purpose | declared origins, roots and programs; the helpers refuse; strict mode; `--read-only`, `--tools` |
| Secrets reaching the model, logs or configs | `app.secret`, value scrubbing on every surface and in logs, names only in manifests and install entries, `--env-file` 0600 |
| SSRF: private ranges, metadata, redirects, rebinding | address classes after resolution, every answer checked, connection to the vetted address, no redirects, credentials dropped on an origin change |
| Path traversal, links, special files | relative names, component-by-component `O_NOFOLLOW` opens, regular files only |
| Command injection | an argument list, never a shell; `after_options` for user values |
| Browser drive-by and DNS rebinding | MCP only over HTTP, a token, the Host check, the Origin check |
| A changed tool definition (rug pull) | `tools.lock`, `mcp verify`, `--expect-digest` in pinned install entries |
| Destructive actions without consent | `destructive=True`, `--yes` on the CLI, annotations over MCP, approval gates |
| Resource exhaustion | time, output, concurrency and size caps |
| No record of what an agent did | the audit log |

## Not redacted

Standalone, what tool code writes with `print()`, `sys.stdout`, `sys.stderr`, `sys.__stdout__`,
`sys.__stderr__` and `logging` (`extra=` fields included) passes the redactor a line at a time; a
partial line is held until its newline (or `\r`, so a progress bar updates), 8 KiB or exit, even
across `flush()`, so a secret written in pieces is masked whole.
Results, errors, resources and prompts are cleaned in the runtime. These are **not** redacted:

- `os.write(1, ...)` and `os.write(2, ...)`: raw writes to the descriptors (over stdio and in the
  CLI, descriptor 1 points at stderr while a tool runs, so they can't reach the protocol or the
  envelope, but they are not scrubbed);
- `sys.stdout.buffer` and `sys.stderr.buffer`, the byte streams under the text streams;
- a duplicate of descriptor 1 or 2 (`os.fdopen(1, "w")`, `os.dup(2)`), or a file opened on
  `/dev/stdout` or `/dev/stderr`;
- C extensions and `ctypes` writing to a descriptor themselves;
- child processes: a declared program's captured output is returned to the tool, and is cleaned
  only if the tool returns it as a result; anything a child writes straight to an inherited
  descriptor is not;
- transformed copies of a secret (reversed, upper-cased, split across fields or messages);
- a stream a module captured at import (`ERR = sys.stderr` at the top of the tool module): the
  module is imported before the redacting streams are installed, so the object it holds is the
  raw one;
- a secret that straddles the 8 KiB point of one line with no newline: the hold writes the first
  8 KiB on its own;
- a held partial line when the process is killed by a signal before exit (SIGTERM over stdio
  kills the process without running atexit; over HTTP, SIGTERM is a graceful shutdown and the
  held text is written).

## What is not protected

A malicious dependency (it runs with the server's authority), `ctypes` and native code, a model
obeying text it was shown, the operating system user the server runs as (it already holds the
secrets), and on Windows the file checks are lexical with a real-path check before and after the
open, which narrows but does not close a race. Under a flood, log lines are budgeted and may be
dropped (counted and reported, never waited for), so the log is not a complete record of refused
requests. Run anything you do not trust in a container or a sandbox.
