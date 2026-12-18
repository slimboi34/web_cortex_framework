"""`webcortex mcp ...`: client configuration, and MCP JSON-RPC from the command line.

Two channels speak the same JSON-RPC: :class:`LocalMCP` (the app built in this
process, through the real Rust handler) and :class:`RemoteMCP` (a running app
over Streamable HTTP, with the stdlib only). The agent CLI uses both.

Config writers never put a key in a file, or by default on the screen: they
write a reference to ``WEBCORTEX_API_KEY`` in each client's own syntax.
"""

from __future__ import annotations

import http.client
import itertools
import json
import os
import shlex
import shutil
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .local import MODERN, envelope

KEY_ENV = "WEBCORTEX_API_KEY"
TOKEN_ENV = "WEBCORTEX_TOKEN"
CLIENTS = ("claude-code", "claude-desktop", "cursor", "codex")


class MCPTransportError(Exception):
    """The MCP endpoint could not be reached or answered with something that
    is not JSON-RPC. ``code`` is a WC code; ``status`` the HTTP status, if any."""

    def __init__(self, code: str, message: str, hint: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.hint, self.status = code, message, hint, status


# ----------------------------------------------------------------------
# Channels
# ----------------------------------------------------------------------


class LocalMCP:
    """MCP JSON-RPC to the app built in this process."""

    def __init__(self, local: Any, principal: dict | None) -> None:
        self.local, self.principal = local, principal
        self._ids = itertools.count(1)

    def rpc(self, method: str, params: dict | None = None, *, progress: bool = False,
            on_progress: Any = None) -> dict:
        msg = envelope(method, params, next(self._ids), progress=progress)
        _, answer, notes = self.local.mcp(msg, self.principal)
        if on_progress:
            for n in notes:
                on_progress(n)
        return answer

    def preflight(self, name: str, arguments: dict) -> dict:
        return self.local.preflight(name, arguments, self.principal)

    def close(self) -> None:
        self.local.close()


def endpoint(url: str, control_prefix: str = "/_webcortex") -> str:
    """The MCP endpoint for ``url``: as given when it names one, else the
    app's base URL plus ``{control_prefix}/mcp``."""
    url = url.rstrip("/")
    if url.endswith("/mcp"):
        return url
    return url + control_prefix + "/mcp"


def _header_value(value: str) -> str:
    if value.isascii() and value.isprintable() and value == value.strip() and not value.startswith("=?base64?"):
        return value
    import base64

    return "=?base64?" + base64.b64encode(value.encode()).decode() + "?="


class RemoteMCP:
    """MCP JSON-RPC (2026-07-28) to a running app over HTTP, stdlib only."""

    def __init__(self, url: str, *, key: str | None = None, token: str | None = None,
                 key_header: str = "x-api-key", timeout: float = 600.0, insecure_http: bool | None = None) -> None:
        from ._http import display, plain_http_refusal

        try:
            parts = urllib.parse.urlsplit(url)
            valid = parts.scheme in ("http", "https") and bool(parts.hostname)
            parts.port  # noqa: B018 - raises on a bad port
            # No spaces or control characters anywhere: http.client refuses them later with a
            # traceback (review round 4 follow-up: --url 'http://a b').
            valid = valid and not any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in url)
        except ValueError:
            valid = False
        if not valid:
            # A usage error, exit 2, not a traceback (review round 4, W-C).
            raise MCPTransportError("WC110", "--url must be an http:// or https:// URL with a host",
                                    "For example --url http://127.0.0.1:8000 (the app's base URL or its MCP endpoint).")
        self.url = url
        self.shown = display(url)  # for messages: no password, no query
        self.timeout = timeout
        self.auth: dict[str, str] = {}
        if key:
            self.auth[key_header] = key
        elif token:
            self.auth["authorization"] = f"Bearer {token}"
        if insecure_http is None:
            insecure_http = os.environ.get("WEBCORTEX_INSECURE_HTTP") == "1"
        refusal = plain_http_refusal(url, credentials=bool(self.auth), insecure=insecure_http)
        if refusal:
            raise MCPTransportError("WC108", refusal, "https://... keeps the credential private on the way.")
        self._ids = itertools.count(1)

    def rpc(self, method: str, params: dict | None = None, *, progress: bool = False,
            on_progress: Any = None) -> dict:
        msg = envelope(method, params, next(self._ids), progress=progress)
        p = msg["params"]
        headers = {"content-type": "application/json", "MCP-Protocol-Version": MODERN, "Mcp-Method": method,
                   "accept": "application/json, text/event-stream" if progress else "application/json", **self.auth}
        named = p.get("uri") if method == "resources/read" else p.get("name")
        if method in ("tools/call", "prompts/get", "resources/read") and isinstance(named, str):
            headers["Mcp-Name"] = _header_value(named)
        from ._http import RedirectRefused, ResponseTooLarge, origin, read_capped, urlopen

        req = urllib.request.Request(self.url, data=json.dumps(msg).encode(), method="POST", headers=headers)
        try:
            with urlopen(req, timeout=self.timeout) as res:
                if (res.headers.get("content-type") or "").startswith("text/event-stream"):
                    return self._sse(res, on_progress)
                raw = read_capped(res)
                status = res.status
        except urllib.error.HTTPError as e:
            try:
                raw, status = read_capped(e), e.code
            except ResponseTooLarge as too_big:
                raise MCPTransportError("WC217", f"{self.shown}: {too_big}", status=502) from None
        except ResponseTooLarge as e:
            raise MCPTransportError("WC217", f"{self.shown}: {e}", status=502) from None
        except (http.client.InvalidURL, ValueError) as e:
            raise MCPTransportError("WC110", f"--url is not a URL the client can use: {type(e).__name__}",
                                    "For example --url http://127.0.0.1:8000.") from None
        except RedirectRefused as e:
            # Never followed: the key and the token go to the URL given and
            # nowhere else (a redirect could hand them to any host).
            raise MCPTransportError("WC108", f"the MCP endpoint {self.shown} answered with a redirect to "
                                             f"{origin(e.location)}, which is not followed",
                                    "--url must name the endpoint itself; credentials are sent only to the "
                                    "URL given.", status=e.status) from None
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            if isinstance(reason, TimeoutError) or "timed out" in str(reason):
                raise MCPTransportError("WC203", f"{self.shown} did not answer within {self.timeout:g} s",
                                        status=504) from None
            # The reason is the OS's (refused, no route); never the URL's user info or query.
            raise MCPTransportError("WC108", f"cannot reach {self.shown}: {type(reason).__name__}: "
                                             f"{getattr(reason, 'strerror', None) or reason}",
                                    "Start the app (webcortex run) or check --url.") from None
        try:
            answer = json.loads(raw) if raw else None
        except ValueError:
            answer = None
        if isinstance(answer, dict) and answer.get("jsonrpc") == "2.0" and ("result" in answer or "error" in answer):
            return answer
        if isinstance(answer, dict) and isinstance(answer.get("error"), dict):
            err = answer["error"]  # an HTTP-level WebCortex error (401, 403, 429 ...)
            raise MCPTransportError(err.get("code") or "WC200", err.get("message", ""), err.get("hint"), status)
        raise MCPTransportError("WC108", f"{self.shown} answered {status}, not with MCP JSON-RPC",
                                "Point --url at the app's MCP endpoint (…/_webcortex/mcp) or its base URL.",
                                status)

    @staticmethod
    def _sse(res: Any, on_progress: Any) -> dict:
        from ._http import MAX_RESPONSE

        final = None
        seen = 0
        while True:
            # readline with a limit: one huge line is never read whole before the cap is
            # checked (review round 4, W-B: a 300 MiB line used 786 MB).
            raw = res.readline(MAX_RESPONSE - seen + 1)
            if not raw:
                break
            seen += len(raw)
            if seen > MAX_RESPONSE:
                raise MCPTransportError("WC217", f"the event stream is over {MAX_RESPONSE // (1024 * 1024)} MiB; "
                                                 "not read", status=502)
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line.startswith("data: "):
                continue
            msg = json.loads(line[6:])
            if "method" in msg and "id" not in msg:
                if on_progress:
                    on_progress(msg)
            else:
                final = msg
        if final is None:
            raise MCPTransportError("WC108", "the server ended the stream without an answer")
        return final

    def preflight(self, name: str, arguments: dict) -> dict:
        answer = self.rpc("webcortex/preflight", {"name": name, "arguments": arguments})
        if "error" in answer:
            raise MCPTransportError(answer["error"].get("data", {}).get("code") or "WC212",
                                    answer["error"]["message"])
        result = dict(answer["result"])
        for k in ("resultType", "_meta"):
            result.pop(k, None)
        return result

    def close(self) -> None:
        pass


