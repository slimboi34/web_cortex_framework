"""Killer tests from the mutation pass over python/webcortex/guard/__init__.py (2.11; oss-dev
playbook B): 28 of 81 mutants survived the first pass, all in how a guard refusal becomes an
error (its HTTP status, hint, `retryable` and `retry_after`). Each test below pins one of them.
The status table is checked against the error catalogue (errors.rs), an independent source; the
pass also found a dead WC216 entry with a status the catalogue disagrees with (removed)."""
from __future__ import annotations

import pytest

from webcortex import errors, guard
from webcortex.guard import GuardError, RefusingUpstream, code_for, status_for, to_error


@pytest.mark.parametrize("code", sorted(guard._STATUS))
def test_every_status_matches_the_catalogue(code):
    entry = errors.lookup(code)
    assert entry is not None, f"{code} is not in the catalogue"
    if entry["status"] is None:  # boot codes the catalogue gives no status: the guard's own choice
        assert guard._STATUS[code] == {"WC106": 503, "WC101": 500}[code]
    else:
        assert guard._STATUS[code] == entry["status"], code


def test_every_reason_maps_to_a_catalogued_code_with_a_status():
    for (kind, reason), code in guard.CODES.items():
        assert errors.lookup(code) is not None, (kind, reason, code)
        assert code in guard._STATUS or code in ("WC706", "WC210", "WC712"), (kind, reason, code)


@pytest.mark.parametrize("upstream, reason, want", [
    (None, "upstream_status", 502), ("418", "upstream_status", 502), (404, "upstream_invalid", 502),
    (401, "upstream_status", 403), (403, "upstream_status", 403), (404, "upstream_status", 404),
    (429, "upstream_status", 429), (400, "upstream_status", 400), (418, "upstream_status", 400),
    (499, "upstream_status", 400), (500, "upstream_status", 502), (503, "upstream_status", 502),
    (399, "upstream_status", 502), (302, "upstream_status", 502),
])
def test_an_upstream_error_status(upstream, reason, want):
    detail = {} if upstream is None else {"status": upstream}
    assert status_for(GuardError("net", reason, "x", detail)) == want


@pytest.mark.parametrize("kind, reason, want", [
    ("net", "tls_failed", 502), ("net", "timeout", 504), ("net", "unreachable", 504),
    ("proc", "timeout", 504), ("proc", "output_too_large", 502),
])
def test_network_and_program_failures(kind, reason, want):
    assert status_for(GuardError(kind, reason, "x")) == want


def test_an_unknown_reason_is_wc700_and_an_unknown_code_403():
    error = GuardError("net", "something_new", "x")
    assert code_for(error) == "WC700" and status_for(error) == 403
    assert status_for(error, "WC999") == 403


def test_a_reason_without_its_own_hint_gets_the_catalogue_hint():
    error = GuardError("fs", "special_file", "x")
    assert ("fs", "special_file") not in guard._HINTS
    assert to_error(error).hint == errors.hint("WC708")


def test_a_reason_with_its_own_hint_keeps_it():
    assert to_error(GuardError("fs", "read_only", "x")).hint == guard._HINTS[("fs", "read_only")]


def test_a_missing_secret_hint_names_the_secret():
    hint = to_error(GuardError("secret", "missing", "x", {"secret": "ACME_TOKEN"})).hint
    assert "Set ACME_TOKEN" in hint and "ACME_TOKEN_FILE" in hint and "NAME_FILE" not in hint
    plain = to_error(GuardError("secret", "missing", "x")).hint
    assert "Set it" in plain and "NAME_FILE" in plain
    other = to_error(GuardError("fs", "read_only", "x", {"secret": "ACME_TOKEN"})).hint
    assert "ACME_TOKEN" not in other, "only a secret refusal names the secret"


@pytest.mark.parametrize("error, retryable", [
    (GuardError("net", "unreachable", "x"), True),
    (GuardError("limit", "concurrency", "x"), True),
    (GuardError("net", "upstream_status", "x", {"status": 429}), True),
    (GuardError("net", "upstream_status", "x", {"status": 500}), True),
    (GuardError("net", "upstream_status", "x", {"status": 404}), False),
    (GuardError("net", "upstream_status", "x", {"status": 403}), False),
    (GuardError("fs", "path_refused", "x"), False),
    (GuardError("fs", "path_refused", "x", retryable=True), True),
    (GuardError("net", "unreachable", "x", retryable=False), False),
])
def test_retryable(error, retryable):
    refusal = to_error(error)
    assert refusal.extra == {"capability": error.kind, "retryable": retryable}
    assert refusal.extra["retryable"] is retryable


@pytest.mark.parametrize("value, sent", [(30, 30), (0, 0), (-1, None), (True, None), ("30", None), (2.5, None)])
def test_retry_after(value, sent):
    refusal = to_error(GuardError("net", "upstream_status", "x", {"status": 429, "retry_after": value}))
    assert getattr(refusal, "retry_after", None) == sent


def test_the_error_carries_code_status_and_message():
    refusal = to_error(GuardError("fs", "too_large", "too big"))
    assert (refusal.status, refusal.code, refusal.message) == (413, "WC709", "too big")


def test_a_refusing_upstream_says_why_and_refuses_every_call():
    handle = RefusingUpstream("acme", GuardError("net", "scheme_not_allowed", "plain http"))
    assert repr(handle) == "<Upstream acme (refused: scheme_not_allowed)>"
    for method in ("request", "get", "head", "post", "put", "patch", "delete", "url"):
        with pytest.raises(GuardError) as caught:
            getattr(handle, method)("/x")
        assert (caught.value.kind, caught.value.reason) == ("net", "scheme_not_allowed")


@pytest.mark.parametrize("testing, refused", [(None, True), ("0", True), ("1", False)])
def test_replace_is_refused_outside_tests(testing, refused):
    """A served app cannot move a declared origin at run time: replace() outside pytest needs
    WEBCORTEX_TESTING=1 (the survivor of the second pass)."""
    import os
    import subprocess
    import sys

    code = ("from webcortex import ToolServer\n"
            "from webcortex.guard import GuardError\n"
            "app = ToolServer('t')\n"
            "api = app.upstream('api', 'https://api.example.com')\n"
            "try:\n"
            "    api.replace('http://127.0.0.1:9', allow_private=True, allow_http=True)\n"
            "    print('replaced')\n"
            "except GuardError as exc:\n"
            "    print(exc.reason)\n")
    env = {k: v for k, v in os.environ.items() if k != "WEBCORTEX_TESTING"}
    if testing is not None:
        env["WEBCORTEX_TESTING"] = testing
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env)
    assert done.stdout.strip() == ("declared_in_call" if refused else "replaced"), done.stderr
