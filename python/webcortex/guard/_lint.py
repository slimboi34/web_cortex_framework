"""The guard's static lints: what a tool server's source does around the guard helpers.

Framework-neutral and standard-library only. The same bytes ship in Jongo (jongo/guard/_lint.py)
and WebCortex (python/webcortex/guard/_lint.py); a test in each repository pins this file's
sha256 against tests/agent_security_vectors.json. Change it in both projects or in neither.

    findings = lint(["server.py"], config)
    # [{"rule": "shell", "file": "server.py", "line": 12, "message": "...", "allowed": False}, ...]

Each finding names a neutral rule id; each framework maps the ids to its own codes and
decides which are problems and which are warnings. The rules:

    shell             subprocess.* with shell=True, os.system, os.popen, getoutput, create_subprocess_shell,
                      an explicit shell or interpreter argv (["sh", "-c", cmd], os.execl("/bin/sh", ...)), and a
                      declared sh/bash/python/node/... program run with -c/-e
    net_bypass        urllib.request, http.client, socket connections, requests/httpx/aiohttp/urllib3, name
                      lookups (getaddrinfo, gethostbyname, gethostbyaddr: DNS carries data out) and event-loop
                      connection methods (loop.create_connection, loop.getaddrinfo)
    path_taint        a tool parameter (or a name built from one, comprehensions included) reaching open(),
                      io.FileIO, Path(), "/", .joinpath(), os.path.join, os.open, os.remove..., linecache,
                      shutil.*, directly or through module-level helpers (functions or name = lambda) that
                      pass it on, however many levels
    sql_string        .execute/.executemany/.executescript with SQL built from an f-string, %, .format(), +,
                      str.join or SQLAlchemy text() over any of those (q % x with q a template too), or a
                      tool parameter passed straight in as the query on a connection not opened read-only
                      (sqlite_readonly); the query positional or by keyword (sql=, operation=, ...), and
                      through an alias (run = db.execute; run(q))
    unsafe_eval       eval, exec, compile, pickle/marshal loads, yaml.load without a safe loader,
                      __import__ / import_module with a non-literal, runpy, code.Interactive*, timeit with
                      a non-literal stmt
    Calls are resolved through imports (from mod import * too), assignments (sp = subprocess),
    getattr(mod, "name") (with "ev" + "al" folded), vars(mod)["name"], mod.__dict__["name"],
    __import__("mod"), import_module("mod"), functools.partial(...) and
    operator.methodcaller("name")(mod); a computed getattr/vars() lookup on os, builtins,
    subprocess and the like is unsafe_eval. A parameter is safe only when its whole annotation
    is a number, bool, date, UUID or Literal (Literal["a"] | str is not).
    secret_env        a secret read with os.environ/os.getenv (a name ending KEY, TOKEN, SECRET, PASSWORD,
                      CREDENTIAL(S)), or a literal that looks like a credential
    stdout            print() without file=, sys.stdout.write, os.write(1, ...), in a tool module and in the
                      same-package modules it imports (one level; not under if __name__ == "__main__")
    description       instruction-like or invisible text in a docstring, description=, title=, confirm=,
                      instructions= or schema text; invisible text a tool, resource or prompt returns, and in
                      title/description/name entries (resource lists). "Invisible" is INVISIBLE_RANGES,
                      C0/C1 controls, and a zero-width joiner anywhere but singly between two emoji
    read_only_writes  a read_only tool that calls upstream.post/put/patch/delete, a root's write method,
                      or program.run
    open_world        a tool that uses the network without open_world=True, or the reverse
    lock              the definitions lock file is missing or stale (from config)
    pin               the framework dependency in pyproject.toml has no upper or exact bound (from config)
    passthrough       the caller's Authorization header read inside a tool (token passthrough)
    undeclared        a tools-only server with no capability declared and strict mode off (from config)
    program_args      a tool parameter passed to a declared program's run() with no "--" before it, so the
                      model can pass an option (sort -o<file>)
    unparsed          a file the lint could not walk (nested too deeply for the parser); Python can't import
                      it either, but nothing in it was checked

The lint is a best-effort aid, not a proof (:data:`NOTICE`): it reads source without running it and
follows calls only so far, so a clean report means none of the patterns it knows were found.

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

__all__ = ["lint", "RULES", "LINT_VERSION", "check_text", "has_invisible", "pin_problem", "INVISIBLE_RANGES"]

LINT_VERSION = 1
RULES = ("shell", "net_bypass", "path_taint", "sql_string", "unsafe_eval", "secret_env", "stdout", "description",
         "read_only_writes", "open_world", "lock", "pin", "passthrough", "undeclared", "program_args", "unparsed")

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
#: The canonical invisible set (shared with the core's strip_invisible and the vectors file):
#: every Unicode Default_Ignorable_Code_Point (DerivedCoreProperties.txt: 00AD, 034F, 061C,
#: 115F-1160, 17B4-17B5, 180B-180F, 200B-200F, 202A-202E, 2060-206F, 3164, FE00-FE0F, FEFF, FFA0,
#: FFF0-FFF8, 1BCA0-1BCA3, 1D173-1D17A, E0000-E0FFF), plus every Cf character, the Egyptian
#: hieroglyph format controls (13430-1345F) and the interlinear annotation marks (FFF9-FFFB).
#: U+200D (zero-width joiner) is judged on its own: see _invisible().
INVISIBLE_RANGES = ((0x00AD, 0x00AD), (0x034F, 0x034F), (0x0600, 0x0605), (0x061C, 0x061C), (0x06DD, 0x06DD),
                    (0x070F, 0x070F), (0x0890, 0x0891), (0x08E2, 0x08E2), (0x115F, 0x1160), (0x17B4, 0x17B5),
                    (0x180B, 0x180F), (0x200B, 0x200C), (0x200E, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F),
                    (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFFB),
                    (0x110BD, 0x110BD), (0x110CD, 0x110CD), (0x13430, 0x1345F), (0x1BCA0, 0x1BCA3),
                    (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF))
_EMOJI_RANGES = ((0x2300, 0x23FF), (0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x1F000, 0x1FAFF))
_INVISIBLE = re.compile("[" + "".join(f"\\U{lo:08X}-\\U{hi:08X}" for lo, hi in INVISIBLE_RANGES)
                        + "\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\x7f-\\x9f]")

_NET_FUNCTIONS = {"urllib.request.urlopen", "urllib.request.Request", "urllib.request.build_opener",
                  "urllib.request.urlretrieve", "urllib.request.OpenerDirector", "urllib.urlopen",
                  "http.client.HTTPConnection", "http.client.HTTPSConnection", "socket.create_connection",
                  "socket.socket", "socket.socketpair", "asyncio.open_connection", "ftplib.FTP", "smtplib.SMTP",
                  "smtplib.SMTP_SSL", "telnetlib.Telnet", "xmlrpc.client.ServerProxy",
                  # name lookups carry data out too (DNS exfiltration), and a listener is a network surface
                  "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyname_ex", "socket.gethostbyaddr",
                  "socket.getnameinfo", "socket.getfqdn", "socket.create_server", "socket.fromfd",
                  "asyncio.open_unix_connection", "asyncio.start_server", "asyncio.start_unix_server"}
_NET_MODULES = ("requests", "httpx", "aiohttp", "urllib3", "pycurl", "httplib2", "treq", "grequests", "dns",
                "websockets", "websocket", "paramiko")
#: Event-loop (and socket-object) methods that open connections or resolve names: matched by
#: method name, whatever the receiver (loop = asyncio.get_running_loop(); loop.create_connection(...)).
_NET_METHODS = {"create_connection", "create_datagram_endpoint", "create_unix_connection", "sock_connect",
                "getaddrinfo", "getnameinfo", "create_server", "create_unix_server", "connect_ex"}
_SHELL_ALWAYS = {"os.system", "os.popen", "subprocess.getoutput", "subprocess.getstatusoutput",
                 "asyncio.create_subprocess_shell", "commands.getoutput", "commands.getstatusoutput"}
_SHELL_KW = {"subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
             "subprocess.check_output"}
_PATH_SINKS = {"open", "io.open", "pathlib.Path", "pathlib.PurePath", "pathlib.PosixPath", "pathlib.WindowsPath",
               "os.path.join", "os.open", "os.remove", "os.unlink", "os.rename", "os.replace", "os.listdir",
               "os.scandir", "os.stat", "os.lstat", "os.mkdir", "os.makedirs", "os.rmdir", "os.removedirs",
               "os.chmod", "os.chown", "os.walk", "os.truncate", "os.link", "os.symlink", "os.readlink",
               "glob.glob", "glob.iglob", "codecs.open", "fileinput.input", "tarfile.open", "zipfile.ZipFile",
               "sqlite3.connect", "shelve.open", "os.path.abspath", "os.path.realpath", "os.path.expanduser",
               "linecache.getline", "linecache.getlines", "linecache.updatecache", "linecache.lazycache",
               "linecache.checkcache", "runpy.run_path", "io.FileIO", "_io.FileIO", "_io.open", "os.fdopen",
               "builtins.open"}
#: Path methods that take a name and return a path under the receiver: Path("/srv").joinpath(name).
_PATH_METHODS = {"joinpath", "with_name", "with_stem"}
_UNSAFE_CALLS = {"eval", "exec", "compile", "pickle.load", "pickle.loads", "pickle.Unpickler", "cPickle.load",
                 "cPickle.loads", "_pickle.loads", "marshal.load", "marshal.loads", "dill.load", "dill.loads",
                 "shelve.open", "yaml.unsafe_load", "yaml.unsafe_load_all", "jsonpickle.decode",
                 "builtins.eval", "builtins.exec", "builtins.compile", "runpy.run_path", "runpy.run_module",
                 "code.InteractiveInterpreter", "code.InteractiveConsole", "code.interact", "code.compile_command",
                 "codeop.compile_command", "codeop.Compile", "codeop.CommandCompiler", "pydoc.locate",
                 "_pickle.Unpickler"}
#: timeit runs its stmt/setup strings as code: flagged when they aren't literals or lambdas.
_TIMEIT = {"timeit.timeit", "timeit.repeat", "timeit.Timer"}
#: Calls that start a program from an argument list: an explicit shell or interpreter with its
#: "run this text" flag (["sh", "-c", cmd]) is a shell all the same.
_EXEC_CALLS = {"subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
               "subprocess.check_output", "os.execl", "os.execle", "os.execlp", "os.execlpe", "os.execv", "os.execve",
               "os.execvp", "os.execvpe", "os.spawnl", "os.spawnle", "os.spawnlp", "os.spawnlpe", "os.spawnv",
               "os.spawnve", "os.spawnvp", "os.spawnvpe", "os.posix_spawn", "os.posix_spawnp",
               "asyncio.create_subprocess_exec", "pty.spawn"}
_SHELL_PROGRAMS = re.compile(r"(?i)^(?:sh|bash|zsh|dash|ksh|mksh|ash|fish|csh|tcsh|busybox|cmd(?:\.exe)?"
                             r"|powershell(?:\.exe)?|pwsh(?:\.exe)?|python[0-9.]{0,8}(?:\.exe)?|pypy[0-9.]{0,8}"
                             r"|node(?:js)?(?:\.exe)?|deno|bun|perl[0-9.]{0,8}|ruby[0-9.]{0,8}|php[0-9.]{0,8}"
                             r"|lua[0-9.]{0,8}|tclsh[0-9.]{0,8}|osascript)$")
_SHELL_FLAGS = re.compile(r"^(?:-[A-Za-z]{0,8}[ceE]|/[cC]|-(?:encodedcommand|command|e|eval|print|p|r)"
                          r"|--(?:eval|print|command))$", re.I)
_SAFE_YAML = {"SafeLoader", "CSafeLoader", "BaseLoader", "CBaseLoader"}
_SQL_METHODS = {"execute", "executemany", "executescript"}
#: The keyword names DB-API drivers give the query argument (sqlite3: sql, sql_script; PEP 249: operation).
_SQL_KEYWORDS = {"sql", "sql_script", "operation", "query", "statement", "stmt"}

#: What the lint is, said in its output (Jongo's report carries it as "note").
NOTICE = ("The security lint is a best-effort aid, not a proof: it reads the source without running it, follows "
          "calls only so far, and code can always reach a dangerous call in a way it doesn't recognise. A clean "
          "report means none of the patterns it knows were found.")
_WRITE_UPSTREAM = {"post", "put", "patch", "delete"}
_WRITE_ROOT = {"write_text", "write_bytes"}
_SAFE_PARAM_TYPES = {"int", "float", "bool", "complex", "Literal", "Decimal", "datetime", "date", "UUID"}
#: Builtins worth following through an assignment (ev = eval; ev(text)).
_ALIASABLE_BUILTINS = {"eval", "exec", "compile", "open", "print", "__import__", "getattr", "builtins"}
_FRAMEWORK_PARAMS = {"ctx", "request", "self", "cls"}
#: Modules whose functions a computed getattr (or vars(os)[...]) shouldn't be picking by data.
_DANGEROUS_MODULES = {"os", "posix", "nt", "builtins", "subprocess", "sys", "importlib", "pickle", "marshal", "shutil",
                      "socket", "pty", "ctypes", "runpy", "code"}
#: Functions partial() may wrap: bound to a shell (or a shell=True keyword), they run one.
_PARTIALS = {"functools.partial", "functools.partialmethod"}


_KNOWN = (_SHELL_ALWAYS | _SHELL_KW | _EXEC_CALLS | _NET_FUNCTIONS | _PATH_SINKS | _UNSAFE_CALLS | _TIMEIT
          | {"sys.stdout.write", "os.write"})


def _fold(node) -> str | None:
    """A string literal, or a + chain of string literals folded into one ("ev" + "al")."""
    if _string(node) is not None:
        return _string(node)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        leaves = _flatten_add(node)
        if len(leaves) <= 64 and all(_string(leaf) is not None for leaf in leaves):
            return "".join(_string(leaf) for leaf in leaves)
    return None


def lint(paths, config: dict | None = None) -> list[dict]:
    """Findings for the Python files in ``paths`` (see the module docstring for ``config``)."""
    config = dict(config or {})
    wanted = set(config.get("rules") or RULES)
    codes = {str(k): str(v) for k, v in (config.get("codes") or {}).items()}
    findings: list[dict] = []
    seen_files = []
    with_surfaces = []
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
        except (RecursionError, MemoryError):
            _unparsed(path, wanted, findings)
            continue
        module = _Module(path, source, tree, config, wanted, findings)
        try:
            module.run()
        except (RecursionError, MemoryError):  # a backstop: the walk itself is iterative
            _unparsed(path, wanted, findings)
        if module.surfaces:
            with_surfaces.append((path, tree))
    if "stdout" in wanted:
        _imported_stdout(with_surfaces, {os.path.realpath(p) for p in seen_files}, config, findings)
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


def _module_file(dotted_path: str) -> str | None:
    for candidate in (dotted_path + ".py", os.path.join(dotted_path, "__init__.py")):
        if os.path.isfile(candidate):
            return os.path.realpath(candidate)
    return None


def _imported_files(path: str, tree) -> list:
    """The modules of the same package that ``path`` imports (``from .x import y``,
    ``from pkg.x import y``, ``import pkg.x``; a sibling module when the directory isn't a
    package): one level, files only, never outside the package."""
    directory = os.path.dirname(os.path.realpath(path))
    top, package = directory, None
    if os.path.isfile(os.path.join(directory, "__init__.py")):
        for _ in range(32):
            parent = os.path.dirname(top)
            if parent == top or not os.path.isfile(os.path.join(parent, "__init__.py")):
                break
            top = parent
        package = os.path.basename(top)
    base = os.path.dirname(top) if package else top

    def locate(dotted: str, level: int) -> list:
        if level:
            start = directory
            for _ in range(level - 1):
                start = os.path.dirname(start)
            if not (start == top or start.startswith(top + os.sep)):
                return []
            prefix = os.path.join(start, *dotted.split(".")) if dotted else start
        elif package and dotted.split(".")[0] == package:
            prefix = os.path.join(base, *dotted.split("."))
        elif not package and dotted:
            prefix = os.path.join(directory, *dotted.split("."))
        else:
            return []
        found = _module_file(prefix) if dotted or level else None
        return [found] if found else []

    out = []
    for node in ast.walk(tree):
        candidates = []
        if isinstance(node, ast.Import):
            for alias in node.names:
                candidates += locate(alias.name, 0)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            candidates += locate(module, node.level)
            for alias in node.names:  # from . import helpers / from pkg import helpers: a submodule
                if alias.name != "*":
                    candidates += locate(f"{module}.{alias.name}" if module else alias.name, node.level)
        for found in candidates:
            inside = found.startswith((top if package else directory) + os.sep)
            if inside and found != os.path.realpath(path) and found not in out:
                out.append(found)
    return out[:200]


def _imported_stdout(with_surfaces, linted: set, config: dict, findings: list) -> None:
    """The stdout rule in the same-package modules a tool module imports: a print() there runs
    inside a tool call all the same (code under ``if __name__ == "__main__":`` doesn't)."""
    done = set(linted)
    for path, tree in with_surfaces:
        for imported in _imported_files(path, tree):
            if imported in done:
                continue
            done.add(imported)
            try:
                with open(imported, encoding="utf-8") as fh:
                    source = fh.read()
                sub_tree = ast.parse(source, filename=imported)
            except (OSError, SyntaxError, ValueError, UnicodeDecodeError, RecursionError, MemoryError):
                continue
            main_lines = set()
            for node in sub_tree.body:
                test = node.test if isinstance(node, ast.If) else None
                if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and test.left.id == "__name__" \
                        and any(_string(c) == "__main__" for c in test.comparators):
                    main_lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
            found: list = []
            try:
                _Module(imported, source, sub_tree, {**config, "texts": []}, {"stdout"}, found).run()
            except (RecursionError, MemoryError):
                continue
            for finding in found:
                if finding.get("line") in main_lines:
                    continue
                finding["message"] += f" (this module is imported by the tool module {os.path.basename(path)})"
                findings.append(finding)


def _unparsed(path: str, wanted: set, findings: list) -> None:
    if "unparsed" in wanted:
        findings.append({"rule": "unparsed", "file": path, "line": 1,
                         "message": "the file is nested too deeply for the lint to read, so nothing in it was checked "
                                    "(Python can't import it either); split the deep expression"})


def _emoji(char: str) -> bool:
    cp = ord(char)
    return any(lo <= cp <= hi for lo, hi in _EMOJI_RANGES)


def has_invisible(text: str) -> bool:
    """Whether ``text`` holds a character from the canonical invisible set (INVISIBLE_RANGES and
    C0/C1 controls other than tab, newline and carriage return), or a zero-width joiner that isn't
    a single joiner between two emoji."""
    if _INVISIBLE.search(text):
        return True
    at = text.find("\u200d")
    while at != -1:
        if not (0 < at < len(text) - 1 and _emoji(text[at - 1]) and _emoji(text[at + 1])):
            return True
        at = text.find("\u200d", at + 1)
    return False


def check_text(text: str) -> list[str]:
    """Why ``text`` (a description, title, instructions or schema text) reads like an instruction
    to the model or hides characters a reader can't see; empty when it is fine."""
    out = []
    if has_invisible(text):
        out.append("contains invisible characters (tag block, bidi controls, zero-width, variation selectors, "
                   "fillers, control characters)")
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
    # no tomllib (Python 3.10): a line scan, linear in the file (a regex here was quadratic on
    # hostile input). The [project] table runs to the next line starting with "["; the list ends
    # at the first "]" followed only by blanks or a comment, not at an extra's "]" (jongo[fast]>=0.9).
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.rstrip(" \t") == "[project]"), None)
    if start is None:
        return None
    collected = None
    for line in lines[start + 1:]:
        if line.startswith("["):
            break
        if collected is None:
            head = _DEPENDENCIES_LINE.match(line)
            if not head:
                continue
            collected, line = [], line[head.end():]
        end = _closing_bracket(line)
        if end is not None:
            collected.append(line[:end])
            return re.findall(r"[\"']([^\"']+)[\"']", "\n".join(collected))
        collected.append(line)
    return None


