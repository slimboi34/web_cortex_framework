"""MCP client install entries: launchers, one emitter per client, and a safe merge into its file.

Framework-neutral and standard-library only. The same bytes ship in Jongo (jongo/guard/_install.py)
and WebCortex (python/webcortex/guard/_install.py); a test in each repository pins this file's
sha256 against tests/agent_security_vectors.json. Change it in both projects or in neither.
Nothing here imports either framework: each framework supplies the argv that starts its server
and maps :class:`InstallError` reasons to its own codes.

The rules (agent-CLI contract 10.10):

* The launcher is pinned when the command belongs to a published distribution:
  ``uvx --from acme-tools==1.2.0 acme mcp serve``. A local or editable install can't be pinned;
  the framework then uses the console script's absolute path and warns.
* An entry never holds a secret value. Each secret the server needs appears by NAME in the
  client's own reference syntax (``${VAR}``, ``${env:VAR}``, ``${input:VAR}``, ``env_vars``,
  ``$VAR``). Claude Desktop expands nothing, so its entry passes ``--env-file PATH`` and the
  notes say which file to create, with mode 0600.
* Any command line printed for a person single-quotes the references, so a shell passes them on
  instead of expanding them into argv.
* Writes merge into the existing file, keep a ``.bak``, are idempotent, refuse to replace a
  different entry of the same name unless forced, refuse directories the framework forbids
  (site-packages), and leave user-level files mode 0600. No component of the target below its
  root (the project directory; HOME, or the per-user config folder, for user scope) may be a
  symbolic link: on POSIX the write walks the path one directory at a time with O_NOFOLLOW, so a
  link swapped in after the check is refused too, not written through.
* Where a client's documentation doesn't settle a file location or format, the emitter only
  prints (``path`` is None) and the notes say where the entry goes.

Formats were checked against each client's documentation on 2026-11-24 (Claude Code, Claude
Desktop, Cursor, Codex, VS Code, Gemini CLI, Windsurf, Goose, the Claude Agent SDK).
"""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
import stat
import sys
import sysconfig

__all__ = ["INSTALL_VERSION", "CLIENTS", "LAUNCHERS", "InstallError", "resolve_launchers", "emit", "plan", "write",
           "target_path", "default_env_file", "user_config_path"]

INSTALL_VERSION = 1
CLIENTS = ("claude-code", "claude-desktop", "cursor", "codex", "vscode", "gemini", "windsurf", "goose", "agent-sdk",
           "json")
LAUNCHERS = ("uvx", "pipx", "path", "python")
#: Clients whose file this module writes, by scope. The rest only print.
WRITES = {"claude-code": ("project",), "claude-desktop": ("user",), "cursor": ("project", "user"),
          "codex": ("user",), "vscode": ("project",), "gemini": ("project", "user")}

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_ENV = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
_DIST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+!_-]*")
_TOML_BARE = re.compile(r"[A-Za-z0-9_-]+")
_SURROGATE = re.compile("[\ud800-\udfff]")


