"""Capability guards for tool servers: the helpers that do the dangerous parts.

    from webcortex import ToolServer
    app = ToolServer("acme")
    token = app.secret("ACME_API_TOKEN")
    acme = app.upstream("acme", "https://api.acme.com/v1", bearer=token)
    data = app.files("data", "~/acme-data")

The checks live in :mod:`webcortex.guard._core`, which is framework-neutral and byte-identical
in Jongo (``tests/test_guard_sync.py`` pins its sha256). This package re-exports it and maps
its refusals, ``GuardError(kind, reason)``, to WebCortex's codes: :data:`CODES` and
:func:`to_error`. A ``GuardError`` a tool raises (or lets escape) reaches every surface as that
code, with ``capability`` (the kind) and ``retryable`` in the error and the exit status of the
shared agent-CLI contract (403 refusals exit 4, a missing secret 8, an unreachable upstream 7).
"""
from __future__ import annotations

from typing import Any

from ._core import (  # noqa: F401
    CORE_VERSION, KINDS, REDACTOR, Completed, GuardError, HttpClient, Origin, Policy, Program, Redactor, Response,
    Root, Secret, Upstream, after_options, audit_record, canonical_json, classify_ip, deadline_scope,
    definitions_digest, redact, refuse_options, remaining, run_program, scope, sqlite_readonly, strip_invisible,
    trusted, upstream_log, validate_audit, vet_url,
)

#: ``(kind, reason)`` of a :class:`GuardError` -> the WebCortex code it is reported as.
CODES: dict[tuple[str, str], str] = {
    **{("net", r): "WC701" for r in ("origin_not_allowed", "scheme_not_allowed", "userinfo", "url_invalid",
                                     "backslash", "control_character", "host_invalid", "ip_shorthand",
                                     "origin_invalid")},
    ("net", "address_refused"): "WC702",
    ("net", "redirect_refused"): "WC703",
    ("net", "response_too_large"): "WC217",
    ("net", "unreachable"): "WC210",
    ("net", "timeout"): "WC210",
    ("net", "tls_failed"): "WC210",
    ("net", "upstream_status"): "WC706",
    ("net", "upstream_invalid"): "WC706",
    ("fs", "path_refused"): "WC707",
    ("fs", "symlink"): "WC708",
    ("fs", "hardlink"): "WC708",
    ("fs", "special_file"): "WC708",
    ("fs", "too_large"): "WC709",
    ("fs", "read_only"): "WC710",
    ("fs", "not_found"): "WC720",
    ("fs", "root_invalid"): "WC101",
    ("proc", "not_declared"): "WC711",
    ("proc", "shell_string"): "WC711",
    ("proc", "argument_invalid"): "WC711",
    ("proc", "not_found"): "WC721",
    ("proc", "timeout"): "WC712",
    ("proc", "output_too_large"): "WC712",
    ("secret", "missing"): "WC106",
    ("secret", "too_short"): "WC106",
    ("secret", "placeholder"): "WC106",
    ("secret", "name_invalid"): "WC101",
    ("secret", "not_a_secret"): "WC101",
    ("limit", "timeout"): "WC203",
    ("limit", "input_too_large"): "WC204",
    ("limit", "output_too_large"): "WC716",
    ("limit", "concurrency"): "WC717",
    ("policy", "tripwire"): "WC719",
    ("policy", "header_invalid"): "WC722",
    ("policy", "path_invalid"): "WC722",
    ("policy", "enforce_invalid"): "WC101",
    ("policy", "declared_in_call"): "WC700",
}

#: The HTTP status a refusal is answered with, when it is the same for every reason of a code.
_STATUS = {"WC700": 403, "WC701": 403, "WC702": 403, "WC703": 403, "WC707": 403, "WC708": 403, "WC709": 413,
           "WC710": 403, "WC711": 403, "WC719": 403, "WC720": 404, "WC721": 503, "WC722": 400, "WC106": 503,
           "WC101": 500, "WC203": 504, "WC204": 413, "WC217": 502, "WC716": 502, "WC717": 429}