# ----------------------------------------------------------------------
# Client configuration
# ----------------------------------------------------------------------


def server_name(app: Any, name: str | None = None) -> str:
    from .cli import mcp_server_name

    return mcp_server_name(name or getattr(app, "name", None))


def http_url(app: Any) -> str:
    from .app import resolve_port

    host = os.environ.get("WEBCORTEX_HOST", app.host)
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{resolve_port(app.port)}{getattr(app, 'control_prefix', '/_webcortex')}/mcp"


def serve_target(target: str) -> tuple[str, str | None]:
    """How a launched server names the app: ``(target, cwd)``.

    * A file (``api.py``, ``api``, ``api.py:app``): its absolute path, and its
      directory as the working directory, so sibling modules import.
    * A module (``acme_tools.server:app``), as given, never turned into a file
      path. An installed package imports from the interpreter's own
      site-packages wherever the client starts it, so there is no working
      directory; a module found only under the current directory (a source
      checkout) keeps that directory.
    """
    from .cli import _split_target

    module, attr = _split_target(target)
    explicit = module != target
    path = Path(module if module.endswith(".py") else module + ".py")
    if path.is_file():
        path = path.resolve()
        return str(path) + (f":{attr}" if explicit else ""), str(path.parent)
    cwd = None
    loaded = sys.modules.get(module)
    file = getattr(loaded, "__file__", None)
    if file:
        root = Path(file).resolve().parent
        for _ in range(module.count(".") + (Path(file).name == "__init__.py")):
            root = root.parent
        if root == Path.cwd().resolve():
            cwd = str(root)
    return target, cwd