class InstallError(Exception):
    """A refusal: ``reason`` is ``unknown_client``, ``unsupported`` (a client can't take this
    transport), ``invalid`` (a bad argument), ``conflict`` (a different entry of the same name),
    ``target_refused`` (a forbidden directory, a link) or ``unreadable`` (a file that can't be
    merged safely); ``detail`` is a dict of facts, never a secret value."""

    def __init__(self, reason: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.detail = detail or {}


# ------------------------------------------------------------------------------ launchers --


def _distribution_for(module: str, prog: str | None):
    """``(distribution, console script name)`` owning ``module``'s console script, or ``(None, None)``."""
    from importlib import metadata

    top = module.split(".")[0]
    try:
        candidates = metadata.packages_distributions().get(top) or []
    except Exception:  # a broken metadata entry elsewhere in the environment
        candidates = []
    for dist_name in candidates:
        try:
            dist = metadata.distribution(dist_name)
        except metadata.PackageNotFoundError:
            continue
        scripts = [ep for ep in dist.entry_points if ep.group == "console_scripts"
                   and ep.value.split(":")[0].strip() == module]
        if prog is not None:
            scripts = [ep for ep in scripts if ep.name == prog] or scripts
        if scripts:
            return dist, scripts[0].name
    return None, None


def _is_local(dist) -> str | None:
    """Why a distribution can't be pinned from an index (``"editable"``, ``"local"``), or None."""
    try:
        text = dist.read_text("direct_url.json")
    except Exception:
        text = None
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return "local"
    if (data.get("dir_info") or {}).get("editable"):
        return "editable"
    url = str(data.get("url") or "")
    return "local" if url.startswith("file:") else "url"


def _script_path(script: str) -> str | None:
    folder = sysconfig.get_path("scripts")
    for candidate in (script, script + ".exe") if os.name == "nt" else (script,):
        path = os.path.join(folder, candidate) if folder else None
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    found = shutil.which(script)
    return os.path.abspath(found) if found else None


def resolve_launchers(module: str, *, python_argv: list, prog: str | None = None,
                      serve: tuple = ("mcp", "serve")) -> dict:
    """How a client can start the server whose app lives in ``module``.

    ``python_argv`` is the framework's interpreter form (always available). Returns
    ``{"uvx", "pipx", "path", "python"}`` (argv lists, or None where not available), ``"pinned"``
    (a published distribution with a version), ``"dist"``, ``"version"``, ``"script"``,
    ``"default"`` (uvx when pinned, else path when a console script exists, else python) and
    ``"unpinned_reason"`` (``"no_distribution"``, ``"editable"``, ``"local"``, ``"url"`` or None).
    """
    dist, script = _distribution_for(module, prog)
    out = {"uvx": None, "pipx": None, "path": None, "python": list(python_argv), "pinned": False, "dist": None,
           "version": None, "script": script, "unpinned_reason": "no_distribution"}
    if dist is not None:
        name, version = dist.metadata["Name"], dist.version
        out["dist"], out["version"] = name, version
        local = _is_local(dist)
        out["unpinned_reason"] = local
        if not local and name and version and _DIST.fullmatch(name) and _VERSION.fullmatch(version):
            spec = f"{name}=={version}"
            out["uvx"] = ["uvx", "--from", spec, script, *serve]
            out["pipx"] = ["pipx", "run", "--spec", spec, script, *serve]
            out["pinned"] = True
        path = _script_path(script)
        if path:
            out["path"] = [path, *serve]
    out["default"] = "uvx" if out["pinned"] else ("path" if out["path"] else "python")
    return out


# ------------------------------------------------------------------------------- locations --


def user_config_path(client: str, *, home: str, platform: str | None = None, environ: dict | None = None):
    """The user-level file of ``client`` (None where this module doesn't write one)."""
    platform = platform or sys.platform
    environ = os.environ if environ is None else environ
    join = os.path.join
    if client == "claude-desktop":
        if platform == "darwin":
            return join(home, "Library", "Application Support", "Claude", "claude_desktop_config.json")
        if platform.startswith("win"):
            return join(environ.get("APPDATA") or join(home, "AppData", "Roaming"), "Claude",
                        "claude_desktop_config.json")
        return join(environ.get("XDG_CONFIG_HOME") or join(home, ".config"), "Claude", "claude_desktop_config.json")
    if client == "cursor":
        return join(home, ".cursor", "mcp.json")
    if client == "codex":
        return join(home, ".codex", "config.toml")
    if client == "gemini":
        return join(home, ".gemini", "settings.json")
    return None


_PROJECT_FILES = {"claude-code": (".mcp.json",), "cursor": (".cursor", "mcp.json"), "vscode": (".vscode", "mcp.json"),
                  "gemini": (".gemini", "settings.json")}


def _project_path(client: str, project_dir: str):
    parts = _PROJECT_FILES.get(client)
    return os.path.join(project_dir, *parts) if parts else None


def target_path(client: str, scope: str, *, project_dir: str | None, home: str, platform: str | None = None,
                environ: dict | None = None):
    """The file ``emit`` would merge into for ``client`` at ``scope``, or None (print-only)."""
    if scope not in WRITES.get(client, ()):
        return None
    if scope == "project":
        return _project_path(client, project_dir) if project_dir else None
    return user_config_path(client, home=home, platform=platform, environ=environ)


def _below(path: str, folder: str) -> bool:
    """Lexically (no links resolved): is ``path`` strictly below ``folder``?"""
    path, folder = os.path.abspath(path), os.path.abspath(folder)
    try:
        rel = os.path.relpath(path, folder)
    except ValueError:  # another drive (Windows)
        return False
    return rel != os.curdir and rel.split(os.sep)[0] != os.pardir and not os.path.isabs(rel)


def _root_for(path, scope: str, *, project_dir, home: str):
    """The directory below which no component of ``path`` may be a link: the project directory,
    HOME for a user file under it, else the per-user config folder the file sits in (APPDATA,
    XDG_CONFIG_HOME). The root itself is the person's own choice and may be a link."""
    if path is None:
        return None
    if scope == "project" and project_dir and _below(path, project_dir):
        return os.path.abspath(project_dir)
    if home and _below(path, home):
        return os.path.abspath(home)
    return os.path.dirname(os.path.dirname(os.path.abspath(path)))


def default_env_file(name: str, *, home: str, platform: str | None = None, environ: dict | None = None) -> str:
    """Where the notes suggest keeping a server's secrets for a client that can't reference them."""
    platform = platform or sys.platform
    environ = os.environ if environ is None else environ
    if platform.startswith("win"):
        base = environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
    else:
        base = environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return os.path.join(base, name, f"{name}.env")


# -------------------------------------------------------------------------------- emitters --


#: Characters a printed TOML or YAML string never holds raw: C0 (JSON escapes those already),
#: DEL and C1 controls, the line/paragraph separators, the BOM and the non-characters.
_UNPRINTABLE = re.compile("[\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]")


def _quoted(text: str) -> str:
    """A double-quoted string valid as JSON, as a TOML basic string and as a YAML double-quoted
    scalar: JSON's escapes, plus \\uXXXX for every character TOML or YAML can't hold raw."""
    return _UNPRINTABLE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", json.dumps(text, ensure_ascii=False))


def _toml_string(text: str) -> str:
    return _quoted(text)


def _toml_key(name: str) -> str:
    return name if _TOML_BARE.fullmatch(name) else _toml_string(name)


def _yaml_string(text: str) -> str:
    return _quoted(text)


def _check(client, name, argv, env_refs, env_file, transport, url, token_env, scope):
    if client not in CLIENTS:
        raise InstallError("unknown_client", f"unknown client {client!r}; choose from {', '.join(CLIENTS)}",
                           {"client": str(client)[:40]})
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise InstallError("invalid", "the server name is letters, digits, '.', '_' and '-' (at most 64)")
    if transport not in ("stdio", "http"):
        raise InstallError("invalid", "the transport is stdio or http")
    if scope not in ("project", "user"):
        raise InstallError("invalid", "the scope is project or user")
    for ref in list(env_refs) + ([token_env] if token_env else []):
        if not isinstance(ref, str) or not _ENV.fullmatch(ref):
            raise InstallError("invalid", "secrets are referenced by the NAME of an environment variable "
                                          "(UPPER_CASE), never by value")
    if transport == "stdio":
        if not isinstance(argv, (list, tuple)) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise InstallError("invalid", "a stdio entry needs the argv that starts the server")
        if any("\x00" in a or "\n" in a or "\r" in a for a in argv):
            raise InstallError("invalid", "the server's argv holds a control character")
        if any(_SURROGATE.search(a) for a in argv):
            raise InstallError("invalid", "the server's argv isn't valid Unicode (a path that isn't UTF-8?)")
        if argv[0].startswith("-"):
            raise InstallError("invalid", "the server's command can't start with '-' (a client would read it as "
                                          "one of its own options)")
    else:
        if not isinstance(url, str) or not re.fullmatch(r"https?://[^\s@/]+(/[^\s]*)?", url):
            raise InstallError("invalid", "--transport http needs --url: the endpoint, e.g. "
                                          "https://example.com/mcp (no user info, no spaces)")
    if env_file is not None and (not isinstance(env_file, str) or "\n" in env_file or "\x00" in env_file):
        raise InstallError("invalid", "the env file is a path")


def emit(client: str, *, name: str, argv=None, env_refs=(), env_file: str | None = None, transport: str = "stdio",
         url: str | None = None, token_env: str | None = None, scope: str = "project", project_dir: str | None = None,
         home: str | None = None, platform: str | None = None, environ: dict | None = None) -> dict:
    """The configuration of one server for one client.

    Returns ``{"client", "transport", "name", "scope", "path", "format", "key_path", "entry",
    "extra", "text", "command", "notes"}``: ``entry`` goes at ``key_path`` in the file at ``path``
    (None: print only); ``extra`` holds other top-level keys to merge (VS Code's ``inputs``);
    ``text`` is what an empty file would hold, or the snippet to paste; ``command`` the client's
    own one-line way to add it, when it has one (references single-quoted).
    """
    env_refs = list(dict.fromkeys(env_refs or ()))
    home = home if home is not None else os.path.expanduser("~")
    _check(client, name, argv, env_refs, env_file, transport, url, token_env, scope)
    argv = list(argv) if argv else []
    out = {"client": client, "transport": transport, "name": name, "scope": scope, "format": "json",
           "key_path": ["mcpServers", name], "entry": None, "extra": {}, "text": "", "command": None, "notes": [],
           "path": target_path(client, scope, project_dir=project_dir, home=home, platform=platform, environ=environ)}
    out["root"] = _root_for(out["path"], scope, project_dir=project_dir, home=home)
    bearer = (lambda ref: f"Bearer {ref}") if token_env else None
    notes = out["notes"]

    if client == "claude-code":
        scope_flag = ["--scope", "user"] if scope == "user" else []
        if transport == "stdio":
            out["entry"] = {"type": "stdio", "command": argv[0], "args": argv[1:],
                            "env": {ref: f"${{{ref}}}" for ref in env_refs}}
            flags = [x for ref in env_refs for x in ("-e", f"{ref}=${{{ref}}}")]
            out["command"] = shlex.join(["claude", "mcp", "add", "--transport", "stdio", *scope_flag, *flags, name,
                                         "--", *argv])
        else:
            out["entry"] = {"type": "http", "url": url,
                            **({"headers": {"Authorization": bearer(f"${{{token_env}}}")}} if token_env else {})}
            header = ["--header", f"Authorization: Bearer ${{{token_env}}}"] if token_env else []
            out["command"] = shlex.join(["claude", "mcp", "add", "--transport", "http", *scope_flag, name, url,
                                         *header])
        notes.append("Claude Code expands ${VAR} when it starts the server, from its own environment.")
        if scope == "user":
            notes.append("User scope lives in ~/.claude.json, which this command doesn't edit: run the claude mcp "
                         "add line above.")
    elif client == "claude-desktop":
        if transport != "stdio":
            raise InstallError("unsupported", "Claude Desktop's config file starts local servers (stdio); add a "
                                              "remote server as a connector in the app instead")
        args = argv[1:]
        if env_refs:
            env_file = env_file or default_env_file(name, home=home, platform=platform, environ=environ)
            args = [*args, "--env-file", env_file]
            notes.append(f"Claude Desktop doesn't expand environment variables: create {env_file} with one line per "
                         f"secret ({', '.join(f'{ref}=...' for ref in env_refs)}), then run: chmod 600 "
                         f"{shlex.quote(env_file)}")
        out["entry"] = {"command": argv[0], "args": args}
        if scope != "user":
            notes.append("Claude Desktop has only a user-level file: install with --scope user (--user-scope).")
    elif client == "cursor":
        if transport == "stdio":
            out["entry"] = {"type": "stdio", "command": argv[0], "args": argv[1:],
                            "env": {ref: f"${{env:{ref}}}" for ref in env_refs}}
        else:
            out["entry"] = {"url": url,
                            **({"headers": {"Authorization": bearer(f"${{env:{token_env}}}")}} if token_env else {})}
        notes.append("Cursor expands ${env:VAR} from the environment it was started in.")
    elif client == "codex":
        out["format"], out["key_path"] = "toml", ["mcp_servers", name]
        lines = [f"[mcp_servers.{_toml_key(name)}]"]
        if transport == "stdio":
            out["entry"] = {"command": argv[0], "args": argv[1:], **({"env_vars": env_refs} if env_refs else {})}
            lines += [f"command = {_toml_string(argv[0])}",
                      f"args = [{', '.join(_toml_string(a) for a in argv[1:])}]"]
            if env_refs:
                lines.append(f"env_vars = [{', '.join(_toml_string(r) for r in env_refs)}]")
            out["command"] = shlex.join(["codex", "mcp", "add", name, "--", *argv])
            if env_refs:
                notes.append("env_vars passes those variables through from Codex's environment; the codex mcp add "
                             "line doesn't set them, so prefer the table.")
        else:
            out["entry"] = {"url": url, **({"bearer_token_env_var": token_env} if token_env else {})}
            lines.append(f"url = {_toml_string(url)}")
            if token_env:
                lines.append(f"bearer_token_env_var = {_toml_string(token_env)}")
            out["command"] = shlex.join(["codex", "mcp", "add", name, "--url", url,
                                         *(["--bearer-token-env-var", token_env] if token_env else [])])
        out["text"] = "\n".join(lines) + "\n"
        if scope == "project":
            notes.append("Codex reads a project's .codex/config.toml only for trusted projects: install with --scope "
                         "user to write ~/.codex/config.toml, or paste the table.")
    elif client == "vscode":
        out["key_path"] = ["servers", name]
        refs = env_refs if transport == "stdio" else ([token_env] if token_env else [])
        inputs = [{"type": "promptString", "id": ref, "description": f"{ref} for the {name} MCP server",
                   "password": True} for ref in refs]
        if transport == "stdio":
            out["entry"] = {"type": "stdio", "command": argv[0], "args": argv[1:],
                            "env": {ref: f"${{input:{ref}}}" for ref in env_refs}}
        else:
            out["entry"] = {"type": "http", "url": url,
                            **({"headers": {"Authorization": bearer(f"${{input:{token_env}}}")}} if token_env else {})}
        if inputs:
            out["extra"] = {"inputs": inputs}
            notes.append("VS Code asks for each ${input:...} once (a password prompt) and keeps it in its secret "
                         "storage.")
        else:
            out["command"] = shlex.join(["code", "--add-mcp", json.dumps({"name": name, **out["entry"]})])
        if scope == "user":
            notes.append("For your user profile, run 'MCP: Open User Configuration' in VS Code and paste the entry "
                         "under \"servers\".")
    elif client == "gemini":
        scope_flag = ["-s", "user"] if scope == "user" else []
        if transport == "stdio":
            out["entry"] = {"command": argv[0], "args": argv[1:], "env": {ref: f"${{{ref}}}" for ref in env_refs}}
            flags = [x for ref in env_refs for x in ("-e", f"{ref}=${{{ref}}}")]
            # gemini mcp add [options] <name> <commandOrUrl> [args...]: its parser takes -e/-s/-t/-H/--trust
            # anywhere before "--", and binds <commandOrUrl> before it, so "--" goes after the command.
            out["command"] = shlex.join(["gemini", "mcp", "add", *scope_flag, *flags, name, argv[0],
                                         *(["--", *argv[1:]] if argv[1:] else [])])
        else:
            out["entry"] = {"httpUrl": url,
                            **({"headers": {"Authorization": bearer(f"${{{token_env}}}")}} if token_env else {})}
            header = ["-H", f"Authorization: Bearer ${{{token_env}}}"] if token_env else []
            out["command"] = shlex.join(["gemini", "mcp", "add", *scope_flag, "-t", "http", *header, name, url])
        notes.append("Gemini CLI expands $VAR and ${VAR} in settings.json, and hides other *TOKEN*/*KEY* variables "
                     "from servers unless listed in env.")
    elif client == "windsurf":
        if transport == "stdio":
            out["entry"] = {"command": argv[0], "args": argv[1:], "env": {ref: f"${{env:{ref}}}" for ref in env_refs}}
        else:
            out["entry"] = {"serverUrl": url,
                            **({"headers": {"Authorization": bearer(f"${{env:{token_env}}}")}} if token_env else {})}
        notes.append("Paste it under mcpServers in ~/.codeium/windsurf/mcp_config.json (Windsurf expands "
                     "${env:VAR}). Printed only: Windsurf's documentation is moving to Devin's.")
    elif client == "goose":
        out["format"], out["key_path"] = "yaml", ["extensions", name]
        if transport == "stdio":
            out["entry"] = {"type": "stdio", "name": name, "enabled": True, "cmd": argv[0], "args": argv[1:],
                            "env_keys": env_refs, "timeout": 300}
        else:
            out["entry"] = {"type": "streamable_http", "name": name, "enabled": True, "uri": url,
                            "env_keys": [token_env] if token_env else [], "timeout": 300}
            if token_env:
                notes.append(f"Goose's documentation doesn't say headers expand variables: add the header "
                             f"'Authorization: Bearer <{token_env}>' with goose configure.")
        lines = ["extensions:", f"  {_yaml_string(name)}:"]
        for key, value in out["entry"].items():
            if isinstance(value, bool):
                shown = "true" if value else "false"
            elif isinstance(value, int):
                shown = str(value)
            elif isinstance(value, list):
                shown = "[" + ", ".join(_yaml_string(v) for v in value) + "]"
            else:
                shown = _yaml_string(value)
            lines.append(f"    {key}: {shown}")
        out["text"] = "\n".join(lines) + "\n"
        notes.append("Add it under extensions: in ~/.config/goose/config.yaml (Windows: %APPDATA%\\Block\\goose\\"
                     "config\\config.yaml); env_keys names variables Goose reads from its environment or secret "
                     "store. Printed only.")
    elif client == "agent-sdk":
        out["format"], out["key_path"] = "text", ["mcp_servers", name]
        if transport == "stdio":
            out["entry"] = {"type": "stdio", "command": argv[0], "args": argv[1:],
                            "env": {r: f"${{{r}}}" for r in env_refs}}
            py_env = "{" + ", ".join(f"{json.dumps(r)}: os.environ[{json.dumps(r)}]" for r in env_refs) + "}"
            ts_env = "{ " + ", ".join(f"{r}: process.env.{r}!" for r in env_refs) + " }"
            py_entry = (f'{{"type": "stdio", "command": {json.dumps(argv[0])}, "args": {json.dumps(argv[1:])}, '
                        f'"env": {py_env}}}')
            ts_entry = f"{{ command: {json.dumps(argv[0])}, args: {json.dumps(argv[1:])}, env: {ts_env} }}"
        else:
            out["entry"] = {"type": "http", "url": url,
                            **({"headers": {"Authorization": bearer(f"${{{token_env}}}")}} if token_env else {})}
            py_headers = (f', "headers": {{"Authorization": "Bearer " + os.environ[{json.dumps(token_env)}]}}'
                          if token_env else "")
            ts_headers = f", headers: {{ Authorization: `Bearer ${{process.env.{token_env}}}` }}" if token_env else ""
            py_entry = f'{{"type": "http", "url": {json.dumps(url)}{py_headers}}}'
            ts_entry = f'{{ type: "http", url: {json.dumps(url)}{ts_headers} }}'
        out["text"] = ("# Python (claude-agent-sdk)\nimport os\nfrom claude_agent_sdk import ClaudeAgentOptions\n\n"
                       f"options = ClaudeAgentOptions(mcp_servers={{{json.dumps(name)}: {py_entry}}})\n\n"
                       "// TypeScript (@anthropic-ai/claude-agent-sdk)\n"
                       f"const options = {{ mcpServers: {{ {json.dumps(name)}: {ts_entry} }} }};\n")
        notes.append("Secrets come from the program's own environment (os.environ / process.env), never written in.")
    elif client == "json":  # the generic mcpServers object
        if transport == "stdio":
            out["entry"] = {"command": argv[0], "args": argv[1:], "env": {ref: f"${{{ref}}}" for ref in env_refs}}
        else:
            out["entry"] = {"type": "http", "url": url,
                            **({"headers": {"Authorization": bearer(f"${{{token_env}}}")}} if token_env else {})}
        notes.append("The generic mcpServers form: check how your client references environment variables "
                     "(${VAR} here) before pasting it.")
    if out["format"] == "json":
        document = _nest(out["key_path"], out["entry"])
        document.update(out["extra"])
        out["text"] = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    return out


def _nest(key_path: list, entry) -> dict:
    document: dict = {}
    node = document
    for key in key_path[:-1]:
        node = node.setdefault(key, {})
    node[key_path[-1]] = entry
    return document


# ---------------------------------------------------------------------------- plan/write --


#: POSIX: walk the target one directory at a time (dir_fd + O_NOFOLLOW), so no link is followed
#: even if one is swapped in between the check and the write. Elsewhere: a lexical check of every
#: component before and after creating the folders, and the folder's real path checked after.
_WALK = (os.name != "nt" and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")
         and all(f in os.supports_dir_fd for f in (os.open, os.mkdir, os.rename, os.stat, os.unlink)))
_LINK_ERRORS = {errno.ELOOP, errno.ENOTDIR, getattr(errno, "EMLINK", errno.ELOOP), getattr(errno, "EFTYPE", errno.ELOOP)}


def _link_refusal(path: str, component: str) -> InstallError:
    if os.path.abspath(component) == os.path.abspath(path):
        return InstallError("target_refused", f"{path} is a symbolic link; edit it by hand (or point the link "
                                              "elsewhere) so its target isn't rewritten", {"path": path})
    return InstallError("target_refused", f"{component} is a symbolic link (or not a directory); refusing to write "
                                          f"{path} through it, since a link in the path can send the entry anywhere: "
                                          "replace it with a real directory or edit the file by hand",
                        {"path": path, "component": component})


def _parts(path: str, root: str | None):
    """``(root, [components below it])``; a path that isn't below its root is refused."""
    if root is None:
        home = os.path.expanduser("~")
        root = home if _below(path, home) else os.path.dirname(os.path.dirname(os.path.abspath(path)))
    if not _below(path, root):
        raise InstallError("target_refused", f"refusing to write {path}: it isn't inside {root}", {"path": path})
    root = os.path.abspath(root)
    return root, os.path.relpath(os.path.abspath(path), root).split(os.sep)


def _check_components(path: str, root: str | None) -> None:
    """Refuse when any component below ``root`` is a link (or a junction), or a parent isn't a directory."""
    root, parts = _parts(path, root)
    current = root
    for index, part in enumerate(parts):
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return
        reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(info.st_mode) or reparse:
            raise _link_refusal(path, current)
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise _link_refusal(path, current)
        if index == len(parts) - 1 and not stat.S_ISREG(info.st_mode):
            raise InstallError("target_refused", f"{path} isn't a regular file", {"path": path})


def _open_folder(path: str, root: str | None, *, create: bool, mode: int = 0o777):
    """POSIX: a directory fd for ``path``'s folder, reached from ``root`` without following a link
    (None when it doesn't exist and ``create`` is false). The caller closes it."""
    root, parts = _parts(path, root)
    if create:
        os.makedirs(root, mode=mode, exist_ok=True)
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        if create:
            raise
        return None
    current = root
    try:
        for part in parts[:-1]:
            current = os.path.join(current, part)
            if create:
                try:
                    os.mkdir(part, mode, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if create:
                    raise
                os.close(fd)
                return None
            except OSError as exc:
                if exc.errno in _LINK_ERRORS:
                    raise _link_refusal(path, current) from None
                raise
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read(path: str, root: str | None = None):
    _check_components(path, root)
    if not _WALK:
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            return None
    folder = _open_folder(path, root, create=False)
    if folder is None:
        return None
    try:
        try:
            fd = os.open(os.path.basename(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in _LINK_ERRORS:
                raise _link_refusal(path, path) from None
            raise
        with os.fdopen(fd, encoding="utf-8") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise InstallError("target_refused", f"{path} isn't a regular file", {"path": path})
            return fh.read()
    finally:
        os.close(folder)


class _NotJson(ValueError):
    pass


def _not_json(constant):
    raise _NotJson(f"{constant} isn't JSON")


def _merge_json(old: str | None, emitted: dict, force: bool, path: str):
    numbers: list = []  # every number keeps its own text: 1e999 stays 1e999, never Infinity

    def keep(raw: str) -> str:
        numbers.append(raw)
        return f"@@number-{nonce}-{len(numbers) - 1}@@"

    nonce = os.urandom(8).hex()
    if old is None or not old.strip():
        document: dict = {}
    else:
        try:
            document = json.loads(old, parse_float=keep, parse_int=keep, parse_constant=_not_json)
        except ValueError as exc:
            raise InstallError("unreadable", f"{path} isn't plain JSON ({exc}; comments aren't supported): fix it "
                                             "or paste the entry by hand", {"path": path}) from None
        if not isinstance(document, dict):
            raise InstallError("unreadable", f"{path} isn't a JSON object", {"path": path})
    node = document
    for key in emitted["key_path"][:-1]:
        child = node.setdefault(key, {})
        if not isinstance(child, dict):
            raise InstallError("unreadable", f"{path}: {key} isn't an object", {"path": path})
        node = child
    key = emitted["key_path"][-1]
    existing = node.get(key)
    if existing is not None and existing != emitted["entry"] and not force:
        raise InstallError("conflict", f"{path} already has a different server called {emitted['name']!r}; pass "
                                       "--force to replace it (the old file is kept as .bak)",
                           {"path": path, "name": emitted["name"]})
    node[key] = emitted["entry"]
    for top, items in (emitted.get("extra") or {}).items():
        current = document.get(top)
        if current is None:
            document[top] = list(items)
            continue
        if not isinstance(current, list):
            raise InstallError("unreadable", f"{path}: {top} isn't a list", {"path": path})
        by_id = {item.get("id"): i for i, item in enumerate(current) if isinstance(item, dict)}
        for item in items:
            index = by_id.get(item["id"])
            if index is None:
                current.append(item)
            elif current[index] != item and not force:
                raise InstallError("conflict", f"{path} already has a different input {item['id']!r}; pass --force",
                                   {"path": path})
            else:
                current[index] = item
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    if _SURROGATE.search(text):  # a lone \\ud800 escape in the old file: keep it escaped
        text = json.dumps(document, indent=2, ensure_ascii=True) + "\n"
    if numbers:
        text = re.sub(f'"@@number-{nonce}-([0-9]+)@@"', lambda m: numbers[int(m.group(1))], text)
    return text


_TOML_HEADER = re.compile(r"^[ \t]{0,64}\[([^\]\[]{1,1024})\][ \t]{0,64}(?:#.*)?$")  # linear: no overlapping runs


def _toml_section_span(text: str, name: str):
    """``(start, end)`` of the ``[mcp_servers.NAME]`` table and its subtables, by lines, or None."""
    own = {f"mcp_servers.{name}", f'mcp_servers."{name}"'}
    lines = text.splitlines(keepends=True)
    start = end = None
    offset = 0
    for line in lines:
        match = _TOML_HEADER.match(line)
        if match:
            header = match.group(1).replace(" ", "").replace("\t", "")
            mine = header in own or any(header.startswith(o + ".") for o in own)
            if start is None and mine:
                start = offset
            elif start is not None and end is None and not mine:
                end = offset
        offset += len(line)
    if start is None:
        return None
    return start, (end if end is not None else len(text))


try:
    import tomllib as _tomllib  # noqa: F401 - Python 3.11+
    _HAS_TOMLLIB = True
except ImportError:  # Python 3.10: TOML is printed, never merged by hand
    _HAS_TOMLLIB = False


def _merge_toml(old: str | None, emitted: dict, force: bool, path: str):
    try:
        import tomllib
    except ImportError:  # Python 3.10
        raise InstallError("unreadable", "merging TOML safely needs Python 3.11 or newer: paste the table into "
                                          f"{path} by hand", {"path": path}) from None
    old = old or ""
    try:
        parsed = tomllib.loads(old)
    except tomllib.TOMLDecodeError as exc:
        raise InstallError("unreadable", f"{path} isn't valid TOML ({exc}): fix it first", {"path": path}) from None
    name = emitted["name"]
    servers = parsed.get("mcp_servers")
    existing = servers.get(name) if isinstance(servers, dict) else None
    if existing == emitted["entry"]:
        return old
    if existing is not None and not force:
        raise InstallError("conflict", f"{path} already has a different [mcp_servers.{name}]; pass --force to replace "
                                       "it (the old file is kept as .bak)", {"path": path, "name": name})
    base = old
    if existing is not None:
        span = _toml_section_span(old, name)
        if span is None:  # defined inline or with dotted keys: not a table this module can lift out
            raise InstallError("unreadable", f"{path} defines {name} in a form that can't be replaced safely: edit "
                                              "it by hand", {"path": path})
        base = old[:span[0]] + old[span[1]:]
    if base and not base.endswith("\n"):
        base += "\n"
    new = base + ("\n" if base.strip() else "") + emitted["text"]
    try:  # verify: our table is exactly the entry, and nothing else changed
        reparsed = tomllib.loads(new)
    except tomllib.TOMLDecodeError:
        raise InstallError("unreadable", f"{path} can't be merged safely (the result wouldn't parse): add the table "
                                          "by hand", {"path": path}) from None
    if reparsed.get("mcp_servers", {}).get(name) != emitted["entry"]:
        raise InstallError("unreadable", f"{path} can't be merged safely: add the table by hand", {"path": path})
    before = {k: v for k, v in parsed.items()}
    after = {k: v for k, v in reparsed.items()}
    for document in (before, after):
        if isinstance(document.get("mcp_servers"), dict):
            document["mcp_servers"] = {k: v for k, v in document["mcp_servers"].items() if k != name}
            if not document["mcp_servers"]:
                document.pop("mcp_servers")
    if before != after:
        raise InstallError("unreadable", f"{path} can't be merged safely (other settings would change): add the "
                                          "table by hand", {"path": path})
    return new


def _inside(path: str, folder: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(folder)
    return real == base or real.startswith(base.rstrip(os.sep) + os.sep)


def plan(emitted: dict, *, force: bool = False, forbidden=()) -> dict:
    """What writing ``emitted`` would do: ``{"client", "path", "changed", "text", "old", "backup",
    "note"}``. Nothing is written. Raises :class:`InstallError` (``conflict``, ``target_refused``,
    ``unreadable``, ``unsupported``)."""
    path = emitted.get("path")
    out = {"client": emitted["client"], "path": path, "changed": False, "text": None, "old": None, "backup": None,
           "note": None, "scope": emitted.get("scope"), "root": emitted.get("root")}
    if path is None:
        out["note"] = " ".join(emitted.get("notes") or []) or f"{emitted['client']}: printed only"
        return out
    for folder in forbidden:
        if _inside(path, folder):
            raise InstallError("target_refused", f"refusing to write {path}: it is inside {folder} (installed "
                                                 "packages); run the command from your project directory",
                               {"path": path})
    if emitted["format"] == "toml" and not _HAS_TOMLLIB:
        out["path"] = None
        out["note"] = (f"{emitted['client']}: printed only on this Python (merging TOML safely needs tomllib, Python "
                       f"3.11+): paste the table into {path}")
        return out
    old = _read(path, emitted.get("root"))
    if emitted["format"] == "toml":
        new = _merge_toml(old, emitted, force, path)
    else:
        new = _merge_json(old, emitted, force, path)
    out.update({"text": new, "old": old, "changed": new != old,
                "backup": path + ".bak" if old is not None and new != old else None})
    return out


def write(planned: dict, *, forbidden=(), private: bool | None = None) -> dict:
    """Carry out a :func:`plan`: keep the old file as ``.bak``, write the new one atomically (a
    temporary file in the same directory, renamed over it). User-level files (``private``,
    default: the plan's scope is user) are mode 0600; an existing file keeps its mode. Idempotent:
    an unchanged plan writes nothing. On POSIX the folders are opened one by one from the plan's
    root with O_NOFOLLOW, so a link anywhere in the path (even one swapped in after the plan) is
    refused (``target_refused``), never written through."""
    result = dict(planned)
    result["written"] = False
    path = planned.get("path")
    if not path or not planned.get("changed"):
        return result
    for folder in forbidden:
        if _inside(path, folder):
            raise InstallError("target_refused", f"refusing to write {path}: it is inside {folder}", {"path": path})
    private = (planned.get("scope") == "user") if private is None else private
    root = planned.get("root")
    folder_mode = 0o700 if private else 0o777
    _check_components(path, root)
    name = os.path.basename(path)
    backup = planned.get("old") is not None and planned.get("backup")
    if _WALK:
        folder = _open_folder(path, root, create=True, mode=folder_mode)
        try:
            try:
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                info = None
            if info is not None and stat.S_ISLNK(info.st_mode):
                raise _link_refusal(path, path)
            if info is not None and not stat.S_ISREG(info.st_mode):
                raise InstallError("target_refused", f"{path} isn't a regular file", {"path": path})
            mode = 0o600 if private else (stat.S_IMODE(info.st_mode) if info is not None else 0o644)
            if backup:
                _atomic(name + ".bak", planned["old"], 0o600 if private else mode, folder)
            _atomic(name, planned["text"], mode, folder)
        finally:
            os.close(folder)
    else:
        folder = os.path.dirname(path) or "."
        os.makedirs(folder, mode=folder_mode, exist_ok=True)
        _check_components(path, root)  # again, now that the folders exist
        real_root = os.path.realpath(_parts(path, root)[0])
        if not _inside(folder, real_root):
            raise _link_refusal(path, folder)
        try:
            existing_mode = stat.S_IMODE(os.lstat(path).st_mode)
        except FileNotFoundError:
            existing_mode = None
        mode = 0o600 if private else (existing_mode if existing_mode is not None else 0o644)
        if backup:
            _atomic(os.path.join(folder, name + ".bak"), planned["old"], mode if not private else 0o600)
        _atomic(path, planned["text"], mode)
    result["written"] = True
    return result


def _atomic(path: str, text: str, mode: int, folder_fd: int | None = None) -> None:
    """Write ``text`` to a fresh temporary file beside ``path`` and rename it over ``path`` (with
    ``folder_fd``, ``path`` is a name inside that directory). The rename replaces a link, never
    writes through one."""
    folder = os.path.dirname(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for _ in range(16):
        temp = os.path.join(folder, f".{os.path.basename(path)}.{os.getpid()}.{os.urandom(6).hex()}.tmp")
        try:
            fd = (os.open(temp, flags, mode, dir_fd=folder_fd) if folder_fd is not None
                  else os.open(temp, flags, mode))
            break
        except FileExistsError:
            continue
    else:
        raise InstallError("target_refused", f"can't create a temporary file beside {path}", {"path": path})
    at = {"dir_fd": folder_fd} if folder_fd is not None else {}
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            if os.name != "nt":
                os.fchmod(fh.fileno(), mode)
            fh.write(text)
        if folder_fd is not None:
            os.replace(temp, path, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
        else:
            os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp, **at)
        except OSError:
            pass
        raise
