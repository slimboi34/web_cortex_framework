# Agent CLI

Every tool of a WebCortex app is also a command an AI agent can run from a shell. The same
declaration is an HTTP endpoint, an [MCP tool](mcp.md) and a CLI command.

```python
# api.py
app = WebCortex("notes")

@app.tool("search_notes", read_only=True, examples=[{"query": "invoice", "limit": 5}])
def search_notes(query: str, limit: int = 10) -> list[Note]:
    """Search note titles and bodies."""

def main() -> None:                    # pyproject: [project.scripts] notes = "api:main"
    raise SystemExit(app.cli())
```

```console
$ notes list
$ notes search_notes --query invoice --limit 5
$ echo '{"title": "a", "body": "b"}' | notes add_note --input -
$ notes delete_note --id 3 --dry-run
$ notes delete_note --id 3 --yes
$ notes librarian --input-text "tidy up duplicates" --yes
$ notes mcp serve --stdio
```

No code is needed to try it: `webcortex cli [target] <command> ...` is the same CLI for any app
(`webcortex cli api.py search_notes --query invoice`).

The conventions below are shared with Jongo's generated CLIs, so an agent can drive either with the
same expectations.

## Commands

| Command | |
|---|---|
| `list [--kind tools\|resources\|prompts]` | What this caller can use |
| `describe <tool>` | Description, flags, schemas, annotations, examples, whether `--yes` is needed, exit codes |
| `schema [<tool>]` | `{input, output}` JSON Schemas |
| `manifest` | Everything above as one JSON document (no secrets) |
| `call <tool> [flags]` | Always works, whatever the tool is called |
| `<tool> [flags]` | Shorthand when the name is not a reserved word |
| `resource list` · `resource read <uri>` | MCP resources |
| `prompt list` · `prompt get <name> [--arg value ...]` | MCP prompts |
| `mcp serve [--stdio \| --http ...]` | The app as an MCP server, stdio by default ([below](#mcp-serve-config-install-pin-verify)) |
| `mcp config \| install --client a,b` | Client entries, pinned and secret-free; `install --write` merges them into each client's file |
| `mcp pin [--write]` · `mcp verify` | The definitions digest in `tools.lock`; verify exits 8 (WC732) when a definition changed |
| `doctor` | Is the server ready: secrets (never a value), roots, programs, upstreams, strict mode, the audit log, the lock ([Diagnostics](diagnostics.md#webcortex-doctor)) |
| `agents-md [--write] [--file AGENTS.md]` | The AGENTS.md block for this CLI and MCP server |
| `--help` · `<tool> --help` · `--version` | |

Reserved words: `list`, `describe`, `schema`, `manifest`, `call`, `resource`, `prompt`, `mcp`,
`doctor`, `agents-md`, `help`, `version`. A tool with one of those names is reached with `call <name>`;
`webcortex check` says so.

## Arguments

- Flags come from the tool's input schema: `--name value` or `--name=value`; `_` and `-` are
  interchangeable. Booleans are `--flag` / `--no-flag`. Arrays repeat the flag or take one JSON
  array. Objects take JSON or `@file.json`. Integers and numbers are parsed strictly. An `enum` is
  checked.
- `--input '{...}'`, `--input @file.json` or `--input -` (stdin) gives the whole argument object;
  flags override its keys. **Stdin is read only for an explicit `-`.**
- Agents take `--input-text "..."` (their `input`) and `--session-id`.
- A tool argument named like one of the CLI's own flags (`url`, `key`, `scopes`, `input`, `json`,
  `text`, `raw`, `yes`, `dry_run`, `timeout`, ...) is `--arg-NAME`: `--arg-text "..."`.
  `webcortex check` warns about such names. (`--write`, `--file` and `--stdio` belong to
  `agents-md` and `mcp` only.)

Global flags: `--url`, `--key`, `--token-env VAR`, `--scopes a,b`, `--json`, `--text`
(`--output json|text`), `--raw`, `--dry-run`, `--yes`/`-y`, `--timeout`, `--progress`, `--quiet`.

## Output

- Not a terminal, or `--json`: exactly **one JSON document on one line** on stdout, success or
  failure. U+2028, U+2029 and U+0085 are escaped, so no line reader splits it.
  - `{"ok": true, "tool": "search_notes", "result": ..., "trace_id": "..."}`; `--raw` prints the
    result alone: a string as plain text, anything else as one line of JSON.
  - Every built-in (`list`, `describe`, `schema`, `manifest`, ...) answers in the same envelope:
    `{"ok": true, "result": {...}}`.
  - `{"ok": false, "error": {"code": "WC206", "message": "...", "hint": "..."}}`. An unhandled
    exception in the tool is `WC002` with the opaque message `internal error` and `"type"`, the
    exception's class (`KeyError`, `RuntimeError`), so an agent can tell a bug from a missing
    setting; the traceback is in the log, with credentials masked.
  - 2.11 adds optional success keys (shared contract 10.3): `"untrusted": true` when the result is
    content from outside the server's control (an `open_world` tool, a resource), `"truncated": true`
    when the tool opted in to truncation and it happened, `"audit_id"` when auditing is on; and
    optional error keys `"capability"` (`net`, `fs`, `proc`, `secret`, `limit`, `policy`) and
    `"retryable"`. An error from an `open_world` tool carries `"untrusted": true` too (its message
    can hold the outside content); `--text` prints an `[untrusted: ...]` line first, and `--raw`
    prints it on stderr. In process, a tool's writes to stdout (descriptor 1 included) go to
    stderr while it runs, so stdout holds the envelope and nothing else.
  - On a terminal, `--text` and `--raw` show ESC and other control characters in tool output as
    `\xNN`, so tool data cannot run escape sequences in your terminal.
  - Agents ignore keys they do not know.
- A terminal, or `--text`: readable text; errors on stderr.
- Progress (`--progress`) and notes go to stderr, never stdout. No prompts, colour or `getpass`
  unless stdin and stdout are a terminal. A closed pipe (`| head`) exits quietly.

## Exit codes

| code | meaning |
|---|---|
| 0 | success |
| 1 | the tool ran and failed: an error result, a 5xx, an upstream 5xx, a result, response or file over its cap (WC716, WC217, WC709) |
| 2 | usage or invalid arguments: unknown command or flag, bad JSON input, WC110, WC206, 400, 422 (also from an upstream) |
| 3 | not found: 404, a missing record or resource, an upstream 404, a file not under the root (WC720) |
| 4 | not authenticated or not permitted: 401, 403, a refused credential; a capability the server does not declare (WC700–WC711, WC719); an upstream 401/403 |
| 5 | confirmation required: a destructive command without `--yes`, off a terminal (WC322) |
| 6 | rate limited: 429 (WC401), an upstream 429, too many tool calls at once (WC717); `retry_after` in the error |
| 7 | unavailable: `--url` unreachable (WC108), timed out (408, 504), 503; an upstream unreachable or slow (WC210) |
| 8 | the app could not be loaded: WC101–WC107 (a required secret missing: WC106); secret-file permissions (WC714); serving or install refused (WC730, WC732, WC734) |
| 9 | human approval required: an approval gate (WC309), a run awaiting approval |
| 10 | halted, or an actuator not available here: 423 (WC502), WC507 |
| 130 | interrupted (SIGINT) |

The mapping is by code for those named, then by HTTP status. The table is `agentcli.EXIT_CODES`
and is in `manifest`.

## Destructive commands, `--yes` and `--dry-run`

A tool may destroy something unless it says otherwise: `destructive=False` or `read_only=True`
(see [the rules](mcp.md#destructive-tools)). Such a tool needs `--yes`. On a terminal the CLI
asks once; off one it refuses with `WC322`, exit 5, and a hint naming `--yes` and `--dry-run`.
`--yes` is a visible flag on purpose: an agent harness can match it in its permission rules.
Arguments are checked first (flags, required arguments, scopes, the gate), so bad arguments exit
2, 3 or 4, never 5.

`--yes` never approves anything. An approval-gated tool (`approval="required"`) is exit 9 with or
without it: it runs only when an agent calls it and a human approves the suspended run on the
served app.

`--dry-run` resolves the tool, checks scopes, the approval gate, the emergency stop and required
arguments, and never calls the handler:

```json
{"ok": true, "dry_run": true, "command": "delete_note", "arguments": {"id": 3},
 "destructive": true, "would_run": true, "method": "DELETE", "path": "/notes/3"}
```

It exits 0 when the call would run, otherwise with the status the real call would give, and the
`refusal` (`{code, message, hint}`) says why.

## In-process or `--url`

By default the app runs **in this process**: no server is needed.

- Identity: `WEBCORTEX_API_KEY` / `WEBCORTEX_TOKEN` (or `--key`, `--token-env VAR`) through the
  app's own authenticator; a refused credential is exit 4, never an anonymous fallback. Else
  `--scopes a,b`, a grant by whoever runs the command. Else anonymous: with auth configured, only
  tools anyone may call are visible, and a note on stderr says so.
- What it cannot do: actuators are refused (exit 10, WC507), approvals cannot be granted, and rate
  limits and in-memory sessions last one invocation.
- Whoever can run this command already holds the app's secrets and database: scopes, `--yes` and
  the gate are guard rails here, not a boundary ([SECURITY.md](https://github.com/slimboi34/web_cortex_framework/blob/main/SECURITY.md)).

`--url URL` (or `WEBCORTEX_URL`) talks to the running app over MCP instead: the app's base URL or
its MCP endpoint. The server enforces everything; `list` and `--help` show exactly what that
credential can call. Same flags, same output, same exit codes: a test runs one script both ways.
A redirect is never followed: the key or token goes only to the URL given, and an answer that
redirects is WC108, exit 7, naming the origin it pointed at. Proxy variables (`HTTP_PROXY` and the
rest) are ignored; a key or token is not sent over plain `http://` to another machine unless you
pass `--insecure-http` (or set `WEBCORTEX_INSECURE_HTTP=1`); messages name the URL without its
password or query; and an answer over 64 MiB is WC217 rather than read.

## `mcp serve`, `config`, `install`, `pin`, `verify`

Every generated CLI (`app.cli()`, a `ToolServer`'s `main`, `webcortex cli TARGET`) has the
standalone server's commands of the shared contract (10.2). Flags only tighten what the code
declares; an unknown flag is WC110, never ignored.

```console
$ acme mcp serve                                        # stdio: what an MCP client launches
$ acme mcp serve --http --port 8765 --token-env ACME_MCP_TOKEN
$ acme mcp serve --read-only --tools list_issues,get_issue --audit-log -
$ acme mcp install --client claude-code,cursor,vscode --write
$ acme mcp pin --write && acme mcp verify
```

| `mcp serve` flag | |
|---|---|
| `--stdio` (default) | JSON-RPC on stdin/stdout; refusals to start go to stderr with the exit status |
| `--http [--host 127.0.0.1] [--port N]` | MCP only (no tool routes, no control plane) with the Host check; needs `--token-env VAR` (clients send `Authorization: Bearer <token>`; `x-api-key` works too) or the app's own authentication; `--no-token` is accepted on a loopback bind only, with a warning. A non-loopback bind without a token, or no token and no `--no-token`, is WC730, exit 8 |
| `--read-only` · `--tools a,b` | Offer only read-only tools, or only these; the others are unknown on every surface |
| `--scopes a,b` | stdio: scopes granted to this process when no key is set. `--http`: the most any caller may hold (the token's principal, the app's own keys and tokens), and with `--no-token` what the anonymous caller is granted |
| `--audit-log PATH\|-` | The JSONL audit log ([MCP](mcp.md#the-audit-log)) |
| `--env-file PATH` | `KEY=VALUE` lines loaded before serving (a set variable wins); refused unless only its owner can read it (WC714, exit 8). Declared secrets are read again after it loads |
| `--expect-digest sha256:HEX` | Refuse to start (WC732, exit 8) if the tool definitions changed |

A required `app.secret(...)` that is missing or unusable refuses to start: WC106, exit 8.

`mcp config` prints, `mcp install` writes (with `--write` or `--yes`; `--dry-run` shows the
change; asked on a terminal). `--client` takes `claude-code`, `claude-desktop`, `cursor`, `codex`,
`vscode`, `gemini`, `windsurf`, `goose`, `agent-sdk`, `json`; `--launcher uvx|pipx|path|python`
(default `uvx` for a published package: `uvx --from acme-tools==1.2.0 acme mcp serve`; an
unpublished or editable one cannot be pinned, gets the console script's path and a WC733 warning);
`--scope project|user`; `--transport http --url URL --token-env VAR`; `--name`; `--lock tools.lock`
(adds `--expect-digest`); `--env-file` (Claude Desktop, which expands nothing). Entries name each
required secret in the client's own syntax (`${VAR}`, `${env:VAR}`, `${input:VAR}`, `env_vars`) and
never hold a value; writes merge, keep a `.bak`, are idempotent, refuse to replace a different entry
without `--force` (WC109), never write inside site-packages (WC734), refuse symbolic links, and keep
user-level files 0600. The emitters are shared with Jongo (`guard/_install.py`).

`mcp pin` writes `tools.lock`: the agent-defs-v1 digest of the tool, resource and prompt
definitions (a hash per item), the same algorithm as Jongo's. `mcp verify` names what changed.
The same digest is in `manifest` as `"definitions": {"sha256": ..., "algorithm": "agent-defs-v1"}`.

## AGENTS.md

`<prog> agents-md` (or `webcortex agents-md [target]`) prints a block between
`<!-- webcortex:agent-surfaces:start -->` and `<!-- webcortex:agent-surfaces:end -->`: how to
start the MCP server over stdio and HTTP, each command with an example, the output and exit-code
contract, which commands need `--yes`, which are gated, and what in-process mode cannot do.
`--write` replaces only that block in `AGENTS.md` (or appends it) and leaves the rest of the
file alone; running it again changes nothing. It never contains a key.
