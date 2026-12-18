"""`<prog> mcp serve | config | install | pin | verify`: a tool server's own MCP commands (2.11).

The generated CLI of every app (``app.cli()``, ``ToolServer.main``, ``webcortex cli TARGET``)
reserves ``mcp``; this module does the work, so the console script of a package is all a user
needs::

    acme mcp serve                                        # stdio (what an MCP client launches)
    acme mcp serve --http --port 8765 --token-env ACME_MCP_TOKEN
    acme mcp install --client claude-code,vscode --write  # pinned, secret-free entries
    acme mcp pin --write                                  # tools.lock: the definitions digest

Flags only tighten (principle P1): ``--read-only`` and ``--tools`` offer fewer tools,
``--expect-digest`` refuses changed definitions, ``--env-file`` must be private. Nothing here
loosens what the code declares.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shlex
import stat
import sys
import sysconfig
from pathlib import Path
from typing import Any

#: The flags each subcommand takes: True takes a value, False is a switch.
SPECS: dict[str, dict[str, bool]] = {
    "serve": {"--stdio": False, "--http": False, "--host": True, "--port": True, "--token-env": True,
              "--no-token": False, "--read-only": False, "--tools": True, "--scopes": True, "--audit-log": True,
              "--env-file": True, "--expect-digest": True, "--workers": True},
    "config": {"--client": True, "--launcher": True, "--scope": True, "--transport": True, "--url": True,
               "--token-env": True, "--name": True, "--lock": True, "--env-file": True},
    "install": {"--client": True, "--launcher": True, "--scope": True, "--transport": True, "--url": True,
                "--token-env": True, "--name": True, "--lock": True, "--env-file": True, "--write": False,
                "--yes": False, "-y": False, "--dry-run": False, "--force": False},
    "pin": {"--write": False, "--file": True},
    "verify": {"--file": True},
}
COMMON = {"--json": False, "--text": False, "--quiet": False, "--help": False, "-h": False, "--output": True}


class Failure(Exception):
    """A refusal: ``code`` (WC...), message, hint; the CLI turns it into the error envelope."""

    def __init__(self, code: str, message: str, hint: str | None = None, exit: int | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.hint, self.exit = code, message, hint, exit


def parse(sub: str, words: list[str]) -> dict:
    """``words`` (what follows ``mcp <sub>``) as ``{flag-name: value or True}``; an unknown flag
    or a stray word is WC110."""
    spec = {**SPECS[sub], **COMMON}
    out: dict = {}
    i = 0
    while i < len(words):
        word = words[i]
        name, eq, value = word.partition("=")
        if name not in spec:
            near = [f for f in SPECS[sub] if f.startswith(name[:4])] if name.startswith("-") else []
            raise Failure("WC110", f"mcp {sub} has no {'flag' if word.startswith('-') else 'argument'} {word!r}",
                          (f"Did you mean {near[0]}? " if near else "") + f"mcp {sub} takes "
                          + " ".join(sorted(SPECS[sub])))
        if spec[name]:
            if not eq:
                if i + 1 >= len(words):
                    raise Failure("WC110", f"{name} needs a value")
                i += 1
                value = words[i]
            out[name.lstrip("-")] = value
        else:
            if eq:
                raise Failure("WC110", f"{name} takes no value")
            out[{"-y": "yes", "-h": "help"}.get(name, name.lstrip("-"))] = True
        i += 1
    return out


# ------------------------------------------------------------------------------- env file --


def load_env_file(path: str) -> list[str]:
    """Load ``KEY=VALUE`` lines into the environment (a variable already set wins) and return
    the names loaded. Refused (WC714) unless the file is a regular file only its owner can read."""
    try:
        info = os.stat(path)
    except OSError as e:
        raise Failure("WC107", f"--env-file {path}: {e.strerror}", exit=8) from None
    if not stat.S_ISREG(info.st_mode):
        raise Failure("WC714", f"--env-file {path} is not a regular file", exit=8)
    if os.name != "nt" and info.st_mode & 0o077:
        raise Failure("WC714", f"--env-file {path} is readable by group or others "
                               f"(mode {stat.S_IMODE(info.st_mode):o})", f"chmod 600 {shlex.quote(path)}", exit=8)
    loaded = []
    with open(path, encoding="utf-8") as fh:
        for number, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, eq, value = line.partition("=")
            key = key.strip()
            if not eq or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise Failure("WC110", f"--env-file {path}: line {number} is not KEY=VALUE", exit=8)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded


def reload_secrets(app: Any) -> None:
    """Read every declared secret again (after an env file was loaded)."""
    for secret in app._policy.secrets.values():
        secret.reload()


def missing_secrets(app: Any) -> list[tuple[str, str]]:
    """``(NAME, problem)`` for each required secret that is missing or unusable."""
    return [(s.name, s.problem()) for s in app._policy.secrets.values() if s.required and s.problem()]


# ------------------------------------------------------------------------------- offering --


def offer(app: Any, *, read_only: bool, tools: str | None) -> list[str]:
    """Offer only some tools on every surface: ``--read-only`` keeps read-only tools, ``--tools
    a,b`` the named ones. Others stop being tools (their routes are not served on a tool
    server). Returns the names still offered."""
    wanted = None
    if tools is not None:
        wanted = {t.strip() for t in tools.split(",") if t.strip()}
        known = {r["tool"].get("name") or "" for r in app._routes if r["tool"].get("expose")}
        from .contextpack import _derive_tool_name

        known |= {_derive_tool_name(r["method"], r["path"]) for r in app._routes if r["tool"].get("expose")}
        unknown = sorted(wanted - known)
        if unknown:
            raise Failure("WC110", f"--tools names no tool called {', '.join(unknown)}", exit=2)
    offered = []
    from .contextpack import _derive_tool_name

    for route in app._routes:
        tool = route["tool"]
        if not tool.get("expose"):
            continue
        name = tool.get("name") or _derive_tool_name(route["method"], route["path"])
        if (read_only and not tool.get("read_only")) or (wanted is not None and name not in wanted):
            tool["expose"] = False
        else:
            offered.append(name)
    return offered


# --------------------------------------------------------------------------------- serving --


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def prepare_http(app: Any, opts: dict, offered: list[str]) -> tuple[str, int]:
    """Check and configure ``mcp serve --http``: ``(host, port)``. A non-loopback bind needs a
    token (``--token-env`` or the app's own authentication); so does a loopback one unless
    ``--no-token`` (WC730). The endpoint serves MCP only, with the Host check."""
    host = opts.get("host") or "127.0.0.1"
    try:
        port = int(opts.get("port") or app.port)
    except ValueError:
        raise Failure("WC110", "--port is a number", exit=2) from None
    loopback = _loopback(host)
    own_auth = bool(app._auth.get("api_keys") or app._auth.get("jwt"))
    token_env = opts.get("token-env")
    if opts.get("no-token") and token_env:
        raise Failure("WC110", "--no-token and --token-env contradict each other", exit=2)
    if opts.get("no-token") and not loopback:
        raise Failure("WC730", f"--no-token is for a loopback bind only, not {host}",
                      "Serve beyond this machine only with --token-env VAR.", exit=8)
    if token_env:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", token_env):
            raise Failure("WC110", "--token-env names an UPPER_CASE environment variable", exit=2)
        value = os.environ.get(token_env, "")
        if len(value.strip()) < 16:
            raise Failure("WC106", f"--token-env {token_env} is not set (or shorter than 16 characters)",
                          f"Set {token_env} to a long random value (`webcortex keygen`), or put it in --env-file.",
                          exit=8)
        scopes = {"webcortex:mcp"}
        for route in app._routes:
            if route["tool"].get("expose"):
                scopes.update(route.get("scopes") or [])
                scopes.update(route["tool"].get("scopes") or [])
        app.api_key(token_env, id="mcp-client", scopes=sorted(scopes))
        app._auth["bearer_api_keys"] = True
        # The token is a secret like any other: scrubbed from every result.
        from .guard import AppSecret

        app._policy.secrets.setdefault(token_env, AppSecret(token_env, required=True, min_length=16))
    elif not own_auth and not opts.get("no-token"):
        raise Failure("WC730", f"mcp serve --http on {host} needs a token",
                      "Pass --token-env VAR (clients send 'Authorization: Bearer <token>'), or --no-token on a "
                      "loopback bind to rely on the Host and Origin checks alone.", exit=8)
    if opts.get("scopes"):
        # --scopes is the most any caller may hold, over HTTP as over stdio: the token's
        # principal, the app's own keys and tokens, and (with --no-token) the anonymous caller,
        # who is granted exactly these (review round 1, D4: --scopes was ignored over HTTP).
        cap = sorted({s.strip() for s in str(opts["scopes"]).split(",") if s.strip()})
        app._auth["scope_cap"] = cap
        if opts.get("no-token"):
            app._auth["anonymous_scopes"] = sorted(set(app._auth.get("anonymous_scopes") or []) | set(cap)
                                                   | {"webcortex:mcp"})
    app.host, app.port = host, port
    os.environ["WEBCORTEX_HOST"], os.environ["WEBCORTEX_PORT"] = host, str(port)
    app._tools_only = True
    return host, port


class _RedactingStream:
    """``sys.stderr`` (and, over stdio, ``sys.stdout``) while a tool server runs: what tool code
    writes goes out a line at a time through the shared redactor, via the runtime's
    non-blocking log writer (decision D2; review round 1: ``print(token, file=sys.stderr)``
    and ``logging`` wrote the raw secret). A partial line is held until a newline, 8 KiB or exit,
    even across ``flush()``, so a secret written in two pieces is masked whole (review round 3,
    K2). What is not covered is listed in docs/tool-servers.md ("not redacted")."""

    #: A partial line longer than this goes out without waiting for its newline.
    HOLD = 8192

    def __init__(self, raw: Any) -> None:
        import threading

        self._raw = raw
        self._buf = ""
        self._lock = threading.Lock()

    def _emit(self, text: str) -> None:
        from .guard import REDACTOR

        text = REDACTOR.scrub(text)
        try:
            from . import _core

            _core.log_line(text)
        except Exception:  # noqa: BLE001 - no writer: the plain stream
            self._raw.write(text)

    def write(self, s: Any) -> int:
        if not isinstance(s, str):
            return self._raw.write(s)
        with self._lock:
            self._buf += s
            # A line ends at "\n", or at "\r" so a progress bar updates live (review round 4, B4);
            # what is before it is redacted as one piece.
            cut = max(self._buf.rfind("\n"), self._buf.rfind("\r"))
            if cut >= 0:
                head, self._buf = self._buf[:cut + 1], self._buf[cut + 1:]
                self._emit(head)
            if len(self._buf) > self.HOLD:
                text, self._buf = self._buf, ""
                self._emit(text)
        return len(s)

    def flush(self) -> None:
        """Holds a partial line: written at its newline, at 8 KiB, or at exit (``close``)."""

    def close(self) -> None:
        """Write what is held (at exit; registered with atexit by :func:`redact_stdio`)."""
        with self._lock:
            text, self._buf = self._buf, ""
        if text:
            self._emit(text)

    def writable(self) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:  # fileno, isatty, encoding, errors, buffer ...
        return getattr(self._raw, name)


def redact_stdio() -> None:
    """Install the redacting ``sys.stderr`` and a log-record factory that scrubs every record's
    message and exception text (any logger, any handler), once per process."""
    import logging

    if isinstance(sys.stderr, _RedactingStream):
        return
    import atexit

    sys.stderr = _RedactingStream(sys.stderr)
    # Registered after the log writer's own flush, so it runs before it: a held partial line is
    # handed to the writer, then written.
    atexit.register(sys.stderr.close)
    # Code that reaches for the original streams gets the wrapper too (review round 2, J2): over
    # stdio Python's stdout is the protocol's descriptor and in the CLI it is the envelope's, so
    # what tool code writes to sys.__stdout__ goes to stderr, redacted, like a print().
    sys.__stderr__ = sys.stderr
    sys.__stdout__ = sys.stderr
    from .guard import REDACTOR

    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a broken format string is logging's to report
            return record
        record.msg, record.args = REDACTOR.scrub(message), None
        if record.exc_info and not record.exc_text:
            record.exc_text = REDACTOR.scrub(logging.Formatter().formatException(record.exc_info))
        return record

    logging.setLogRecordFactory(factory)

    # extra= fields are set on the record after the factory made it: scrub them as they land
    # (review round 4, B4: "user=<token>" through a formatter went out raw).
    standard = set(vars(logging.LogRecord("x", 0, "x", 0, "x", None, None))) | {"message", "asctime"}
    make = logging.Logger.makeRecord

    def make_record(self: Any, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record = make(self, *args, **kwargs)
        for key, value in list(vars(record).items()):
            if key not in standard and isinstance(value, str):
                setattr(record, key, REDACTOR.scrub(value))
        return record

    logging.Logger.makeRecord = make_record


def serve(app: Any, opts: dict, *, prog: str) -> int:
    """``<prog> mcp serve``: stdio (the default) or ``--http``."""
    redact_stdio()
    app._stuck_grace = getattr(app, "_stuck_grace_config", None)
    if opts.get("http") and opts.get("stdio"):
        raise Failure("WC110", "choose --stdio or --http", exit=2)
    if opts.get("env-file"):
        load_env_file(opts["env-file"])
        reload_secrets(app)
    if opts.get("audit-log"):
        app._audit_path = opts["audit-log"]
    offered = offer(app, read_only=bool(opts.get("read-only")), tools=opts.get("tools"))
    if opts.get("expect-digest"):
        expect_digest(app, opts["expect-digest"])
    missing = missing_secrets(app)
    if missing:
        names = ", ".join(f"{n} ({p.replace('_', ' ')})" for n, p in missing)
        raise Failure("WC106", f"{prog} needs secrets that are not usable: {names}",
                      "Set them in the environment the client starts the server with, or pass --env-file PATH "
                      "(a 0600 file of KEY=VALUE lines).", exit=8)
    if app._policy.enforce == "strict":
        from .app import _install_tripwire

        _install_tripwire()
    if opts.get("http"):
        host, port = prepare_http(app, opts, offered)
        # Over HTTP nothing reads stdout but a log: a tool's print() goes to stderr, redacted
        # (review round 2, J2: it went to stdout raw).
        sys.stdout = sys.stderr
        if opts.get("no-token"):
            # Worded without "token:" before a word: the redactor masks what follows that as a
            # credential (review round 4, W-C: "any" was printed as "[redacted]").
            print(f"{prog} mcp: WARNING serving {host}:{port} without a token, so every local process can call "
                  "the tools; the Host and Origin checks stop browsers only.", file=sys.stderr, flush=True)
        print(f"{prog} mcp: serving {app.name} over HTTP at http://{host}:{port}"
              f"{getattr(app, 'control_prefix', '/_webcortex')}/mcp (MCP only)", file=sys.stderr, flush=True)
        try:
            app.run()
        except (RuntimeError, ValueError) as e:
            raise Failure("WC101", f"the server did not start: {e}", exit=8) from None
        return 0
    from .mcpserve import serve as serve_stdio

    workers = int(opts["workers"]) if opts.get("workers") else None
    return serve_stdio(lambda: app, scopes=opts.get("scopes"), workers=workers)


# ------------------------------------------------------------------------- definitions --


def definitions(app: Any) -> dict:
    """The agent-defs-v1 input: what an unscoped local caller sees, in the 2025-06-18 shape."""
    from .local import LocalApp, envelope

    with LocalApp(app) as local:
        principal = local.principal(scopes=sorted({s for r in app._routes for s in (r.get("scopes") or [])}),
                                    from_env=False)

        def every(method: str, key: str) -> list:
            items, cursor = [], None
            while True:
                msg = envelope(method, {"cursor": cursor} if cursor else {}, protocol="2025-06-18")
                _, answer, _ = local.mcp(msg, principal)
                result = answer.get("result") or {}
                items += result.get(key, [])
                cursor = result.get("nextCursor")
                if not cursor:
                    return items

        return {"tools": every("tools/list", "tools"),
                "resources": every("resources/list", "resources") + every("resources/templates/list",
                                                                          "resourceTemplates"),
                "prompts": every("prompts/list", "prompts"),
                "instructions": app._mcp_settings().get("instructions") or app.description or None}


def digest(app: Any) -> dict:
    from .guard import definitions_digest

    return definitions_digest(definitions(app))


def expect_digest(app: Any, expected: str) -> None:
    want = expected.removeprefix("sha256:").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", want):
        raise Failure("WC110", "--expect-digest is sha256:<64 hex digits>", exit=2)
    got = digest(app)["sha256"]
    if got != want:
        raise Failure("WC732", f"the tool definitions changed: sha256:{got}, expected sha256:{want}",
                      "Review what changed (mcp verify), then re-pin (mcp pin --write) and install again.", exit=8)


def read_lock(path: Path) -> dict:
    try:
        lock = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Failure("WC750", f"{path} does not exist", "Run `mcp pin --write` to create it.", exit=8) from None
    except ValueError as e:
        raise Failure("WC750", f"{path} is not JSON: {e}", exit=8) from None
    if not isinstance(lock, dict) or lock.get("algorithm") != "agent-defs-v1":
        raise Failure("WC750", f"{path} is not an agent-defs-v1 lock", exit=8)
    return lock


def lock_document(app: Any) -> dict:
    d = digest(app)
    doc = {"algorithm": d["algorithm"], "sha256": d["sha256"], "tools": d["tools"], "resources": d["resources"],
           "prompts": d["prompts"]}
    if getattr(app, "_package", None):
        doc["package"] = app._package
    return doc


def verify(app: Any, path: Path) -> dict:
    """``{"ok", "sha256", "expected", "changed": {kind: [names]}, "added", "removed"}``."""
    lock = read_lock(path)
    now = lock_document(app)
    changed: dict = {}
    added: dict = {}
    removed: dict = {}
    for kind in ("tools", "resources", "prompts"):
        old, new = lock.get(kind) or {}, now[kind]
        changed[kind] = sorted(k for k in old.keys() & new.keys() if old[k] != new[k])
        added[kind] = sorted(new.keys() - old.keys())
        removed[kind] = sorted(old.keys() - new.keys())
    return {"ok": lock.get("sha256") == now["sha256"], "sha256": now["sha256"], "expected": lock.get("sha256"),
            "changed": changed, "added": added, "removed": removed}


# ------------------------------------------------------------------------- install --


def module_of(app: Any) -> str:
    return getattr(app, "_module", None) or "__main__"


def python_argv(app: Any) -> list[str]:
    """The interpreter form of the stdio command: ``python -m webcortex.cli mcp serve TARGET --stdio``."""
    module = module_of(app)
    if module == "__main__":
        main = sys.modules.get("__main__")
        target = str(Path(getattr(main, "__file__", "api.py")).resolve())
    else:
        target = module
    attr = next((k for k, v in vars(sys.modules.get(module, object())).items() if v is app), "app") \
        if module in sys.modules else "app"
    return [sys.executable, "-m", "webcortex.cli", "mcp", "serve", f"{target}:{attr}", "--stdio"]


def forbidden_dirs() -> list[str]:
    paths = sysconfig.get_paths()
    return sorted({p for p in (paths.get("purelib"), paths.get("platlib")) if p})


def configure(app: Any, opts: dict, *, prog: str, write: bool) -> dict:
    """``mcp config`` (write=False) and ``mcp install``: emit each client's entry through the
    shared install code (guard/_install.py), and write it when asked."""
    from .guard import _install

    clients = [c.strip() for c in (opts.get("client") or "").split(",") if c.strip()]
    if not clients:
        raise Failure("WC110", f"mcp {'install' if write else 'config'} needs --client NAME[,NAME]",
                      f"Clients: {', '.join(_install.CLIENTS)}.", exit=2)
    transport = opts.get("transport") or "stdio"
    module = module_of(app)
    prog_name = Path(prog.split()[0]).name if prog else None
    launch = _install.resolve_launchers(module, python_argv=python_argv(app), prog=prog_name)
    launcher = opts.get("launcher") or launch["default"]
    if launcher not in _install.LAUNCHERS:
        raise Failure("WC110", f"--launcher is one of {', '.join(_install.LAUNCHERS)}", exit=2)
    argv = launch.get(launcher)
    warnings = []
    if transport == "stdio" and argv is None:
        raise Failure("WC733", f"the {launcher} launcher is not available: {launch['unpinned_reason'] or 'no command'}",
                      "Use --launcher path or --launcher python.", exit=8)
    if not launch["pinned"]:
        warnings.append({"code": "WC733", "message": f"the entry cannot be pinned to a version "
                         f"({launch['unpinned_reason']}); it runs the server by path",
                         "hint": "Publish the package, or install a released version, for a pinned uvx/pipx entry."})
    if opts.get("lock") and argv:
        lock = read_lock(Path(opts["lock"]))
        argv = [*argv, "--expect-digest", f"sha256:{lock['sha256']}"]
    env_refs = [s.name for s in app._policy.secrets.values() if s.required]
    if app._auth.get("api_keys") or app._auth.get("jwt"):
        env_refs.append("WEBCORTEX_API_KEY")
    from .cli import mcp_server_name

    name = opts.get("name") or mcp_server_name(app.name)
    url = opts.get("url")
    if transport == "http" and not url:
        url = f"http://127.0.0.1:{app.port}{app.control_prefix}/mcp"
    results = []
    forbidden = forbidden_dirs()
    for client in clients:
        scope = opts.get("scope") or ("user" if client in ("claude-desktop", "codex") else "project")
        try:
            emitted = _install.emit(client, name=name, argv=argv, env_refs=env_refs, env_file=opts.get("env-file"),
                                    transport=transport, url=url, token_env=opts.get("token-env"), scope=scope,
                                    project_dir=os.getcwd(), home=os.path.expanduser("~"))
            entry = {"client": client, "scope": scope, "path": emitted["path"], "format": emitted["format"],
                     "entry": emitted["entry"], "text": emitted["text"], "command": emitted["command"],
                     "notes": emitted["notes"], "launcher": launcher if transport == "stdio" else None}
            if write:
                planned = _install.plan(emitted, force=bool(opts.get("force")), forbidden=forbidden)
                entry.update({"changed": planned["changed"], "backup": planned["backup"]})
                if planned["path"] is None:
                    entry["written"] = False
                elif opts.get("dry-run"):
                    entry["written"] = False
                    entry["dry_run"] = True
                else:
                    done = _install.write(planned, forbidden=forbidden)
                    entry["written"] = done["written"]
        except _install.InstallError as e:
            code = {"conflict": "WC109", "unreadable": "WC109", "target_refused": "WC734"}.get(e.reason, "WC110")
            raise Failure(code, e.message, exit={"WC734": 8, "WC109": 1}.get(code, 2)) from None
        results.append(entry)
    return {"name": name, "transport": transport, "pinned": launch["pinned"], "dist": launch["dist"],
            "version": launch["version"], "clients": results, "warnings": warnings}


def launchers(app: Any, prog: str | None) -> dict:
    """The launchers block of the manifest (contract 10.5)."""
    from .guard import _install

    try:
        launch = _install.resolve_launchers(module_of(app), python_argv=python_argv(app),
                                            prog=Path(prog.split()[0]).name if prog else None)
    except Exception:  # noqa: BLE001 - a broken environment must not break `manifest`
        return {"python": python_argv(app)}
    return {k: launch[k] for k in ("uvx", "pipx", "path", "python")}