def stdio_command(target: str) -> tuple[str, list[str], str | None]:
    """``(command, args, cwd)`` that start this app as a stdio MCP server. A
    file target is an absolute path, so the client may launch it from
    anywhere; a module target is passed by name (``cwd`` is then ``None``
    unless the module lives only under the current directory)."""
    shown, cwd = serve_target(target)
    args = ["-m", "webcortex.cli", "mcp", "serve", shown, "--stdio"]
    return sys.executable, args + (["--cwd", cwd] if cwd else []), cwd


def entry(client: str, transport: str, app: Any, target: str, *, show_secret: str | None = None) -> dict:
    """The client's config entry for this app. A key value appears only when
    ``show_secret`` is given (stdout, never a file)."""
    header = app._auth.get("api_key_header") or "x-api-key"
    if transport == "http":
        url = http_url(app)
        if client == "claude-code":
            return {"type": "http", "url": url, "headers": {header: show_secret or f"${{{KEY_ENV}:-}}"}}
        if client == "cursor":
            return {"url": url, "headers": {header: show_secret or f"${{env:{KEY_ENV}}}"}}
        if client == "codex":
            if show_secret:
                return {"url": url, "http_headers": {header: show_secret}}
            return {"url": url, "env_http_headers": {header: KEY_ENV}}
        raise ValueError(f"{client} takes remote servers as custom connectors in its settings, not in a file")
    command, args, cwd = stdio_command(target)
    if client == "claude-code":
        env = {KEY_ENV: show_secret or f"${{{KEY_ENV}:-}}"}
        return {"type": "stdio", "command": command, "args": args, "env": env}
    if client == "cursor":
        return {"type": "stdio", "command": command, "args": args,
                "env": {KEY_ENV: show_secret or f"${{env:{KEY_ENV}}}"}}
    if client == "claude-desktop":
        e = {"command": command, "args": args}
        if show_secret:
            e["env"] = {KEY_ENV: show_secret}
        return e
    if client == "codex":
        e = {"command": command, "args": args, **({"cwd": cwd} if cwd else {})}
        if show_secret:
            e["env"] = {KEY_ENV: show_secret}
        else:
            e["env_vars"] = [KEY_ENV, TOKEN_ENV]
        return e
    raise ValueError(f"unknown client {client!r}; use one of {', '.join(CLIENTS)}")


def config_path(client: str, scope: str, project: Path) -> Path | None:
    """Where ``install`` writes for this client and scope; ``None`` when that
    scope is not a file (Claude Code user scope: printed as a command)."""
    home = Path.home()
    if client == "claude-code":
        return project / ".mcp.json" if scope == "project" else None
    if client == "cursor":
        return project / ".cursor" / "mcp.json" if scope == "project" else home / ".cursor" / "mcp.json"
    if client == "codex":
        return project / ".codex" / "config.toml" if scope == "project" else home / ".codex" / "config.toml"
    if client == "claude-desktop":
        if sys.platform == "darwin":
            return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        if os.name == "nt":
            return Path(os.environ.get("APPDATA", home / "AppData" / "Roaming")) / "Claude" / \
                "claude_desktop_config.json"
        return Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "Claude" / "claude_desktop_config.json"
    raise ValueError(f"unknown client {client!r}")