_DEPENDENCIES_LINE = re.compile(r"dependencies[ \t]{0,64}=[ \t]{0,64}\[")


def _closing_bracket(line: str):
    """The index of the first "]" in ``line`` followed only by blanks (up to 64) and an optional
    comment, or None. Linear: each blank run is skipped at most once."""
    at = line.find("]")
    while at != -1:
        after = at + 1
        while after < len(line) and after - at <= 65 and line[after] in " \t":
            after += 1
        if after - at <= 65 and (after == len(line) or line[after] == "#"):
            return at
        at = line.find("]", at + 1)
    return None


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
    parts = []
    while isinstance(node, ast.Attribute):  # a loop, not recursion: a 30,000-long a.b.c... chain is fine
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _flatten_add(node) -> list:
    """The operands of a chain of ``+`` (a loop, not recursion)."""
    leaves, stack = [], [node]
    while stack:
        item = stack.pop()
        if isinstance(item, ast.BinOp) and isinstance(item.op, ast.Add):
            stack.append(item.right)
            stack.append(item.left)
        else:
            leaves.append(item)
    return leaves


_SEQUENCES = {"list", "List", "tuple", "Tuple", "set", "Set", "frozenset", "FrozenSet", "Sequence", "Iterable",
              "Collection"}


def _safe_annotation(node) -> bool:
    """Whether a parameter annotated ``node`` can't carry a name or a command: every part of it is a
    number, bool, date, UUID or a Literal (``Literal["a"] | str`` is not safe: str is)."""
    stack, budget = [node], 200
    while stack:
        budget -= 1
        item = stack.pop()
        if item is None or budget < 0:
            return False
        if isinstance(item, ast.Constant):
            if item.value is None or item.value is Ellipsis:
                continue
            if isinstance(item.value, str) and len(item.value) < 500:  # a string annotation: "int | None"
                try:
                    stack.append(ast.parse(item.value, mode="eval").body)
                except (SyntaxError, ValueError, RecursionError, MemoryError):
                    return False
                continue
            return False
        if isinstance(item, ast.BinOp) and isinstance(item.op, ast.BitOr):
            stack.extend((item.left, item.right))
            continue
        if isinstance(item, (ast.Name, ast.Attribute)):
            if (_dotted(item) or "").rsplit(".", 1)[-1] in _SAFE_PARAM_TYPES - {"Literal"}:
                continue
            return False
        if isinstance(item, ast.Subscript):
            head = (_dotted(item.value) or "").rsplit(".", 1)[-1]
            inner = item.slice
            parts = list(inner.elts) if isinstance(inner, ast.Tuple) else [inner]
            if head == "Literal":
                continue
            if head in ("Optional", "Union") or head in _SEQUENCES:
                stack.extend(parts)
                continue
            if head == "Annotated" and parts:
                stack.append(parts[0])
                continue
            return False
        return False
    return True


