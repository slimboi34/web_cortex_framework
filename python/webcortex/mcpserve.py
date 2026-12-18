"""`webcortex mcp serve --stdio`: the app as an MCP server on stdin/stdout.

The protocol owns the process's stdout. Before anything else runs, the real
stdout is duplicated to a private descriptor for the protocol, descriptor 1 is
pointed at stderr and ``sys.stdout`` becomes ``sys.stderr``, so a handler's
``print()`` (or a C extension writing to stdout) can never corrupt the stream.
Stdin likewise belongs to the protocol; handlers read an empty file.

Identity comes from the environment, as the MCP spec has it for stdio:
``WEBCORTEX_API_KEY`` / ``WEBCORTEX_TOKEN`` through the app's authenticator
(a refused credential stops the server, WC603), else ``--scopes`` granted by
whoever launched the process, else anonymous. ``webcortex:admin`` is never
implied. No port is bound; watchers and device sockets do not start.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable


def claim_stdio() -> tuple[int, int]:
    """Take descriptors 0 and 1 for the protocol; return ``(in, out)``
    duplicates (OS handles on Windows)."""
    try:
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - a closed stdout has nothing to flush
        pass
    proto_in, proto_out = os.dup(0), os.dup(1)
    os.dup2(2, 1)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdout = sys.stderr
    sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115 - lives as long as the process
    if os.name == "nt":
        import msvcrt

        return msvcrt.get_osfhandle(proto_in), msvcrt.get_osfhandle(proto_out)
    return proto_in, proto_out


def note(message: str) -> None:
    print(f"webcortex mcp: {message}", file=sys.stderr, flush=True)


def serve(load_app: Callable[[], Any], *, scopes: Any = None, workers: int | None = None,
          cwd: str | None = None, claimed: tuple[int, int] | None = None) -> int:
    """Serve until stdin ends; return the exit status."""
    fds = claimed or claim_stdio()
    if cwd:
        os.chdir(cwd)
    from .local import IdentityError, LocalApp

    try:
        app = load_app()
    except Exception as e:  # noqa: BLE001 - reported, not raised: stdout is the protocol
        code = getattr(e, "code", "WC102")
        note(f"[{code}] {getattr(e, 'message', e)}")
        return 8
    try:
        local = LocalApp(app, workers=workers)
    except (ValueError, RuntimeError) as e:
        note(f"[WC101] {e}")
        return 8
    try:
        try:
            principal = local.principal(scopes=scopes, who="stdio")
        except IdentityError as e:
            note(f"[WC603] {e.message}. Check WEBCORTEX_API_KEY / WEBCORTEX_TOKEN; a refused credential "
                 "never falls back to anonymous.")
            return 4
        held = ", ".join(principal.get("scopes") or []) or "none"
        note(f"serving {app.name} over stdio (MCP 2026-07-28, and initialize for 2025-11-25 and older) "
             f"as {principal['id']} with scopes [{held}]")
        auth = app._auth
        if principal.get("kind") == "anonymous" and (auth.get("api_keys") or auth.get("jwt")):
            note("this app has authentication and no credential was given, so every scoped tool is hidden. "
                 "Set WEBCORTEX_API_KEY (or WEBCORTEX_TOKEN), or pass --scopes a,b to grant scopes explicitly.")
        summary = json.loads(local._core.serve_stdio(fds[0], fds[1], json.dumps(principal)))
        if summary.get("abandoned"):
            note(f"{summary['abandoned']} request(s) still running at shutdown were abandoned")
        return 0
    finally:
        local.close()
