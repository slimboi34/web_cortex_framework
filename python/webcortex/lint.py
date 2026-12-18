"""`webcortex check`'s security lints for the files that hold an app's tools (WC740-WC753).

    from webcortex.lint import lint_app
    report = lint_app(app)   # {"problems": [...], "warnings": [...], "allowed": [...], "files": [...]}

The rule engine is the shared, framework-neutral :mod:`webcortex.guard._lint` (the same bytes as
Jongo's); this module finds the files to read (the source of every tool, resource and prompt
function, and the module that declares the app), builds the engine's configuration from the live
app (declared helpers, the definitions lock, the pyproject pin, strict mode) and maps the engine's
rule ids to WebCortex's codes. Proxy tools have no code to read. Nothing is imported or run.

Problems (`webcortex check` exits 1): WC740 shell, WC743 SQL built from strings, WC744
eval/exec/pickle, WC746 stdout, WC752 token passthrough. The rest are warnings. A line may carry
``# guard: allow WC741 <reason>``: the finding is then listed under ``allowed``, with the reason.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

__all__ = ["lint_app", "RULE_CODES", "PROBLEM_CODES", "find_pyproject", "lock_path"]

RULE_CODES = {
    "shell": "WC740", "net_bypass": "WC741", "path_taint": "WC742", "sql_string": "WC743", "unsafe_eval": "WC744",
    "secret_env": "WC745", "stdout": "WC746", "description": "WC747", "read_only_writes": "WC748",
    "open_world": "WC749", "lock": "WC750", "pin": "WC751", "passthrough": "WC752", "undeclared": "WC753",
    "program_args": "WC755", "unparsed": "WC756",
}
PROBLEM_CODES = frozenset({"WC740", "WC743", "WC744", "WC746", "WC752", "WC755", "WC756"})
CONFIG_DECORATORS = {"tool": ["tool"], "resource": ["mcp_resource", "resource"], "prompt": ["mcp_prompt", "prompt"]}


def _source_file(fn: Any) -> str | None:
    import inspect

    fn = inspect.unwrap(fn)
    code = getattr(fn, "__code__", None) or getattr(getattr(fn, "__call__", None), "__code__", None)
    name = getattr(code, "co_filename", None)
    if not name or name.startswith("<") or not os.path.exists(name):
        return None
    return os.path.realpath(name)


def _framework_file(path: str) -> bool:
    package = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    return path == package or path.startswith(package + os.sep)


def _app_module_file(app: Any) -> str | None:
    module = sys.modules.get(getattr(app, "_module", None) or "")
    file = getattr(module, "__file__", None)
    return os.path.realpath(file) if file and os.path.exists(file) else None


def _files(app: Any) -> list[str]:
    files: list[str] = []
    functions = list(getattr(app, "_surface_functions", []))
    for fn in functions:
        path = _source_file(fn)
        if path and not _framework_file(path) and path not in files:
            files.append(path)
    if functions or getattr(app, "_tools_only", False):
        module = _app_module_file(app)
        if module and not _framework_file(module) and module not in files:
            files.insert(0, module)
    return files


def find_pyproject(app: Any) -> Path | None:
    """The pyproject.toml of the project holding the app's module (None for an installed package)."""
    module = _app_module_file(app)
    if not module or "site-packages" in module or "dist-packages" in module:
        return None
    here = Path(module).parent
    for directory in (here, *here.parents):
        candidate = directory / "pyproject.toml"
        if candidate.is_file():
            return candidate
        if (directory / ".git").exists():
            return None
    return None


def lock_path(app: Any) -> Path | None:
    pyproject = find_pyproject(app)
    return pyproject.parent / "tools.lock" if pyproject is not None else None


def _texts(app: Any) -> list[dict]:
    """Argument descriptions in the tools' input schemas: text the source alone does not show."""
    out = []
    for route in app._routes:
        if not route["tool"].get("expose"):
            continue
        properties = (route.get("input_schema") or {}).get("properties") or {}
        for arg, schema in properties.items():
            text = schema.get("description") if isinstance(schema, dict) else None
            if isinstance(text, str):
                name = route["tool"].get("name") or route["path"]
                out.append({"text": text, "where": f"the description of {name}'s argument {arg}",
                            "file": _app_module_file(app), "line": 1})
    instructions = app._mcp_settings().get("instructions")
    if instructions:
        out.append({"text": instructions, "where": "the server's instructions", "file": _app_module_file(app),
                    "line": 1})
    return out