def _shell_argv(args) -> bool:
    """Whether an argument list names a shell or interpreter and, after it, its run-this-text flag
    (["sh", "-c", cmd], "/bin/bash", "-lc", ..., ["python3", "-c", code])."""
    tokens = []
    for arg in args:
        if isinstance(arg, (ast.List, ast.Tuple)):
            tokens.extend(_string(item) for item in arg.elts)
        else:
            tokens.append(_string(arg))
    for index, token in enumerate(tokens):
        if token and _SHELL_PROGRAMS.match(os.path.basename(token.replace("\\", "/"))):
            if any(later and _SHELL_FLAGS.match(later) for later in tokens[index + 1:]):
                return True
    return False


def _option_with_value(node) -> bool:
    """f"--name={x}" or "-o" + x: the caller picked the option, the value can't become another one."""
    if isinstance(node, ast.JoinedStr) and node.values:
        first = _string(node.values[0])
        return bool(first) and first.startswith("-")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        first = _string(_flatten_add(node)[0])
        return bool(first) and first.startswith("-")
    return False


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
        self.programs: dict = {}   # helper name -> the declared program name ("sh", "/usr/bin/sort")
        self.functions: dict = {}
        self.surfaces: list = []   # (kind, FunctionDef, options)
        self.parents: dict = {}
        self._bindings: dict = {}
        self.star_modules: list = []   # from os import *
        self._summaries: dict = {}     # helper name -> {param: [(rule, sink)]}
        self.lambdas: dict = {}        # module-level name = lambda ...: helpers too
        self._aliases_sql: dict | None = None

    def add(self, rule, node, message):
        if rule in self.wanted:
            self.findings.append({"rule": rule, "file": self.path, "line": getattr(node, "lineno", None),
                                  "message": message})

    def resolve(self, node) -> str | None:
        """The dotted name a call target means, through the module's imports and aliases
        (``sp = subprocess``), ``getattr(os, "system")``, ``__import__("os")`` and
        ``importlib.import_module("os")``."""
        parts = []
        while True:  # a loop, not recursion
            if isinstance(node, ast.Attribute):
                parts.append(node.attr)
                node = node.value
                continue
            if isinstance(node, ast.Subscript) and _fold(node.slice) is not None:
                inner = node.value
                if isinstance(inner, ast.Call) and len(inner.args) == 1 and (
                        _dotted(inner.func) or "") in ("vars", "builtins.vars"):   # vars(os)["system"]
                    parts.append(_fold(node.slice))
                    node = inner.args[0]
                    continue
                if isinstance(inner, ast.Attribute) and inner.attr == "__dict__":  # os.__dict__["popen"]
                    parts.append(_fold(node.slice))
                    node = inner.value
                    continue
                break
            if isinstance(node, ast.Call) and node.args:
                callee = _dotted(node.func) or ""
                head, _, rest = callee.partition(".")
                callee = self.aliases.get(head, head) + ("." + rest if rest else "")
                literal = _string(node.args[0])
                if callee in ("getattr", "builtins.getattr") and len(node.args) >= 2 and _fold(node.args[1]):
                    parts.append(_fold(node.args[1]))   # "ev" + "al" is "eval"
                    node = node.args[0]
                    continue
                if callee in ("__import__", "builtins.__import__") and literal:
                    return ".".join([literal.split(".")[0], *reversed(parts)])
                if callee == "importlib.import_module" and literal and not literal.startswith("."):
                    return ".".join([literal, *reversed(parts)])
            break
        if not isinstance(node, ast.Name):
            return None
        base = self.aliases.get(node.id)
        if base is None:
            base = node.id
            for module in self.star_modules:  # from subprocess import *: Popen is subprocess.Popen
                candidate = f"{module}.{node.id}"
                if candidate in _KNOWN and not self._shadowed(node.id, node):
                    base = candidate
                    break
        return ".".join([base, *reversed(parts)])

    def run(self):
        for parent in ast.walk(self.tree):
            for child in ast.iter_child_nodes(parent):
                self.parents[child] = parent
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
                    if alias.name == "*":
                        self.star_modules.append(node.module)
                        continue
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
                                if kind == "program":
                                    named = value.args[0] if value.args else next(
                                        (k.value for k in value.keywords if k.arg in ("name", "path")), None)
                                    self.programs[target.id] = _string(named)
        # aliases by assignment: sp = subprocess, run = sp.run, loads = getattr(pickle, "loads")
        imported = {value.split(".")[0] for value in self.aliases.values()} | _ALIASABLE_BUILTINS
        for _ in range(3):
            for node in ast.walk(self.tree):
                if isinstance(node, ast.Assign) and len(node.targets) == 1:
                    target, value = node.targets[0], node.value
                elif isinstance(node, ast.AnnAssign) and node.value is not None:
                    target, value = node.target, node.value
                else:
                    continue
                if not isinstance(target, ast.Name) or not isinstance(value, (ast.Name, ast.Attribute, ast.Call)):
                    continue
                if target.id in self.aliases and self.aliases[target.id].split(".")[0] != target.id:
                    continue
                resolved = self.resolve(value)
                if resolved and resolved != target.id and resolved.split(".")[0] in imported:
                    self.aliases[target.id] = resolved
        for node in self.tree.body:
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Lambda) and len(node.targets) == 1 \
                    and isinstance(node.targets[0], ast.Name):
                self.lambdas.setdefault(node.targets[0].id, node.value)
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
                    if self._net_call(node, resolved):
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
        keywords = {}
        for keyword in node.keywords:
            if keyword.arg:
                keywords[keyword.arg] = keyword.value
            elif isinstance(keyword.value, ast.Dict):  # **{"shell": True}
                for key, value in zip(keyword.value.keys, keyword.value.values):
                    if key is not None and _string(key) is not None:
                        keywords[_string(key)] = value
        # shell
        if resolved in _SHELL_ALWAYS:
            self.add("shell", node, f"{resolved}() runs a shell: pass a list of arguments to the framework's "
                                    "program helper instead")
        elif resolved in _SHELL_KW and "shell" in keywords and not (
                isinstance(keywords["shell"], ast.Constant) and keywords["shell"].value is False):
            self.add("shell", node, f"{resolved}(..., shell=True) runs a shell: a tool argument becomes a command; "
                                    "declare the program and pass a list of arguments")
        elif resolved in _EXEC_CALLS and _shell_argv([*node.args, *(v for k, v in keywords.items() if k == "args")]):
            self.add("shell", node, f"{resolved}() starts a shell or interpreter with text to run (sh -c, python -c): "
                                    "the text is a program; declare the program you need and pass it arguments")
        if isinstance(node.func, ast.Attribute) and node.func.attr == "run" and isinstance(node.func.value, ast.Name) \
                and node.func.value.id in self.helpers.get("program", ()):
            declared = self.programs.get(node.func.value.id) or ""
            if _SHELL_PROGRAMS.match(os.path.basename(declared.replace("\\", "/"))) and _shell_argv(
                    [ast.Constant(value=declared), *node.args]):
                self.add("shell", node, f"the declared program {declared!r} is run with code to run ({declared} -c "
                                        "...): whoever writes that text runs anything; declare the program the text "
                                        "would have started instead")
        # partial(subprocess.run, shell=True), partial(os.system): the shell is bound in advance
        if resolved in _PARTIALS and node.args:
            inner = self.resolve(node.args[0]) or ""
            bound = {k.arg: k.value for k in node.keywords if k.arg}
            if inner in _SHELL_ALWAYS or (inner in _SHELL_KW and "shell" in bound and not (
                    isinstance(bound["shell"], ast.Constant) and bound["shell"].value is False)) or (
                    inner in _EXEC_CALLS and _shell_argv(node.args[1:])):
                self.add("shell", node, f"{resolved}({inner}, ...) binds a shell: calling it runs one; declare the "
                                        "program and pass a list of arguments")
            elif inner in _UNSAFE_CALLS:
                self.add("unsafe_eval", node, f"{resolved}({inner}, ...) runs or loads code from data")
        # operator.methodcaller("system", cmd)(os): the method is picked by name
        if isinstance(node.func, ast.Call) and (self.resolve(node.func.func) or "") == "operator.methodcaller" \
                and node.func.args and _fold(node.func.args[0]) and node.args:
            receiver = self.resolve(node.args[0]) or ""
            self._by_name(node, f"{receiver}.{_fold(node.func.args[0])}")
        # getattr(os, name) / vars(os)[name] with a computed name: the function is picked by data
        picked = None
        if resolved in ("getattr", "builtins.getattr") and len(node.args) >= 2 and _fold(node.args[1]) is None:
            picked = self.resolve(node.args[0]) or ""
        elif isinstance(node.func, ast.Subscript) and _fold(node.func.slice) is None:
            inner = node.func.value
            if isinstance(inner, ast.Call) and len(inner.args) == 1 and (_dotted(inner.func) or "") in (
                    "vars", "builtins.vars"):
                picked = self.resolve(inner.args[0]) or ""
            elif isinstance(inner, ast.Attribute) and inner.attr == "__dict__":
                picked = self.resolve(inner.value) or ""
        if picked and picked.split(".")[0] in _DANGEROUS_MODULES:
            self.add("unsafe_eval", node, f"a function of {picked} is picked by a computed name (getattr, vars()): "
                                          "whatever the data names runs; call the function you mean")
        # network
        net = self._net_call(node, resolved)
        if net:
            self.add("net_bypass", node, f"{net}() reaches the network around the guard (no origin check, "
                                         "redirects followed, no caps; a name lookup alone can carry data out); "
                                         "declare the API with the framework's upstream helper and call it "
                                         "through that")
        # SQL
        sql = self._sql_call(node)
        if sql is not None:
            if self._built_string(sql[2], self._enclosing_assignments(node)):
                self.add("sql_string", node, f".{sql[0]}() runs SQL built from strings: an argument can "
                                             "change the query; use placeholders (?) and pass the values separately")
        # unsafe evaluation
        name = resolved
        if name in _UNSAFE_CALLS and not (name in ("eval", "exec", "compile") and self._shadowed(name, node)):
            self.add("unsafe_eval", node, f"{name}() runs or loads code from data")
        if name in _TIMEIT:
            code = [*node.args[:2], *(keywords[k] for k in ("stmt", "setup") if k in keywords)]
            if any(not (isinstance(a, ast.Lambda) or _string(a) is not None or (
                    isinstance(a, ast.Name) and a.id in self.functions)) for a in code):
                self.add("unsafe_eval", node, f"{name}() runs its stmt/setup text as Python code")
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
        if name == "print" and not self._shadowed("print", node):
            target = keywords.get("file")
            if target is None or (self.resolve(target) or "") in ("sys.stdout", "sys.__stdout__"):
                self.add("stdout", node, "print() writes to stdout, which carries the MCP protocol over stdio; "
                                         "use logging, or print(..., file=sys.stderr)")
        if name in ("sys.stdout.write", "sys.stdout.buffer.write", "sys.__stdout__.write", "sys.stdout.writelines",
                    "sys.__stdout__.buffer.write"):
            self.add("stdout", node, f"{name}() writes to stdout, which carries the MCP protocol over stdio")
        if name == "os.write" and node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == 1:
            self.add("stdout", node, "os.write(1, ...) writes to descriptor 1, the MCP protocol stream over stdio")

    def _by_name(self, node, target: str) -> None:
        """Rules for a function named by text (methodcaller, a computed lookup), arguments unseen."""
        if target in _SHELL_ALWAYS or target in _SHELL_KW or target in _EXEC_CALLS:
            self.add("shell", node, f"{target}() is reached by name: it starts a program or a shell; declare the "
                                    "program and pass a list of arguments")
        elif target in _UNSAFE_CALLS:
            self.add("unsafe_eval", node, f"{target}() is reached by name: it runs or loads code from data")
        elif self._is_net(target):
            self.add("net_bypass", node, f"{target}() is reached by name: it uses the network around the guard")

    def _environ_subscript(self, node: ast.Subscript):
        target = self.resolve(node.value) or ""
        if target in ("os.environ",) and isinstance(node.ctx, ast.Load):
            key = _string(node.slice)
            if key and _SECRET_NAME.search(key):
                self.add("secret_env", node, f"the secret {key} is read straight from the environment: declare it "
                                             "with the framework's secret loader, so it is redacted and listed")

    def _shadowed(self, name: str, node=None) -> bool:
        """Whether ``name`` is bound (def, class, assignment, import, parameter) in a scope a call at
        ``node`` sees: an enclosing function or the module. A method named eval doesn't shadow the
        builtin: it is reached as obj.eval(), never as eval()."""
        scope = self.parents.get(node) if node is not None else None
        while scope is not None:
            if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and \
                    name in self._scope_bindings(scope):
                return True
            scope = self.parents.get(scope)
        return name in self._scope_bindings(self.tree)

    def _scope_bindings(self, scope) -> set:
        if scope in self._bindings:
            return self._bindings[scope]
        names: set = set()
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            arguments = scope.args
            for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg,
                        arguments.kwarg]:
                if arg is not None:
                    names.add(arg.arg)
            stack = list(scope.body) if isinstance(scope.body, list) else [scope.body]
        else:
            stack = list(getattr(scope, "body", []))
        while stack:
            item = stack.pop()
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(item.name)
                continue  # its body is a scope of its own
            if isinstance(item, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                continue
            if isinstance(item, (ast.Import, ast.ImportFrom)):
                for alias in item.names:
                    names.add((alias.asname or alias.name).split(".")[0])
            elif isinstance(item, ast.Name) and isinstance(item.ctx, (ast.Store, ast.Del)):
                names.add(item.id)
            elif isinstance(item, ast.ExceptHandler) and item.name:
                names.add(item.name)
            stack.extend(ast.iter_child_nodes(item))
        self._bindings[scope] = names
        return names

    def _net_call(self, node: ast.Call, resolved: str) -> str | None:
        """The name of the network call ``node`` makes, or None."""
        if self._is_net(resolved):
            return resolved
        if isinstance(node.func, ast.Attribute) and node.func.attr in _NET_METHODS and not (
                isinstance(node.func.value, ast.Name) and node.func.value.id in self.helpers.get("upstream", ())):
            return _dotted(node.func) or f"....{node.func.attr}"
        return None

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
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):  # "..." % x, q % x (q a template)
            return not (isinstance(node.left, ast.Constant) and isinstance(node.left.value, (int, float)))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
            return True
        if isinstance(node, ast.Call) and node.args:
            callee = self.resolve(node.func) or ""
            if callee.split(".")[0] in ("sqlalchemy", "sqlmodel") and callee.endswith(".text"):  # text(f"...")
                return self._built_string(node.args[0], assigned, depth + 1)
            if isinstance(node.func, ast.Attribute) and node.func.attr == "join" and _string(node.func.value) \
                    is not None:  # " ".join(["SELECT ... =", name])
                items = node.args[0]
                return not isinstance(items, (ast.List, ast.Tuple)) or any(
                    _string(item) is None for item in items.elts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            leaves = _flatten_add(node)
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
            # what a tool, resource or prompt returns reaches the model too: prompt texts and resource
            # entries may give orders by design, but hidden characters are never meant for a reader
            for node in ast.walk(fn):
                if isinstance(node, (ast.Return, ast.Yield)) and node.value is not None:
                    for item in ast.walk(node.value):
                        if isinstance(item, ast.Constant) and isinstance(item.value, str) and \
                                has_invisible(item.value):
                            self.add("description", item, f"a text {kind} {fn.name} returns contains invisible "
                                                          "characters")
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if keyword.arg == "instructions":
                        text = _string(keyword.value)
                        if text:
                            for why in check_text(text):
                                self.add("description", keyword.value, f"instructions= {why}")
                    elif keyword.arg in ("description", "title") and _string(keyword.value) and \
                            has_invisible(_string(keyword.value)):
                        self.add("description", keyword.value, f"{keyword.arg}= contains invisible characters")
            elif isinstance(node, ast.Dict):  # resource list entries: {"uri": ..., "title": ..., "description": ...}
                for key, value in zip(node.keys, node.values):
                    if _string(key) in ("title", "description", "name") and _string(value) and \
                            has_invisible(_string(value)):
                        self.add("description", value, f"a {_string(key)} entry contains invisible characters")

    # -- per tool --------------------------------------------------------------------------------

    def _params(self, fn) -> set:
        out = set()
        arguments = fn.args
        for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
            if arg.arg in _FRAMEWORK_PARAMS:
                continue
            if arg.annotation is not None and _safe_annotation(arg.annotation):
                continue
            out.add(arg.arg)
        for extra in (arguments.vararg, arguments.kwarg):
            if extra is not None:
                out.add(extra.arg)
        return out

    def _taint(self, fn):
        for rule, node, message in self._taint_hits(fn, self._params(fn), follow=True):
            self.add(rule, node, message)

    def _helper_summary(self, name: str) -> dict:
        """For a module-level helper (a function, or name = lambda): parameter -> [(rule, what it
        reaches)], through the helpers it calls in turn (a helper being summarised counts as clean
        while it is, so recursion ends)."""
        if name in self._summaries:
            return self._summaries[name]
        self._summaries[name] = {}
        helper = self.functions.get(name) or self.lambdas[name]
        summary: dict = {}
        for param in sorted(self._params(helper)):
            for rule, _node, message, sink in self._taint_hits(helper, {param}, follow=True, labels=True):
                summary.setdefault(param, []).append((rule, sink))
        self._summaries[name] = summary
        return summary

    def _sql_aliases(self) -> dict:
        """Names bound to a connection's or cursor's execute method (run_sql = db.execute)."""
        if self._aliases_sql is None:
            found: dict = {}
            for node in ast.walk(self.tree):
                value = getattr(node, "value", None)
                targets = node.targets if isinstance(node, ast.Assign) else (
                    [node.target] if isinstance(node, ast.AnnAssign) and value is not None else [])
                if isinstance(value, ast.Attribute) and value.attr in _SQL_METHODS:
                    for target in targets:
                        if isinstance(target, ast.Name):
                            found[target.id] = value
            self._aliases_sql = found
        return self._aliases_sql

    def _sql_call(self, node):
        """``(method, receiver, query)`` when ``node`` runs SQL: x.execute(q), x.execute(sql=q), or
        run(q) after run = x.execute; else None."""
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _SQL_METHODS:
            method, receiver = func.attr, func.value
        elif isinstance(func, ast.Name) and func.id in self._sql_aliases():
            target = self._sql_aliases()[func.id]
            method, receiver = target.attr, target.value
        else:
            return None
        if node.args:
            return method, receiver, node.args[0]
        for keyword in node.keywords:
            if keyword.arg in _SQL_KEYWORDS:
                return method, receiver, keyword.value
        return None

    def _readonly_connection(self, receiver, fn) -> bool:
        """Whether ``receiver`` (con in con.execute) was opened with sqlite_readonly(): model SQL
        on a read-only connection is the intended pattern for a query tool."""
        if not isinstance(receiver, ast.Name):
            return False
        for scope in (fn, self.tree):
            for item in ast.walk(scope):
                values = []
                if isinstance(item, ast.Assign) and any(isinstance(t, ast.Name) and t.id == receiver.id
                                                        for t in item.targets):
                    values.append(item.value)
                elif isinstance(item, (ast.With, ast.AsyncWith)):
                    values += [w.context_expr for w in item.items if isinstance(w.optional_vars, ast.Name)
                               and w.optional_vars.id == receiver.id]
                for value in values:
                    if isinstance(value, ast.Call) and (self.resolve(value.func) or "").endswith("sqlite_readonly"):
                        return True
        return False

    def _taint_hits(self, fn, tainted, *, follow: bool, labels: bool = False) -> list:
        """What the names in ``tainted`` (and names built from them) reach in ``fn``:
        ``[(rule, node, message)]`` (with ``labels``, a fourth item naming the sink). ``follow``
        also reports a call to a module-level helper that passes them on to a sink (one level)."""
        tainted = set(tainted)
        hits: list = []

        def hit(rule, node, message, sink):
            hits.append((rule, node, message, sink) if labels else (rule, node, message))

        if not tainted:
            return hits
        statements = [n for n in ast.walk(fn) if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For,
                                                                  ast.AsyncFor, ast.With, ast.AsyncWith, ast.NamedExpr,
                                                                  ast.comprehension))]
        for _ in range(8):  # to a fixpoint: names assigned before the line that taints them, nested loops
            before = len(tainted)
            for node in statements:
                if isinstance(node, ast.Assign) and _names_in(node.value) & tainted:
                    for target in node.targets:
                        tainted |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
                elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None and \
                        _names_in(node.value) & tainted and isinstance(node.target, ast.Name):
                    tainted.add(node.target.id)
                elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) and _names_in(node.iter) & tainted:
                    tainted |= {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
                elif isinstance(node, ast.NamedExpr) and _names_in(node.value) & tainted:
                    tainted.add(node.target.id)
                elif isinstance(node, (ast.With, ast.AsyncWith)):
                    for item in node.items:
                        if item.optional_vars is not None and _names_in(item.context_expr) & tainted:
                            tainted |= {n.id for n in ast.walk(item.optional_vars) if isinstance(n, ast.Name)}
            if len(tainted) == before:
                break
        surfaces = {id(f) for _, f, _ in self.surfaces}
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                resolved = self.resolve(node.func) or ""
                if resolved in _PATH_SINKS or resolved.startswith("shutil.") or (
                        resolved == "Path" and "Path" not in self.functions):
                    args = [*node.args, *(k.value for k in node.keywords)]
                    found = sorted(set().union(*(_names_in(a) for a in args)) & tainted) if args else []
                    if found:
                        hit("path_taint", node, f"the tool argument {found[0]} reaches {resolved}(): it can name "
                                                "any file (.., absolute paths, links); read it through a declared "
                                                "file root instead", f"{resolved}()")
                elif isinstance(node.func, ast.Attribute) and node.func.attr in _PATH_METHODS and not (
                        isinstance(node.func.value, ast.Name) and node.func.value.id in self.helpers.get("files", ())):
                    args = [*node.args, *(k.value for k in node.keywords)]
                    found = sorted(set().union(*(_names_in(a) for a in args)) & tainted) if args else []
                    if found:
                        hit("path_taint", node, f"the tool argument {found[0]} reaches .{node.func.attr}(): it can "
                                                "name any file (.., absolute paths, links); read it through a "
                                                "declared file root instead", f".{node.func.attr}()")
                sql = self._sql_call(node)
                if sql is not None and _names_in(sql[2]) & tainted and \
                        not self._built_string(sql[2], self._enclosing_assignments(node)) and \
                        not self._readonly_connection(sql[1], fn):
                    name = sorted(_names_in(sql[2]) & tainted)[0]
                    hit("sql_string", node, f"the tool argument {name} is run as SQL by .{sql[0]}(): the "
                                            "model writes the query, on a connection that can write; use "
                                            "placeholders for values, or a read-only connection (sqlite_readonly) "
                                            "for model-written queries", f".{sql[0]}()")
                if isinstance(node.func, ast.Attribute) and node.func.attr == "run" and \
                        isinstance(node.func.value, ast.Name) and node.func.value.id in self.helpers.get("program", ()):
                    for arg in node.args:
                        if _string(arg) == "--":
                            break
                        names = _names_in(arg) & tainted
                        if names and not _option_with_value(arg):
                            hit("program_args", node, f"the tool argument {sorted(names)[0]} is passed to "
                                                      f"{node.func.value.id}.run() before any \"--\": a value "
                                                      "starting with - is read as an option (sort -o<file> "
                                                      "writes a file); put \"--\" before the arguments a model "
                                                      "chooses, or check them", f"{node.func.value.id}.run()")
                            break
                if follow and isinstance(node.func, ast.Name) and \
                        (node.func.id in self.functions or node.func.id in self.lambdas) and \
                        node.func.id != getattr(fn, "name", None) and node.func.id not in self._scope_bindings(fn):
                    helper = self.functions.get(node.func.id) or self.lambdas[node.func.id]
                    if id(helper) in surfaces or (helper not in self.tree.body and
                                                  node.func.id not in self.lambdas):
                        continue
                    summary = self._helper_summary(node.func.id)
                    if not summary:
                        continue
                    arguments = helper.args
                    positional = [a.arg for a in [*arguments.posonlyargs, *arguments.args]]
                    passed = list(zip(positional, node.args)) + [(k.arg, k.value) for k in node.keywords if k.arg]
                    for param, value in passed:
                        names = _names_in(value) & tainted
                        if names and param in summary:
                            rule, sink = summary[param][0]
                            hit(rule, node, f"the tool argument {sorted(names)[0]} reaches {node.func.id}(), which "
                                            f"passes it to {sink}: the same as calling it here", sink)
                            break
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                if _names_in(node.right) & tainted and not isinstance(node.left, ast.Constant):
                    found = sorted(_names_in(node.right) & tainted)[0]
                    hit("path_taint", node, f"the tool argument {found} is joined to a path with '/': it can name "
                                            "any file (.., absolute paths, links); use a declared file root", "'/'")
        return hits

    def _tool_rules(self, fn, options, net_functions):
        read_only = isinstance(options.get("read_only"), ast.Constant) and options["read_only"].value is True
        open_world = isinstance(options.get("open_world"), ast.Constant) and options["open_world"].value is True
        uses_network = False
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and node.id in self.helpers.get("upstream", ()):
                uses_network = True
            if isinstance(node, ast.Call):
                resolved = self.resolve(node.func) or ""
                if self._net_call(node, resolved) or (
                        isinstance(node.func, ast.Name) and node.func.id in net_functions):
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