#: A hint per reason, naming the declaration that would allow the call (principle P2); the
#: catalogue hint of the code otherwise.
_HINTS = {
    ("net", "origin_not_allowed"): "Declare the API with app.upstream(name, \"<scheme>://<host>\") and call it "
                                   "through that handle.",
    ("net", "scheme_not_allowed"): "Use https, or pass allow_http=True to app.upstream(...) for a local plain-HTTP "
                                   "service.",
    ("net", "userinfo"): "Credentials are injected by name: app.upstream(..., bearer=app.secret(\"NAME\")).",
    ("net", "address_refused"): "For a local service pass allow_private=True to app.upstream(...); cloud metadata "
                                "addresses are never reachable.",
    ("net", "redirect_refused"): "Point the upstream at the final URL, or pass redirects=N to app.upstream(...) "
                                 "(each hop must stay within the declared origins).",
    ("net", "unreachable"): "The upstream did not answer: check it is up and reachable from this machine, then "
                            "retry.",
    ("net", "timeout"): "The upstream did not answer in time: retry later, or raise timeout_ms on app.upstream(...).",
    ("net", "tls_failed"): "The upstream's certificate did not verify for its host name; give a CA bundle with "
                           "ca_file= if it uses a private CA. Verification cannot be turned off.",
    ("net", "response_too_large"): "Ask the upstream for less (a page, a filter), or raise max_response_bytes on "
                                   "app.upstream(...) and max_output on the tool.",
    ("fs", "read_only"): "Declare the root with write=True: app.files(name, path, write=True).",
    ("fs", "symlink"): "Declare the root with symlinks=True to follow links that stay inside it.",
    ("fs", "hardlink"): "The file has other hard links (it may be a file outside the root); declare the root with "
                        "hardlinks=True if that is expected.",
    ("proc", "not_declared"): "Declare it: app.program(\"name\"), then run it through that handle with a list of "
                              "arguments.",
    ("proc", "shell_string"): "Pass a list of arguments; there is no shell.",
    ("proc", "argument_invalid"): "Put user values after '--' (guard.after_options), and pass str values without NUL.",
    ("secret", "missing"): "Set it in the server's environment (or NAME_FILE, a file holding it): the client's "
                           "env block, or --env-file for clients that pass none.",
    ("secret", "too_short"): "The value is shorter than the secret's min_length: check it was copied whole.",
    ("secret", "placeholder"): "The value is a placeholder (changeme, <token>...): set the real secret.",
    ("policy", "tripwire"): "Use the guard helper (app.upstream, app.files, app.program) or declare the "
                            "capability. Strict mode is a tripwire, not a sandbox.",
    ("policy", "declared_in_call"): "Declare capabilities at module level, next to the app, not inside a tool.",
}


def code_for(error: GuardError) -> str:
    """The WebCortex code for a guard refusal (WC700 when its reason has none of its own)."""
    return CODES.get((error.kind, error.reason), "WC700")


def status_for(error: GuardError, code: str | None = None) -> int:
    """The HTTP status a guard refusal is answered with (PLAN-shared 6.4 through the exit table)."""
    code = code or code_for(error)
    if code == "WC706":
        upstream = error.detail.get("status")
        if not isinstance(upstream, int) or error.reason == "upstream_invalid":
            return 502
        if upstream in (401, 403):
            return 403
        if upstream in (404, 429):
            return upstream
        if 400 <= upstream < 500:
            return 400
        return 502
    if code == "WC210":
        return 502 if error.reason == "tls_failed" else 504
    if code == "WC712":
        return 504 if error.reason == "timeout" else 502
    return _STATUS.get(code, 403)


