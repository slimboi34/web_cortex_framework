"""`ToolServer`: a package that is its own MCP server and agent CLI, for another system.

    # src/acme_tools/server.py
    from webcortex import ToolServer

    app = ToolServer("acme", instructions="Acme tracker tools.")
    token = app.secret("ACME_API_TOKEN")
    acme = app.upstream("acme", "https://api.acme.com/v1", bearer=token)

    @app.tool(read_only=True, open_world=True)
    def get_issue(issue_id: int) -> dict:
        \"\"\"One issue by id.\"\"\"
        return acme.get("/issues/{id}", id=issue_id).json()

    main = app.main          # [project.scripts] acme = "acme_tools.server:main"

Then ``uvx acme-tools==1.2.0 mcp serve`` (stdio), ``acme get_issue --issue-id 7``,
``acme mcp serve --http --token-env ACME_MCP_TOKEN``, ``acme mcp install --client
claude-code`` and ``acme doctor``. See docs/tool-servers.md.

A ToolServer is a WebCortex app with the tool-server defaults: its version is the owning
distribution's; the built-in ``webcortex_*`` tools are off; strict mode is on; it serves
only MCP over HTTP (no tool routes, no control plane) and checks ``Host``; a tool call has
60 s, 1 MiB of output and 8 calls at once; an upstream that needs ``allow_http`` or
``allow_private`` and lacks it is a declaration error rather than a ``check`` note.
"""

from __future__ import annotations

import importlib.metadata
import sys
from typing import Any, NoReturn, Sequence

from .app import WebCortex


def owning_distribution(package: str | None, module: str | None) -> tuple[str | None, str]:
    """``(distribution, version)`` for ``package``, else for the distribution that owns
    ``module``'s top-level package; ``(None, "0+local")`` when there is none (a script, a
    source checkout that is not installed).

    The usual case (``acme_tools`` from ``acme-tools``) is two direct lookups; the full scan
    of every installed distribution (half a second in a large environment) runs only for a
    module that lives in site-packages under a name its distribution does not share."""
    name = package
    if name is None and module and module != "__main__":
        top = module.split(".")[0]
        for candidate in dict.fromkeys((top, top.replace("_", "-"))):
            try:
                dist = importlib.metadata.distribution(candidate)
            except importlib.metadata.PackageNotFoundError:
                continue
            if _owns(dist, top):
                name = candidate
                break
        if name is None and _installed(sys.modules.get(module)):
            try:
                owners = importlib.metadata.packages_distributions().get(top) or []
            except Exception:  # noqa: BLE001 - a broken metadata entry must not stop the server
                owners = []
            name = owners[0] if owners else None
    if name is None:
        return None, "0+local"
    try:
        return importlib.metadata.distribution(name).metadata["Name"] or name, importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return (name if package else None), "0+local"


def _owns(dist: Any, top: str) -> bool:
    """Whether ``dist`` ships the top-level package ``top`` (its files, or top_level.txt)."""
    try:
        listed = (dist.read_text("top_level.txt") or "").split()
        if top in listed:
            return True
        files = dist.files or []
    except Exception:  # noqa: BLE001
        return False
    return any(f.parts and f.parts[0] in (top, f"{top}.py") for f in files) or not files


def _installed(module: Any) -> bool:
    path = str(getattr(module, "__file__", "") or "")
    return "site-packages" in path or "dist-packages" in path


class ToolServer(WebCortex):
    """A WebCortex app that is a standalone tool server: an MCP server (stdio and HTTP) and an
    agent CLI for another system, with secure defaults. See the module docstring."""

    def __init__(
        self,
        name: str,
        *,
        version: str | None = None,
        description: str = "",
        instructions: str | None = None,
        package: str | None = None,
        request_timeout: int = 60,
        tool_max_output: int = 1_048_576,
        tool_max_concurrent: int = 8,
        audit: str | None = None,
        allowed_hosts: Sequence[str] | None = None,
        max_connections: int = 64,
        max_connections_per_peer: int | None = 8,
        max_connections_per_loopback_peer: int | None = 32,
        stuck_grace: int | None = 60,
        **kw: Any,
    ) -> None:
        caller = sys._getframe(1).f_globals.get("__name__")
        dist, found = owning_distribution(package, caller)
        super().__init__(name, description=description or instructions or "", version=version or found,
                         request_timeout=request_timeout, tool_max_output=tool_max_output,
                         tool_max_concurrent=tool_max_concurrent, audit=audit, allowed_hosts=allowed_hosts,
                         max_connections=max_connections, **kw)
        self.mcp(builtins=False, instructions=instructions)
        self._tools_only = True
        # Served standalone (`mcp serve`), a server whose every tool slot is held by bodies
        # past their timeout for this long reports unhealthy and exits with status 7, so the
        # harness restarts it (decision D3). None: never.
        self._stuck_grace_config = int(stuck_grace) if stuck_grace else None
        # One peer address holds at most this many connections (review round 2, J1); loopback too.
        self._max_connections_per_peer = int(max_connections_per_peer) if max_connections_per_peer else None
        # Every local client shares 127.0.0.1 (or ::1): loopback gets more (review round 4).
        self._max_connections_per_loopback_peer = (int(max_connections_per_loopback_peer)
                                                   if max_connections_per_loopback_peer else None)
        self._module = caller
        self._policy.enforce = "strict"
        self._package = {"name": dist, "version": version or found} if dist else None

    def main(self, argv: Sequence[str] | None = None) -> NoReturn:
        """The console-script entry: ``[project.scripts] acme = "acme_tools.server:main"``.
        Standalone: what tool code writes to stderr or logs is redacted (``redact_stdio``)."""
        from .agentcli import seal_stdout
        from .standalone import redact_stdio

        redact_stdio()
        code = self.cli(argv)
        seal_stdout()  # until exit: an atexit handler can't add to the envelope (review round 3, J5)
        raise SystemExit(code)
