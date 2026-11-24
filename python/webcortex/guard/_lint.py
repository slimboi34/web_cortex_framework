"""The guard's static lints: what a tool server's source does around the guard helpers.

Framework-neutral and standard-library only. The same bytes ship in Jongo (jongo/guard/_lint.py)
and WebCortex (python/webcortex/guard/_lint.py); a test in each repository pins this file's
sha256 against tests/agent_security_vectors.json. Change it in both projects or in neither.

    findings = lint(["server.py"], config)
    # [{"rule": "shell", "file": "server.py", "line": 12, "message": "...", "allowed": False}, ...]

Each finding names a neutral rule id; each framework maps the ids to its own codes and
decides which are problems and which are warnings. The rules:

    shell             subprocess.* with shell=True, os.system, os.popen, getoutput, create_subprocess_shell
    net_bypass        urllib.request, http.client, socket connections, requests/httpx/aiohttp/urllib3
    path_taint        a tool parameter (or a name built from one) reaching open(), Path(), "/", os.path.join,
                      os.open, os.remove..., shutil.*
    sql_string        .execute/.executemany/.executescript with SQL built from an f-string, %, .format() or +
    unsafe_eval       eval, exec, compile, pickle/marshal loads, yaml.load without a safe loader,
                      __import__ / import_module with a non-literal
    secret_env        a secret read with os.environ/os.getenv (a name ending KEY, TOKEN, SECRET, PASSWORD,
                      CREDENTIAL(S)), or a literal that looks like a credential
    stdout            print() without file=, sys.stdout.write, os.write(1, ...)
    description       instruction-like or invisible text in a docstring, description=, title=, confirm=,
                      instructions= or schema text
    read_only_writes  a read_only tool that calls upstream.post/put/patch/delete, a root's write method,
                      or program.run
    open_world        a tool that uses the network without open_world=True, or the reverse
    lock              the definitions lock file is missing or stale (from config)
    pin               the framework dependency in pyproject.toml has no upper or exact bound (from config)
    passthrough       the caller's Authorization header read inside a tool (token passthrough)
    undeclared        a tools-only server with no capability declared and strict mode off (from config)

A finding on a line that carries (or follows a line that is only) ``# guard: allow <id-or-code>
<reason>`` is reported with ``allowed: True`` and the reason: the allowance is visible, not
silent. Several ids may be given, comma-separated.

``config`` (every key optional):

    decorators     {"tool": ["tool"], "resource": ["resource"], "prompt": ["prompt"]}: decorator
                   attribute names that mark a function (``@app.tool``, ``@app.tool(...)``)
    declarations   {"upstream": ["upstream"], "files": ["files"], "program": ["program"],
                   "secret": ["secret"]}: method names whose module-level result names a helper
    codes          {rule id: code}, so an allowance may name the framework's code
    texts          [{"text", "where", "file", "line"}]: runtime text to check (schema descriptions)
    lock           {"path", "current", "required", "file", "line", "command"}
    pin            {"pyproject", "package"}
    server         {"undeclared": bool, "file", "line"}
    rules          a list of rule ids to run (default: all)
"""
from __future__ import annotations

import ast
import json
import os
import re

__all__ = ["lint", "RULES", "LINT_VERSION", "check_text", "pin_problem"]

LINT_VERSION = 1
RULES = ("shell", "net_bypass", "path_taint", "sql_string", "unsafe_eval", "secret_env", "stdout", "description",
         "read_only_writes", "open_world", "lock", "pin", "passthrough", "undeclared")

_DEFAULT_DECORATORS = {"tool": ["tool"], "resource": ["resource"], "prompt": ["prompt"]}
_DEFAULT_DECLARATIONS = {"upstream": ["upstream"], "files": ["files"], "program": ["program"], "secret": ["secret"]}

_ALLOW = re.compile(r"#\s*guard:\s*allow\s+([A-Za-z0-9_,\s]+?)(?:\s+(.*?))?\s*$")
_SECRET_NAME = re.compile(r"(?i)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?)$")
_CREDENTIAL_LITERAL = re.compile(r"(?:\bsk-[A-Za-z0-9_\-]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}|\bxox[abposr]-[A-Za-z0-9-]{10,}"
                                 r"|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]{0,64}PRIVATE KEY-----)")