def claude_add_command(name: str, transport: str, e: dict, scope: str) -> str:
    """The ``claude mcp add`` line for an entry, quoted for a POSIX shell. A
    ``${VAR}`` reference stays single-quoted, so Claude Code stores the
    reference and expands it when it starts the server."""
    words = ["claude", "mcp", "add", "--scope", scope]
    if transport == "http":
        words += ["--transport", "http", name, e["url"]]
        for k, v in e.get("headers", {}).items():
            words += ["--header", f"{k}: {v}"]
        return shlex.join(words)
    for k, v in e.get("env", {}).items():
        words += ["-e", f"{k}={v}"]
    # A flag between -e and the name, so the name is not read as KEY=value.
    words += ["--transport", "stdio", name, "--", e["command"], *e["args"]]
    return shlex.join(words)


def toml_table(name: str, e: dict) -> str:
    """``[mcp_servers.<name>]`` for Codex, written by hand (the file is never rewritten)."""
    def val(v: Any) -> str:
        if isinstance(v, str):
            return json.dumps(v)
        if isinstance(v, list):
            return "[" + ", ".join(val(x) for x in v) + "]"
        if isinstance(v, dict):
            return "{ " + ", ".join(f"{json.dumps(k)} = {val(x)}" for k, x in v.items()) + " }"
        return json.dumps(v)

    lines = [f"[mcp_servers.{json.dumps(name) if not name.replace('-', '').replace('_', '').isalnum() else name}]"]
    lines += [f"{k} = {val(v)}" for k, v in e.items()]
    return "\n".join(lines) + "\n"


class InstallError(Exception):
    def __init__(self, code: str, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def plan_install(client: str, scope: str, name: str, e: dict, project: Path, *, force: bool) -> dict:
    """What ``install`` would change: ``{path, action, before, after}``.
    ``action`` is ``create``, ``add``, ``same`` or ``replace``."""
    path = config_path(client, scope, project)
    if path is None:
        raise InstallError("WC110", "Claude Code's user scope is not a file this command writes",
                           "Run the printed `claude mcp add --scope user …` line instead.")
    if client == "codex":
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        try:
            current = tomllib.loads(text).get("mcp_servers", {}).get(name) if text else None
        except tomllib.TOMLDecodeError as ex:
            raise InstallError("WC109", f"{path} is not valid TOML: {ex}") from None
        if current is not None and current != e:
            if not force:
                raise InstallError("WC109", f"{path} already has a different [mcp_servers.{name}]",
                                   "Pass --force to replace it, or --name to install under another name.")
            raise InstallError("WC109", f"{path} already has a different [mcp_servers.{name}], and this command "
                                        "never rewrites a TOML file", "Edit or remove that table by hand, then "
                                                                      "run install again, or use --name.")
        action = "same" if current == e else ("add" if text else "create")
        after = text if action == "same" else (text + ("\n" if text and not text.endswith("\n\n") else "")
                                               + toml_table(name, e))
        return {"path": path, "action": action, "before": text, "after": after}
    if path.exists():
        try:
            doc = json.loads(path.read_text(encoding="utf-8") or "{}")
        except ValueError as ex:
            raise InstallError("WC109", f"{path} is not valid JSON: {ex}",
                               "Fix the file, or move it aside and run install again.") from None
        if not isinstance(doc, dict):
            raise InstallError("WC109", f"{path} is not a JSON object")
    else:
        doc = {}
    servers = doc.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise InstallError("WC109", f"{path}: mcpServers is not an object")
    current = servers.get(name)
    if current is not None and current != e and not force:
        raise InstallError("WC109", f"{path} already has a different server named {name!r}",
                           "Pass --force to replace it, or --name to install under another name.")
    action = "same" if current == e else ("replace" if current is not None else ("add" if path.exists()
                                                                                 else "create"))
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    servers[name] = e
    return {"path": path, "action": action, "before": before, "after": json.dumps(doc, indent=2) + "\n"}


def write_install(plan: dict) -> Path | None:
    """Write the planned change, keeping a ``.bak`` of a file that existed.
    Returns the backup's path."""
    path: Path = plan["path"]
    if plan["action"] == "same":
        return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        backup = None
        if path.exists():
            backup = path.with_name(path.name + ".bak")
            shutil.copy2(path, backup)
        tmp = path.with_name(path.name + ".webcortex-tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(plan["after"])
        os.replace(tmp, path)
        return backup
    except OSError as ex:
        raise InstallError("WC109", f"could not write {path}: {ex}") from None