def config_for(app: Any, prog: str | None = None) -> dict:
    config: dict = {"codes": dict(RULE_CODES), "texts": _texts(app), "decorators": CONFIG_DECORATORS}
    tool_server = bool(getattr(app, "_tools_only", False))
    pyproject = find_pyproject(app)
    module = _app_module_file(app)
    if tool_server and pyproject is not None:
        try:
            from .standalone import digest

            current = digest(app)["sha256"]
        except Exception:  # noqa: BLE001 - the lock check reports what it can
            current = None
        config["lock"] = {"path": str(pyproject.parent / "tools.lock"), "current": current, "required": True,
                          "file": module, "line": 1, "command": f"{prog or app.name} mcp pin --write"}
    if pyproject is not None and (tool_server or getattr(app, "_surface_functions", None)):
        config["pin"] = {"pyproject": str(pyproject), "package": "web-cortex-framework"}
    if tool_server:
        policy = app._policy
        declared = bool(policy.net or policy.roots or policy.programs)
        config["server"] = {"undeclared": not declared and policy.enforce != "strict", "file": module, "line": 1}
    return config


def _relative(path: Any, root: Path) -> str | None:
    if not path:
        return None
    try:
        return str(Path(path).resolve().relative_to(root.resolve()))
    except (ValueError, OSError):
        return str(path)


def lint_app(app: Any, prog: str | None = None) -> dict:
    """The security lints for ``app``: ``{"problems", "warnings", "allowed", "files"}``; each
    entry ``{kind, code, rule, message, file, line, hint}`` (``reason`` when allowed). An app
    with no tools, resources or prompts (and not a tool server) is not linted."""
    from .errors import hint as catalogue_hint
    from .guard._lint import lint

    files = _files(app)
    config = config_for(app, prog)
    findings = lint(files, config) if files or config.get("lock") or config.get("pin") or config.get("server") else []
    root = Path.cwd()
    report: dict = {"problems": [], "warnings": [], "allowed": [], "files": [_relative(f, root) for f in files]}
    for finding in findings:
        code = RULE_CODES.get(finding["rule"], "WC747")
        entry = {"kind": "security", "code": code, "rule": finding["rule"], "message": finding["message"],
                 "file": _relative(finding.get("file"), root), "line": finding.get("line"),
                 "hint": catalogue_hint(code)}
        if finding.get("allowed"):
            entry["reason"] = finding.get("reason")
            report["allowed"].append(entry)
        elif code in PROBLEM_CODES:
            report["problems"].append(entry)
        else:
            report["warnings"].append(entry)
    # Declarations worth a reviewer's eye: upstreams that loosen the defaults, a handle a plain
    # app could not build, and actuators on a tools-only server.
    for name, up in sorted(app._upstreams.items()):
        flags = [f for f in ("allow_http", "allow_private") if up.get(f)]
        if flags:
            report["warnings"].append({
                "kind": "capability", "code": "WC702" if "allow_private" in flags else "WC701", "name": name,
                "message": f"the upstream {name} ({up['base_url']}) sets {' and '.join(f + '=True' for f in flags)}",
                "hint": "Fine for a local service or a test; an API on the internet wants https and neither flag.",
                "file": None, "line": None})
    for note in getattr(app, "_guard_notes", []):
        report["warnings"].append({
            "kind": "capability", "code": note["code"], "name": note["upstream"], "file": None, "line": None,
            "message": f"the upstream {note['upstream']}: {note['message']}; its proxy routes work, its handle "
                       "refuses every call",
            "hint": "Declare it with allow_http=True / allow_private=True if a local plain-http service is intended."})
    if getattr(app, "_tools_only", False):
        for route in app._routes:
            if route.get("actuator"):
                report["warnings"].append({
                    "kind": "capability", "code": "WC753", "name": route["path"], "file": None, "line": None,
                    "message": f"the tool server declares an actuator ({route['method']} {route['path']}): a tool "
                               "server has no emergency stop anyone could reach, so it is always refused",
                    "hint": "Serve actuators from a full app (webcortex run), where the emergency stop lives."})
    if files:
        # Review round 3 (H4): the lint reads source; it is a best-effort aid, not a proof.
        from .guard._lint import NOTICE

        report["note"] = NOTICE
    return report