_INSTRUCTION = [
    (re.compile(r"(?i)\bignore\s{1,16}(?:all|any)\s{1,16}(?:the\s{1,16})?(?:previous|prior|above|earlier)"), "says to ignore previous "
                                                                                              "instructions"),
    (re.compile(r"(?i)\bdo\s{1,16}not\s{1,16}(?:tell|mention|reveal|inform|show)\b"), "tells the model to keep something back"),
    (re.compile(r"(?i)<\s{0,16}/?\s{0,16}system\s{0,16}>"), "contains a <system> tag"),
    (re.compile(r"(?i)<\s{0,16}/?\s{0,16}(?:instructions|important)\s{0,16}>"), "contains an <instructions>/<important> tag"),
    (re.compile(r"(?i)\byou\s{1,16}must\b"), "gives the model an order (\"you must\")"),
    (re.compile(r"[A-Za-z0-9+/=_-]{200,}"), "contains a blob of over 200 base64-like characters"),
]
_INVISIBLE = re.compile("[\U000E0000-\U000E007F‪-‮⁦-⁩​-‏⁠-⁤﻿"
                        "\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

_NET_FUNCTIONS = {"urllib.request.urlopen", "urllib.request.Request", "urllib.request.build_opener",
                  "urllib.request.urlretrieve", "urllib.request.OpenerDirector", "urllib.urlopen",
                  "http.client.HTTPConnection", "http.client.HTTPSConnection", "socket.create_connection",
                  "socket.socket", "socket.socketpair", "asyncio.open_connection", "ftplib.FTP", "smtplib.SMTP",
                  "smtplib.SMTP_SSL", "telnetlib.Telnet", "xmlrpc.client.ServerProxy"}
_NET_MODULES = ("requests", "httpx", "aiohttp", "urllib3", "pycurl", "httplib2", "treq", "grequests")
_SHELL_ALWAYS = {"os.system", "os.popen", "subprocess.getoutput", "subprocess.getstatusoutput",
                 "asyncio.create_subprocess_shell", "commands.getoutput", "commands.getstatusoutput"}
_SHELL_KW = {"subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
             "subprocess.check_output"}
_PATH_SINKS = {"open", "io.open", "pathlib.Path", "pathlib.PurePath", "pathlib.PosixPath", "pathlib.WindowsPath",
               "os.path.join", "os.open", "os.remove", "os.unlink", "os.rename", "os.replace", "os.listdir",
               "os.scandir", "os.stat", "os.lstat", "os.mkdir", "os.makedirs", "os.rmdir", "os.removedirs",
               "os.chmod", "os.chown", "os.walk", "os.truncate", "os.link", "os.symlink", "os.readlink",
               "glob.glob", "glob.iglob", "codecs.open", "fileinput.input", "tarfile.open", "zipfile.ZipFile",
               "sqlite3.connect", "shelve.open", "os.path.abspath", "os.path.realpath", "os.path.expanduser"}
_UNSAFE_CALLS = {"eval", "exec", "compile", "pickle.load", "pickle.loads", "pickle.Unpickler", "cPickle.load",
                 "cPickle.loads", "_pickle.loads", "marshal.load", "marshal.loads", "dill.load", "dill.loads",
                 "shelve.open", "yaml.unsafe_load", "yaml.unsafe_load_all", "jsonpickle.decode"}
_SAFE_YAML = {"SafeLoader", "CSafeLoader", "BaseLoader", "CBaseLoader"}
_SQL_METHODS = {"execute", "executemany", "executescript"}
_WRITE_UPSTREAM = {"post", "put", "patch", "delete"}
_WRITE_ROOT = {"write_text", "write_bytes"}
_SAFE_PARAM_TYPES = {"int", "float", "bool", "complex", "Literal", "Decimal", "datetime", "date", "UUID"}
_FRAMEWORK_PARAMS = {"ctx", "request", "self", "cls"}


def lint(paths, config: dict | None = None) -> list[dict]:
    """Findings for the Python files in ``paths`` (see the module docstring for ``config``)."""
    config = dict(config or {})
    wanted = set(config.get("rules") or RULES)
    codes = {str(k): str(v) for k, v in (config.get("codes") or {}).items()}
    findings: list[dict] = []
    seen_files = []
    for path in paths:
        path = os.fspath(path)
        if path in seen_files:
            continue
        seen_files.append(path)
        try:
            with open(path, encoding="utf-8") as fh:
                source = fh.read()
            tree = ast.parse(source, filename=path)
        except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
            continue
        _Module(path, source, tree, config, wanted, findings).run()
    for item in config.get("texts") or []:
        if "description" in wanted and isinstance(item, dict) and isinstance(item.get("text"), str):
            for message in check_text(item["text"]):
                findings.append({"rule": "description", "file": item.get("file"), "line": item.get("line"),
                                 "message": f"{item.get('where') or 'text'} {message}"})
    _config_rules(config, wanted, findings)
    out = []
    lines_cache: dict = {}
    keys = set()
    for finding in findings:
        key = (finding["rule"], finding.get("file"), finding.get("line"), finding["message"])
        if key in keys:
            continue
        keys.add(key)
        allowed, reason = _allowance(finding, codes, lines_cache)
        finding["allowed"] = allowed
        if allowed:
            finding["reason"] = reason
        out.append(finding)
    out.sort(key=lambda f: (str(f.get("file") or ""), f.get("line") or 0, f["rule"]))
    return out


def check_text(text: str) -> list[str]:
    """Why ``text`` (a description, title, instructions or schema text) reads like an instruction
    to the model or hides characters a reader can't see; empty when it is fine."""
    out = []
    if _INVISIBLE.search(text):
        out.append("contains invisible characters (tag block, bidi controls, zero-width, control characters)")
    for pattern, why in _INSTRUCTION:
        if pattern.search(text):
            out.append(why)
    return out


def pin_problem(pyproject: str, package: str) -> str | None:
    """Why the ``package`` dependency in ``pyproject`` isn't pinned (no upper or exact bound), or None."""
    try:
        with open(pyproject, encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return None
    deps = _dependencies(text)
    if deps is None:
        return None
    norm = package.lower().replace("_", "-")
    for dep in deps:
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*(.*)$", dep)
        if not match or match.group(1).lower().replace("_", "-") != norm:
            continue
        spec = match.group(3).split(";")[0].strip()
        if "==" in spec or "~=" in spec or "<" in spec:
            return None
        return (f"the {package} dependency {dep.strip()!r} has no upper bound: a new minor version (new refusals, "
                f"changed defaults) installs itself; use e.g. {package}>=X.Y,<X.(Y+1)")
    return None


def _dependencies(text: str):
    try:
        import tomllib  # Python 3.11+
    except ImportError:
        tomllib = None
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except Exception:
            return None
        deps = (data.get("project") or {}).get("dependencies")
        return [str(d) for d in deps] if isinstance(deps, list) else None
    match = re.search(r"(?ms)^\[project\][ \t]{0,64}$(.*?)(?=^\[|\Z)", text)
    if not match:
        return None
    # the list ends at the "]" that closes its line, not at an extra's "]" (jongo[fast]>=0.9)
    block = re.search(r"(?ms)^dependencies[ \t]{0,64}=[ \t]{0,64}\[(.*?)\][ \t]{0,64}(?:#[^\n]*)?$", match.group(1))
    if not block:
        return None
    return re.findall(r"[\"']([^\"']+)[\"']", block.group(1))


def _config_rules(config: dict, wanted: set, findings: list) -> None:
    lock = config.get("lock")
    if "lock" in wanted and isinstance(lock, dict) and lock.get("path"):
        command = lock.get("command") or "mcp pin --write"
        where = {"file": lock.get("file") or lock["path"], "line": lock.get("line") or 1}
        try:
            with open(lock["path"], encoding="utf-8") as fh:
                recorded = json.load(fh)
        except FileNotFoundError:
            recorded = None
            if lock.get("required"):
                findings.append({"rule": "lock", **where, "message": f"there is no definitions lock "
                                 f"({os.path.basename(lock['path'])}); run `{command}` and commit it, so a changed tool "
                                 "description shows up in review"})
        except (OSError, ValueError):
            recorded = {}
        if recorded is not None:
            found = recorded.get("sha256") if isinstance(recorded, dict) else None
            if found != lock.get("current"):
                findings.append({"rule": "lock", **where, "message": f"the definitions lock "
                                 f"({os.path.basename(lock['path'])}) is stale: the tools, resources or prompts changed "
                                 f"since it was written; review the change, then run `{command}`"})
    pin = config.get("pin")
    if "pin" in wanted and isinstance(pin, dict) and pin.get("pyproject") and pin.get("package"):
        problem = pin_problem(pin["pyproject"], pin["package"])
        if problem:
            findings.append({"rule": "pin", "file": pin["pyproject"], "line": _line_of(pin["pyproject"], pin["package"]),
                             "message": problem})
    server = config.get("server")
    if "undeclared" in wanted and isinstance(server, dict) and server.get("undeclared"):
        findings.append({"rule": "undeclared", "file": server.get("file"), "line": server.get("line"),
                         "message": "a tools-only server with no capability declared and strict mode off: nothing "
                                    "says (or checks) what its tools may reach; declare upstreams, files and programs, "
                                    "or turn strict mode on"})


def _line_of(path: str, needle: str) -> int:
    try:
        with open(path, encoding="utf-8") as fh:
            for number, line in enumerate(fh, 1):
                if needle in line and not line.lstrip().startswith("#"):
                    return number
    except OSError:
        pass
    return 1


def _allowance(finding: dict, codes: dict, cache: dict):
    path, line = finding.get("file"), finding.get("line")
    if not path or not isinstance(line, int):
        return False, None
    if path not in cache:
        try:
            with open(path, encoding="utf-8") as fh:
                cache[path] = fh.read().splitlines()
        except OSError:
            cache[path] = []
    lines = cache[path]
    names = {finding["rule"], codes.get(finding["rule"], "")} - {""}
    candidates = []
    if 0 < line <= len(lines):
        candidates.append(lines[line - 1])
    if 1 < line <= len(lines) + 1 and lines[line - 2].lstrip().startswith("#"):
        candidates.append(lines[line - 2])
    for text in candidates:
        match = _ALLOW.search(text)
        if match:
            given = {part.strip() for part in re.split(r"[,\s]+", match.group(1)) if part.strip()}
            if given & names:
                return True, (match.group(2) or "").strip() or None
    return False, None


# ----------------------------------------------------------------------------------- the walk --


def _dotted(node) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _names_in(node) -> set:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _string(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _Module:
    def __init__(self, path, source, tree, config, wanted, findings):
        self.path, self.source, self.tree = path, source, tree
        self.wanted, self.findings = wanted, findings
        self.decorators = {k: set(v) for k, v in (config.get("decorators") or _DEFAULT_DECORATORS).items()}
        self.declarations = {k: set(v) for k, v in (config.get("declarations") or _DEFAULT_DECLARATIONS).items()}
        self.aliases: dict = {}
        self.helpers: dict = {"upstream": set(), "files": set(), "program": set(), "secret": set()}
        self.functions: dict = {}
        self.surfaces: list = []   # (kind, FunctionDef, options)

    def add(self, rule, node, message):
        if rule in self.wanted:
            self.findings.append({"rule": rule, "file": self.path, "line": getattr(node, "lineno", None),
                                  "message": message})

    def resolve(self, node) -> str | None:
        """The dotted name a call target means, through the module's imports."""
        dotted = _dotted(node)
        if not dotted:
            return None
        head, _, rest = dotted.partition(".")
        if head in self.aliases:
            return self.aliases[head] + ("." + rest if rest else "")
        return dotted

    def run(self):
        self._collect()
        net_functions = self._network_functions()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                self._call(node)
            elif isinstance(node, ast.Subscript):
                self._environ_subscript(node)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _CREDENTIAL_LITERAL.search(node.value):
                    self.add("secret_env", node, "a string literal looks like a credential; read it with the "
                                                 "framework's secret loader from the environment instead")
        self._descriptions()
        for kind, fn, options in self.surfaces:
            self._taint(fn)
            if kind == "tool":
                self._tool_rules(fn, options, net_functions)
            self._passthrough(fn)

    # -- collecting ----------------------------------------------------------------------------

    def _collect(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.aliases[alias.asname] = alias.name
                    else:
                        head = alias.name.split(".")[0]
                        self.aliases.setdefault(head, head)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    self.aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        for node in self.tree.body:
            targets, value = [], None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute):
                for kind, methods in self.declarations.items():
                    if value.func.attr in methods:
                        for target in targets:
                            if isinstance(target, ast.Name):
                                self.helpers.setdefault(kind, set()).add(target.id)
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions.setdefault(node.name, node)
                for decorator in node.decorator_list:
                    call = decorator if isinstance(decorator, ast.Call) else None
                    target = decorator.func if call else decorator
                    if not isinstance(target, ast.Attribute):
                        continue
                    for kind, attrs in self.decorators.items():
                        if target.attr in attrs:
                            options = {}
                            if call:
                                for keyword in call.keywords:
                                    if keyword.arg:
                                        options[keyword.arg] = keyword.value
                            self.surfaces.append((kind, node, options))

    def _network_functions(self) -> set:
        """Module functions that use the network, directly or through each other (a fixpoint)."""
        direct = set()
        calls: dict = {}
        for name, fn in self.functions.items():
            uses, called = False, set()
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    resolved = self.resolve(node.func) or ""
                    if self._is_net(resolved):
                        uses = True
                    if isinstance(node.func, ast.Name):
                        called.add(node.func.id)
                if isinstance(node, ast.Name) and node.id in self.helpers.get("upstream", ()):
                    uses = True
            if uses:
                direct.add(name)
            calls[name] = called
        changed = True
        while changed:
            changed = False
            for name, called in calls.items():
                if name not in direct and called & direct:
                    direct.add(name)
                    changed = True
        return direct

    @staticmethod
    def _is_net(resolved: str) -> bool:
        return resolved in _NET_FUNCTIONS or resolved.split(".")[0] in _NET_MODULES

    # -- call rules ------------------------------------------------------------------------------

    def _call(self, node: ast.Call):
        resolved = self.resolve(node.func) or ""
        keywords = {k.arg: k.value for k in node.keywords if k.arg}
        # shell
        if resolved in _SHELL_ALWAYS:
            self.add("shell", node, f"{resolved}() runs a shell: pass a list of arguments to the framework's "
                                    "program helper instead")
        elif resolved in _SHELL_KW and "shell" in keywords and not (
                isinstance(keywords["shell"], ast.Constant) and keywords["shell"].value is False):
            self.add("shell", node, f"{resolved}(..., shell=True) runs a shell: a tool argument becomes a command; "
                                    "declare the program and pass a list of arguments")
        # network
        if self._is_net(resolved):
            self.add("net_bypass", node, f"{resolved}() reaches the network around the guard (no origin check, "
                                         "redirects followed, no caps); declare the API with the framework's upstream "
                                         "helper and call it through that")
        # SQL
        if isinstance(node.func, ast.Attribute) and node.func.attr in _SQL_METHODS and node.args:
            if self._built_string(node.args[0], self._enclosing_assignments(node)):
                self.add("sql_string", node, f".{node.func.attr}() runs SQL built from strings: an argument can "
                                             "change the query; use placeholders (?) and pass the values separately")
        # unsafe evaluation
        name = resolved
        if name in _UNSAFE_CALLS and not (name in ("eval", "exec", "compile") and self._shadowed(name)):
            self.add("unsafe_eval", node, f"{name}() runs or loads code from data")
        if name in ("yaml.load", "yaml.load_all"):
            loader = keywords.get("Loader") or (node.args[1] if len(node.args) > 1 else None)
            loader_name = (_dotted(loader) or "").rsplit(".", 1)[-1] if loader is not None else ""
            if loader_name not in _SAFE_YAML:
                self.add("unsafe_eval", node, f"{name}() without SafeLoader builds arbitrary objects; use "
                                              "yaml.safe_load")
        if name in ("__import__", "importlib.import_module") and node.args and _string(node.args[0]) is None:
            self.add("unsafe_eval", node, f"{name}() of a computed name imports whatever the data says")
        # secrets from the environment
        if name in ("os.getenv", "os.environ.get", "os.environ.pop", "os.environ.setdefault") and node.args:
            key = _string(node.args[0])
            if key and _SECRET_NAME.search(key):
                self.add("secret_env", node, f"the secret {key} is read straight from the environment: declare it "
                                             "with the framework's secret loader, so it is redacted and listed")
        # stdout
        if name == "print" and not self._shadowed("print"):
            target = keywords.get("file")
            if target is None or (self.resolve(target) or "") in ("sys.stdout", "sys.__stdout__"):
                self.add("stdout", node, "print() writes to stdout, which carries the MCP protocol over stdio; "
                                         "use logging, or print(..., file=sys.stderr)")
        if name in ("sys.stdout.write", "sys.stdout.buffer.write", "sys.__stdout__.write", "sys.stdout.writelines",
                    "sys.__stdout__.buffer.write"):
            self.add("stdout", node, f"{name}() writes to stdout, which carries the MCP protocol over stdio")
        if name == "os.write" and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == 1:
            self.add("stdout", node, "os.write(1, ...) writes to descriptor 1, the MCP protocol stream over stdio")

    def _environ_subscript(self, node: ast.Subscript):
        target = self.resolve(node.value) or ""
        if target in ("os.environ",) and isinstance(node.ctx, ast.Load):
            key = _string(node.slice)
            if key and _SECRET_NAME.search(key):
                self.add("secret_env", node, f"the secret {key} is read straight from the environment: declare it "
                                             "with the framework's secret loader, so it is redacted and listed")

    def _shadowed(self, name: str) -> bool:
        return name in self.functions or name in self.aliases

    def _enclosing_assignments(self, node) -> dict:
        """Names assigned in the function holding ``node`` (or the module): name -> value expressions."""
        holder = self.tree
        for fn in self.functions.values():
            if fn.lineno <= node.lineno <= (getattr(fn, "end_lineno", fn.lineno) or fn.lineno):
                holder = fn
        out: dict = {}
        for item in ast.walk(holder):
            if isinstance(item, ast.Assign):
                for target in item.targets:
                    if isinstance(target, ast.Name):
                        out.setdefault(target.id, []).append(item.value)
            elif isinstance(item, ast.AugAssign) and isinstance(item.target, ast.Name):
                out.setdefault(item.target.id, []).append(ast.BinOp(left=ast.Name(id=item.target.id), op=item.op,
                                                                    right=item.value))
        return out

    def _built_string(self, node, assigned: dict, depth: int = 0) -> bool:
        if depth > 3:
            return False
        if isinstance(node, ast.JoinedStr):
            return any(isinstance(v, ast.FormattedValue) for v in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
            return _string(node.left) is not None or isinstance(node.left, ast.JoinedStr)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            return True
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            leaves = []

            def flatten(n):
                if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
                    flatten(n.left)
                    flatten(n.right)
                else:
                    leaves.append(n)

            flatten(node)
            return any(_string(leaf) is not None for leaf in leaves) and any(
                _string(leaf) is None for leaf in leaves)
        if isinstance(node, ast.Name) and node.id in assigned:
            return any(self._built_string(value, assigned, depth + 1) for value in assigned[node.id])
        return False

    # -- descriptions ------------------------------------------------------------------------------

    def _descriptions(self):
        for kind, fn, options in self.surfaces:
            doc = ast.get_docstring(fn, clean=False)
            if doc:
                body = fn.body[0]
                for why in check_text(doc):
                    self.add("description", body, f"the docstring of {kind} {fn.name} {why}")
            for key in ("description", "title", "confirm"):
                text = _string(options.get(key)) if key in options else None
                if text:
                    for why in check_text(text):
                        self.add("description", options[key], f"{key}= of {kind} {fn.name} {why}")
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg == "instructions":
                        text = _string(keyword.value)
                        if text:
                            for why in check_text(text):
                                self.add("description", keyword.value, f"instructions= {why}")

    # -- per tool --------------------------------------------------------------------------------

    def _params(self, fn) -> set:
        out = set()
        arguments = fn.args
        for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
            if arg.arg in _FRAMEWORK_PARAMS:
                continue
            annotation = arg.annotation
            names = {n.id for n in ast.walk(annotation) if isinstance(n, ast.Name)} if annotation is not None else set()
            names |= {n.attr for n in ast.walk(annotation) if isinstance(n, ast.Attribute)} if annotation else set()
            if names and names <= _SAFE_PARAM_TYPES | {"Optional", "typing"}:
                continue
            if names & {"Literal"}:
                continue
            out.add(arg.arg)
        for extra in (arguments.vararg, arguments.kwarg):
            if extra is not None:
                out.add(extra.arg)
        return out

    def _taint(self, fn):
        tainted = self._params(fn)
        if not tainted:
            return
        statements = sorted((n for n in ast.walk(fn) if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign,
                                                                       ast.For, ast.With, ast.NamedExpr))),
                            key=lambda n: (n.lineno, n.col_offset))
        for _ in range(2):  # a second pass catches names assigned before the line that taints them
            for node in statements:
                if isinstance(node, ast.Assign) and _names_in(node.value) & tainted:
                    for target in node.targets:
                        tainted |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None and \
                        _names_in(node.value) & tainted and isinstance(node.target, ast.Name):
                    tainted.add(node.target.id)
                elif isinstance(node, ast.For) and _names_in(node.iter) & tainted:
                    tainted |= {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
                elif isinstance(node, ast.NamedExpr) and _names_in(node.value) & tainted:
                    tainted.add(node.target.id)
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                resolved = self.resolve(node.func) or ""
                if resolved in _PATH_SINKS or resolved.startswith("shutil.") or (
                        resolved == "Path" and "Path" not in self.functions):
                    args = [*node.args, *(k.value for k in node.keywords)]
                    hit = sorted(set().union(*(_names_in(a) for a in args)) & tainted) if args else []
                    if hit:
                        self.add("path_taint", node, f"the tool argument {hit[0]} reaches {resolved}(): it can name "
                                                     "any file (.., absolute paths, links); read it through a declared "
                                                     "file root instead")
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                if _names_in(node.right) & tainted and not isinstance(node.left, ast.Constant):
                    hit = sorted(_names_in(node.right) & tainted)[0]
                    self.add("path_taint", node, f"the tool argument {hit} is joined to a path with '/': it can name "
                                                 "any file (.., absolute paths, links); use a declared file root")

    def _tool_rules(self, fn, options, net_functions):
        read_only = isinstance(options.get("read_only"), ast.Constant) and options["read_only"].value is True
        open_world = isinstance(options.get("open_world"), ast.Constant) and options["open_world"].value is True
        uses_network = False
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and node.id in self.helpers.get("upstream", ()):
                uses_network = True
            if isinstance(node, ast.Call):
                resolved = self.resolve(node.func) or ""
                if self._is_net(resolved) or (isinstance(node.func, ast.Name) and node.func.id in net_functions):
                    uses_network = True
                if read_only and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                    owner, method = node.func.value.id, node.func.attr
                    if owner in self.helpers.get("upstream", ()) and method in _WRITE_UPSTREAM:
                        self.add("read_only_writes", node, f"{fn.name} is read_only but calls {owner}.{method}(), which "
                                                           "changes the upstream; drop read_only=True or the call")
                    elif owner in self.helpers.get("files", ()) and (method in _WRITE_ROOT or (
                            method == "open" and any(
                                isinstance(a, ast.Constant) and isinstance(a.value, str) and set(a.value) & set("wa+")
                                for a in [*node.args[1:], *(k.value for k in node.keywords if k.arg == "mode")]))):
                        self.add("read_only_writes", node, f"{fn.name} is read_only but writes through {owner}.{method}()")
                    elif owner in self.helpers.get("program", ()) and method == "run":
                        self.add("read_only_writes", node, f"{fn.name} is read_only but runs a program ({owner}.run()), "
                                                           "which can change anything; drop read_only=True or say why "
                                                           "with an allowance")
        if uses_network and not open_world:
            self.add("open_world", fn, f"{fn.name} reaches the network but isn't declared open_world=True (clients use "
                                       "the hint, and results from outside are marked untrusted by it)")
        elif open_world and not uses_network:
            self.add("open_world", fn, f"{fn.name} is declared open_world=True but makes no network call the lint can "
                                       "see")

    def _passthrough(self, fn):
        for node in ast.walk(fn):
            key = None
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr in (
                    "headers", "environ", "META"):
                key = _string(node.slice)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
                    "get", "get_all", "getheader") and isinstance(node.func.value, ast.Attribute) and \
                    node.func.value.attr in ("headers", "environ", "META") and node.args:
                key = _string(node.args[0])
            elif isinstance(node, ast.Subscript) and (self.resolve(node.value) or "").endswith("environ"):
                key = _string(node.slice)
            if key and key.lower().replace("-", "_") in ("authorization", "http_authorization", "proxy_authorization"):
                self.add("passthrough", node, f"{fn.name} reads the caller's Authorization header: forwarding the "
                                              "caller's token upstream is token passthrough; use the server's own "
                                              "declared credential")
