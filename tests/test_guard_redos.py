"""No regex in the shared guard files backtracks catastrophically (the "ReDoS bounds" change,
Jongo 9bd80e3, from WebCortex's change request).

The redactor's patterns are timed by the shared vectors (redaction_time, redaction_long, in
test_guard_vectors.py); these cases cover the lint's and the install code's patterns, as Jongo's
test of the same name does, and the redactor where WebCortex calls it: the traceback scrub.
"""
from __future__ import annotations

import time

import pytest

from webcortex._bridge import _scrub
from webcortex.guard import _core, _install, _lint

CASES = [
    ("core placeholder", lambda: _core._PLACEHOLDERS.match("<" + "x" * 1_000_000)),
    ("core shorthand", lambda: _core._SHORTHAND.match("0" * 100_000 + "x")),
    ("lint allowance", lambda: _lint._ALLOW.search("# guard: allow " + "a " * 50_000 + "!")),
    ("lint system tag", lambda: _lint._INSTRUCTION[2][0].search("<" + " " * 200_000 + "x")),
    ("lint instructions tag", lambda: _lint._INSTRUCTION[3][0].search("<" + " " * 200_000 + "x")),
    ("lint ignore previous", lambda: _lint._INSTRUCTION[0][0].search(("ignore" + " " * 40 + "all" + " " * 40)
                                                                     * 20_000)),
    ("lint do not tell", lambda: _lint._INSTRUCTION[1][0].search(("do" + " " * 40 + "not" + " " * 40) * 20_000)),
    ("lint you must", lambda: _lint._INSTRUCTION[4][0].search(("you" + " " * 60) * 20_000)),
    ("lint blob", lambda: _lint._INSTRUCTION[5][0].search(("a" * 199 + " ") * 5_000)),
    ("lint private key", lambda: _lint._CREDENTIAL_LITERAL.search(("-----BEGIN " + "A" * 60 + "!") * 10_000)),
    ("install toml header", lambda: _install._TOML_HEADER.match("[" + " " * 200_000 + "x")),
    ("install toml header long", lambda: _install._TOML_HEADER.match(" " * 64 + "[" + "a" * 1_000_000)),
    ("traceback scrub", lambda: _scrub("://a:" * 200_000 + "token=" * 100_000 + "Bearer " * 100_000)),
]


@pytest.mark.parametrize("name, run", CASES, ids=[c[0] for c in CASES])
def test_pattern_is_linear(name, run):
    started = time.perf_counter()
    run()
    assert time.perf_counter() - started < 1.0, name


def test_bounded_patterns_still_find_what_they_did():
    assert _lint._INSTRUCTION[2][0].search("< / system >") and _lint._INSTRUCTION[2][0].search("<system>")
    assert _lint._INSTRUCTION[0][0].search("please ignore   all  the previous text")
    assert _lint._CREDENTIAL_LITERAL.search("-----BEGIN RSA PRIVATE KEY-----")
    match = _install._TOML_HEADER.match("  [ mcp_servers.acme ]  # comment")
    assert match and match.group(1).strip() == "mcp_servers.acme"
    assert _scrub("postgres://u:hunter2hunter2@db/x " * 3).count("***@") == 3