def to_error(error: GuardError) -> Any:
    """``error`` as the HTTPError every surface reports: its code, status and a hint that names
    the declaration to add; ``capability`` and ``retryable`` ride along in the error object."""
    from .._bridge import HTTPError

    code = code_for(error)
    hint = _HINTS.get((error.kind, error.reason))
    if hint is None:
        from ..errors import hint as catalogue_hint

        hint = catalogue_hint(code)
    if error.kind == "secret" and error.detail.get("secret"):
        hint = hint.replace("Set it", f"Set {error.detail['secret']}").replace("NAME_FILE",
                                                                              f"{error.detail['secret']}_FILE")
    refusal = HTTPError(status_for(error, code), error.message, code=code, hint=hint)
    retryable = error.retryable
    if retryable is None:
        retryable = code in ("WC210", "WC717") or (code == "WC706" and refusal.status in (429, 502))
    refusal.extra = {"capability": error.kind, "retryable": bool(retryable)}
    retry_after = error.detail.get("retry_after")
    if isinstance(retry_after, int) and not isinstance(retry_after, bool) and retry_after >= 0:
        refusal.retry_after = retry_after
    return refusal


# ------------------------------------------------------------------ the app's upstream handle --

import contextvars as _contextvars  # noqa: E402
import os as _os  # noqa: E402
import sys as _sys  # noqa: E402

#: The calling tool's ``max_output`` (bytes), set for the duration of a tool call.
TOOL_MAX_OUTPUT: _contextvars.ContextVar = _contextvars.ContextVar("webcortex_tool_max_output", default=None)


class AppUpstream(Upstream):
    """:class:`Upstream` as ``app.upstream(...)`` returns it: inside a tool call it reads at most
    the smaller of its own ``max_response_bytes`` and the tool's ``max_output``, and
    :meth:`replace` (pointing it at a fake upstream) is for tests only."""

    @property
    def max_response_bytes(self) -> int:  # type: ignore[override]
        cap = TOOL_MAX_OUTPUT.get()
        return self._own_max if cap is None else min(self._own_max, cap)

    @max_response_bytes.setter
    def max_response_bytes(self, value: int) -> None:
        self._own_max = int(value)

    def replace(self, base_url: str, **changes: Any) -> Upstream:
        """A copy pointed at ``base_url`` (a fake upstream on 127.0.0.1 in a test). Refused
        outside pytest unless ``WEBCORTEX_TESTING=1``: in a served app it would move a declared
        origin at run time."""
        if "pytest" not in _sys.modules and _os.environ.get("WEBCORTEX_TESTING") != "1":
            raise GuardError("policy", "declared_in_call", f"{self.name}.replace() is for tests (pytest, or "
                                                           "WEBCORTEX_TESTING=1)")
        changes.setdefault("max_response_bytes", self._own_max)
        return super().replace(base_url, **changes)


class AppSecret(Secret):
    """:class:`Secret` as ``app.secret(...)`` returns it: each value it loads (at start, and on
    every :meth:`reload`, as a rotated ``NAME_FILE`` or a refreshed token does) is also given to
    the runtime's result hygiene, so a rotated value is masked in results too (review round 1:
    only the Python redactor learned it)."""

    __slots__ = ()

    def _load(self) -> None:
        super()._load()
        value = self._value
        if value:
            try:
                from .. import _core

                register = getattr(_core, "register_secret", None)
                if register is not None and self.problem() != "placeholder":
                    register(self.name, value)
                    if value.strip() != value:
                        register(self.name, value.strip())
            except ImportError:  # pragma: no cover - the extension is always there
                pass


class RefusingUpstream:
    """The handle of an upstream a plain app declared without the flags its URL needs (plain
    http, or a private address): every call raises the refusal; ``webcortex check`` lists it."""

    def __init__(self, name: str, error: GuardError) -> None:
        self.name = name
        self.error = error

    def _refuse(self, *args: Any, **kwargs: Any) -> Any:
        raise GuardError(self.error.kind, self.error.reason, self.error.message, self.error.detail)

    request = get = head = post = put = patch = delete = url = _refuse

    def __repr__(self) -> str:
        return f"<Upstream {self.name} (refused: {self.error.reason})>"
