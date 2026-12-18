"""The shared conformance vectors (tests/agent_security_vectors.json), run against the guard core.

The vectors file and python/webcortex/guard/_core.py are byte-identical in Jongo and WebCortex: both
projects run the same cases, so a URL, a path, an argv or a redaction is judged the same way
whichever framework a tool server is built on. Runtime cases that need a server or a file
system (redirects, symlink races) live in test_guard_http.py and test_guard_fs.py; the last
test here checks each one named in the vectors has a test there.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from webcortex.guard import _core as core

VECTORS = json.loads((Path(__file__).parent / "agent_security_vectors.json").read_text(encoding="utf-8"))


def _policy(entries) -> core.Policy:
    policy = core.Policy()
    for entry in entries:
        policy.add_origin(core.Origin.parse(entry["origin"], allow_private=entry.get("allow_private", False)))
    return policy


URL_POLICY = _policy(VECTORS["url"]["policy"])


@pytest.mark.parametrize("case", VECTORS["url"]["allowed"], ids=lambda c: c["url"][:60])
def test_url_allowed(case):
    origin, host, port, target = core.vet_url(URL_POLICY, case["url"])
    assert (host, port, target) == (case["host"], case["port"], case["target"])
    assert origin in URL_POLICY.net


@pytest.mark.parametrize("case", VECTORS["url"]["refused"], ids=lambda c: repr(c["url"])[:60])
def test_url_refused(case):
    with pytest.raises(core.GuardError) as caught:
        core.vet_url(URL_POLICY, case["url"])
    assert (caught.value.kind, caught.value.reason) == ("net", case["reason"]), caught.value.message


@pytest.mark.parametrize("case", VECTORS["origin_refused"], ids=lambda c: c["origin"])
def test_origin_refused(case):
    with pytest.raises(core.GuardError) as caught:
        core.Origin.parse(case["origin"])
    assert caught.value.reason == case["reason"]


@pytest.mark.parametrize("addr, expected", VECTORS["classify_ip"], ids=lambda v: str(v))
def test_classify_ip(addr, expected):
    assert core.classify_ip(addr) == expected


RESOLVE_POLICY = _policy(VECTORS["resolve"]["policy"])


@pytest.mark.parametrize("case", VECTORS["resolve"]["allowed"], ids=lambda c: c["host"])
def test_resolve_allowed(case):
    origin, host, port, _ = core.vet_url(RESOLVE_POLICY, f"https://{case['host']}/")
    addresses = core.resolve_vetted(origin, host, port, lambda h, p: case["answers"])
    assert addresses[0] == case["connect"]


@pytest.mark.parametrize("case", VECTORS["resolve"]["refused"], ids=lambda c: f"{c['host']}->{c['answers']}")
def test_resolve_refused(case):
    origin, host, port, _ = core.vet_url(RESOLVE_POLICY, f"https://{case['host']}/")
    with pytest.raises(core.GuardError) as caught:
        core.resolve_vetted(origin, host, port, lambda h, p: case["answers"])
    assert caught.value.reason == case["reason"]


@pytest.mark.parametrize("case", VECTORS["path_refused"], ids=lambda c: repr(c["name"])[:40])
def test_path_refused(case):
    with pytest.raises(core.GuardError) as caught:
        core.check_name(case["name"])
    assert (caught.value.kind, caught.value.reason, caught.value.detail.get("why")) == ("fs", "path_refused",
                                                                                        case["why"])


@pytest.mark.parametrize("case", VECTORS["path_allowed"], ids=lambda c: repr(c["name"])[:40])
def test_path_allowed(case):
    assert "/".join(core.check_name(case["name"])) == case["name"]


def _argv_policy() -> core.Policy:
    policy = core.Policy()
    for name in VECTORS["argv"]["declared"]:
        core.Program(policy, name, path=sys.executable)
    return policy


@pytest.mark.parametrize("case", VECTORS["argv"]["refused"], ids=lambda c: repr(c["argv"])[:40])
def test_argv_refused(case):
    with pytest.raises(core.GuardError) as caught:
        core.run_program(_argv_policy(), case["argv"], timeout=5)
    assert (caught.value.kind, caught.value.reason) == ("proc", case["reason"])


@pytest.mark.parametrize("case", VECTORS["argv"]["after_options"], ids=lambda c: " ".join(c["values"]))
def test_after_options(case):
    assert core.after_options(case["prefix"], case["values"]) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["argv"]["options_refused"], ids=lambda c: " ".join(c["values"]))
def test_options_refused(case):
    with pytest.raises(core.GuardError) as caught:
        core.refuse_options(case["values"])
    assert caught.value.reason == "argument_invalid"


@pytest.mark.parametrize("case", VECTORS["argv"]["options_allowed"], ids=lambda c: " ".join(c["values"]))
def test_options_allowed(case):
    assert core.refuse_options(case["values"]) == case["values"]


@pytest.mark.parametrize("case", VECTORS["redaction"], ids=lambda c: c["text"][:40])
def test_redaction(case):
    redactor = core.Redactor()
    for name, value in case["secrets"].items():
        redactor.add(name, value)
    shown = redactor.scrub(case["text"], case.get("limit"))
    for text in case["absent"]:
        assert text not in shown, (text, shown)
    for text in case.get("present", []):
        assert text in shown, (text, shown)
    if case.get("limit"):
        assert len(shown) <= case["limit"]
    if case.get("json_valid"):
        json.loads(shown)   # masking JSON text leaves valid JSON


@pytest.mark.parametrize("case", VECTORS["redaction"], ids=lambda c: c["text"][:40])
def test_redaction_is_idempotent(case):
    redactor = core.Redactor()
    for name, value in case["secrets"].items():
        redactor.add(name, value)
    once = redactor.scrub(case["text"])
    assert redactor.scrub(once) == once


@pytest.mark.parametrize("case", VECTORS["invisible"], ids=lambda c: c["text"].encode("unicode_escape").decode()[:40])
def test_strip_invisible(case):
    assert core.strip_invisible(case["text"]) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["digest"], ids=lambda c: c["expected"]["sha256"][:12])
def test_definitions_digest(case):
    assert core.definitions_digest(case["definitions"]) == case["expected"]


@pytest.mark.parametrize("record", VECTORS["audit"]["valid"], ids=lambda r: f'{r["surface"]}-{r["outcome"]}')
def test_audit_valid(record):
    assert core.validate_audit(record) == []


@pytest.mark.parametrize("case", VECTORS["audit"]["invalid"], ids=lambda c: c["why"])
def test_audit_invalid(case):
    assert core.validate_audit(case["record"]) != []


def test_every_runtime_vector_has_a_test():
    here = Path(__file__).parent
    http_tests = (here / "test_guard_http.py").read_text(encoding="utf-8")
    fs_tests = (here / "test_guard_fs.py").read_text(encoding="utf-8")
    for case in VECTORS["redirects"]:
        assert f'"{case["case"]}"' in http_tests, f"no test for the redirect vector {case['case']}"
    for case in VECTORS["path_runtime"]:
        assert f'"{case["case"]}"' in fs_tests, f"no test for the path vector {case['case']}"
    proc_tests = (here / "test_guard_proc.py").read_text(encoding="utf-8")
    for case in VECTORS["argv"]["runtime"]:
        assert f'"{case["case"]}"' in proc_tests, f"no test for the argv vector {case['case']}"


@pytest.mark.parametrize("case", VECTORS["redaction_time"]["cases"], ids=lambda c: f"{c['unit'][:20]}x{c['times']}")
def test_redaction_is_linear_on_adversarial_input(case):
    import time

    text = (case["unit"] + " " * case.get("pad", 0)) * case["times"] + case.get("suffix", "")
    redactor = core.Redactor()
    redactor.add("X", "registered-secret-0123456789")
    started = time.perf_counter()
    redactor.scrub(text)
    assert time.perf_counter() - started < case.get("max_seconds", VECTORS["redaction_time"]["max_seconds"])


@pytest.mark.parametrize("case", VECTORS["redaction_long"]["cases"], ids=lambda c: c["prefix"][:24])
def test_a_long_secret_is_masked_whole(case):
    secret = case["char"] * case["length"]
    text = case["prefix"] + secret + case["suffix"]
    shown = core.Redactor().scrub(text)
    if case.get("user"):  # a long user name: the password after it is what must go
        assert "pw12345" not in shown
    else:
        assert case["char"] * 16 not in shown, shown[:200]


# -- review round 1 -----------------------------------------------------------------------------

def _in_ranges(code, ranges):
    return any(lo <= code <= hi for lo, hi in ranges)


def test_the_invisible_set_is_the_shared_one():
    shared = VECTORS["invisible_ranges"]
    assert [list(r) for r in core.INVISIBLE_RANGES] == shared["ranges"]
    assert [list(r) for r in core.EMOJI_RANGES] == shared["zwj_emoji_ranges"]


def test_the_invisible_set_covers_every_format_character():
    """Derived from unicodedata: every Cf (except U+200D, handled on its own) is in the set, and
    every code point in the set is a Cf, a variation selector, a filler or one the set names."""
    import unicodedata

    ranges = VECTORS["invisible_ranges"]["ranges"]
    # Default_Ignorable_Code_Point (DerivedCoreProperties.txt; unicodedata doesn't expose it) and the extras.
    named = [(0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
             (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164),
             (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3),
             (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF), (0x13430, 0x1345F), (0xFFF9, 0xFFFB)]
    for lo, hi in named:
        assert all(_in_ranges(code, ranges) for code in range(lo, hi + 1) if code != 0x200D), f"U+{lo:04X}-{hi:04X}"
    for keep in (0x2028, 0x2029, 0x2800):
        assert not _in_ranges(keep, ranges)
    for code in range(0x110000):
        char = chr(code)
        category = unicodedata.category(char)
        inside = _in_ranges(code, ranges)
        if category == "Cf" and code != 0x200D:
            assert inside, f"U+{code:04X} is a format character the set misses"
        if inside:
            assert category in ("Cf", "Cn") or _in_ranges(code, named), f"U+{code:04X} ({category}) is in the set"
        if inside or (category == "Cc" and char not in "\n\t"):
            assert core.strip_invisible("a" + char + "b") == "ab", f"U+{code:04X}"


def test_the_lint_uses_the_same_invisible_set():
    from webcortex.guard import _lint

    if hasattr(_lint, "INVISIBLE_RANGES"):
        assert [list(r) for r in _lint.INVISIBLE_RANGES] == VECTORS["invisible_ranges"]["ranges"]


@pytest.mark.parametrize("value", VECTORS["path_vars"]["refused"], ids=lambda v: repr(v)[:30])
def test_path_var_refused(value):
    with pytest.raises(core.GuardError) as caught:
        core._segment("v", value)
    assert (caught.value.kind, caught.value.reason) == ("policy", "path_invalid")


@pytest.mark.parametrize("value, expected", VECTORS["path_vars"]["encoded"], ids=lambda v: repr(v)[:30])
def test_path_var_encoded(value, expected):
    assert core._segment("v", value) == expected


@pytest.fixture
def sqlite_root(tmp_path):
    import sqlite3

    base = tmp_path / "db"
    base.mkdir()
    connection = sqlite3.connect(base / "app.db")
    connection.execute("CREATE TABLE t(a)")
    connection.execute("INSERT INTO t VALUES (1)")
    connection.commit()
    connection.close()
    return core.Root("db", base)


@pytest.mark.parametrize("sql", VECTORS["sqlite"]["refused"])
def test_sqlite_refused(sqlite_root, sql, monkeypatch):
    import sqlite3

    monkeypatch.chdir(sqlite_root.path)
    before = sorted(__import__("os").listdir(sqlite_root.path))
    connection = core.sqlite_readonly(sqlite_root, "app.db")
    with pytest.raises(sqlite3.DatabaseError):
        connection.execute(sql).fetchall()
    connection.close()
    assert sorted(__import__("os").listdir(sqlite_root.path)) == before
    check = sqlite3.connect(Path(sqlite_root.path) / "app.db")
    assert check.execute("SELECT a FROM t").fetchall() == [(1,)]
    check.close()


@pytest.mark.parametrize("sql", VECTORS["sqlite"]["allowed"])
def test_sqlite_allowed(sqlite_root, sql):
    connection = core.sqlite_readonly(sqlite_root, "app.db")
    connection.execute(sql).fetchall()
    connection.close()


@pytest.mark.parametrize("form", VECTORS["sqlite_attach"]["refused"])
def test_sqlite_attach_refused(form, tmp_path, monkeypatch):
    """round 3 H1: a URI form (file:...?#&mode=ro read as read-only by the old parser, opened
    read-write by SQLite) or anything outside the write roots is refused, never parsed."""
    temp = tmp_path / "process-temp"
    temp.mkdir()
    monkeypatch.setitem(core._INSTALLED, "tempdir", str(temp.resolve()))   # tmp_path is "outside"
    root, out = tmp_path / "root", tmp_path / "out"
    root.mkdir()
    out.mkdir()
    policy = core.Policy()
    policy.roots["w"] = core.Root("w", root, write=True)
    assert core._sqlite_allowed(policy, form.format(root=root, out=out)) is False


@pytest.mark.parametrize("form", VECTORS["sqlite_attach"]["allowed"])
def test_sqlite_attach_allowed(form, tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    policy = core.Policy()
    policy.roots["w"] = core.Root("w", root, write=True)
    assert core._sqlite_allowed(policy, form.format(root=root, out=tmp_path / "out")) is True
