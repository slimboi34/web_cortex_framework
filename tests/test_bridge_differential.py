"""Differential and property tests for the Python bridge (PLAN §5).

The oracle (``tests/oracles/bridge_2_9_1.py``) is the 2.9.1 bridge, frozen.
Each test feeds the same random input to the oracle and to the current build,
and requires the same answer. The current build is always reached through
the public facade names, so these tests follow the code as it moves into
Rust without changing:

* encoding: ``webcortex._bridge._encode``;
* request bodies: ``webcortex._bridge.Request(raw).json()`` and ``.get()``;
* coercion: ``webcortex._core.coerce_planned`` once it exists, else
  ``webcortex.schema.coerce``;
* binding and dispatch: ``webcortex.app._bind_handler`` and
  ``webcortex._bridge.Dispatcher``, driven by duck-typed completers.

Equal results must be type-exact (``True`` is not ``1``, ``1`` is not
``1.0``; NaN and ``-0.0`` compare by ``repr``); failures must be the same
exception type with the same message. The intended differences: (PLAN
§3.3) a *valid* body nested past the interpreter's recursion limit, which
2.9.1 on CPython 3.12/3.13 reports as "nested too deeply", may now say "nested
more than 512 levels deep", as it already does on 3.14; and (2.11.0) an
unhandled exception, which 2.9.1 reported with ``fail("internal error")``, is
now the same 500 WC002 error as a response that also names the exception's
class (``"type"``), so an agent can tell a bug from a missing variable
(:func:`as_2_9_1` maps it back, and checks every other field).

Run more examples locally:

    WEBCORTEX_DIFF_EXAMPLES=5000 pytest tests/test_bridge_differential.py -q
    WEBCORTEX_DIFF_RANDOM=1 ...     # a fresh random run instead of the fixed one
"""

import asyncio
import collections
import collections.abc
import contextlib
import copy
import dataclasses
import datetime as dt
import decimal
import enum
import http
import inspect
import json
import math
import os
import sys
import threading
import types
import typing
import uuid
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, NewType, Optional, Union

import pytest

pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, Phase, given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from oracles import bridge_2_9_1 as oracle  # noqa: E402

import webcortex._bridge as current  # noqa: E402
from webcortex import _core  # noqa: E402
from webcortex import app as current_app  # noqa: E402
from webcortex import schema as current_schema  # noqa: E402

EXAMPLES = int(os.environ.get("WEBCORTEX_DIFF_EXAMPLES", "200"))
DIFF = settings(
    max_examples=EXAMPLES,
    deadline=None,
    database=None,
    derandomize=os.environ.get("WEBCORTEX_DIFF_RANDOM") != "1",
    suppress_health_check=list(HealthCheck),
    # A failure is shrunk and reported once; no explain phase and no hunt for
    # further distinct bugs, both of which re-run a failing test many times.
    phases=[Phase.explicit, Phase.reuse, Phase.generate, Phase.shrink],
    report_multiple_bugs=False,
)


def current_coerce(value: Any, annotation: Any) -> Any:
    """The coercion the product runs per request: Rust's plan once it exists."""
    planned = getattr(_core, "coerce_planned", None)
    return planned(value, annotation) if planned is not None else current_schema.coerce(value, annotation)


# ============================================================ exact equality


def show(*objs: Any) -> str:
    """Failure text that survives values past the int/str digit limit."""
    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        return " | ".join(repr(o)[:600] for o in objs)
    finally:
        sys.set_int_max_str_digits(old)


def _element_key(v: Any) -> str:
    """A type-exact sort key for a set element; ints by hex (no digit limit),
    dataclass instances by their fields (their repr may hold a huge int)."""
    if isinstance(v, int) and not isinstance(v, bool):
        return f"{type(v).__name__}:{v:x}"
    if isinstance(v, (tuple, frozenset)):
        keys = [_element_key(x) for x in v]
        if isinstance(v, frozenset):
            keys.sort()
        return f"{type(v).__name__}:({','.join(keys)})"
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        fields = ",".join(f"{f.name}={_element_key(getattr(v, f.name))}" for f in dataclasses.fields(v))
        return f"{type(v).__name__}:({fields})"
    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        return f"{type(v).__name__}:{v!r}"
    finally:
        sys.set_int_max_str_digits(old)


def same(a: Any, b: Any) -> bool:
    """Type-exact recursive equality; iterative, so 100k-deep values are fine."""
    stack = [(a, b)]
    while stack:
        x, y = stack.pop()
        if type(x) is not type(y):
            return False
        if isinstance(x, (float, decimal.Decimal)):
            if repr(x) != repr(y):
                return False
        elif isinstance(x, dict):
            if len(x) != len(y):
                return False
            stack.extend(zip(x.keys(), y.keys()))
            stack.extend(zip(x.values(), y.values()))
        elif isinstance(x, (list, tuple)):
            if len(x) != len(y):
                return False
            stack.extend(zip(x, y))
        elif isinstance(x, (set, frozenset)):
            if x != y or sorted(map(_element_key, x)) != sorted(map(_element_key, y)):
                return False
        elif dataclasses.is_dataclass(x) and not isinstance(x, type):
            stack.extend((getattr(x, f.name), getattr(y, f.name)) for f in dataclasses.fields(x))
        elif x != y:
            return False
    return True


# ============================================================ shared types
# Both sides see the very same classes; only Response/HTTPError differ per side.


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Mood(str, enum.Enum):
    HAPPY = "happy"
    SAD = "sad"


class OddEnum(enum.Enum):
    PAIR = (1, 2)
    NAN = float("nan")
    LIST = [1, "two"]
    NONE = None


class HookedEnum(enum.Enum):
    A = 1

    def __webcortex_json__(self):
        return {"hooked": self.name}


class S(str):
    def __str__(self):
        return "S.__str__ is not what JSON writes"


class I(int):  # noqa: E742
    def __repr__(self):
        return "I.__repr__ is not what JSON writes"


class F(float):
    pass


class L(list):
    def __iter__(self):
        return iter(["L.__iter__ is used by jsonable, not by json"])


class T(tuple):
    pass


class D(dict):
    pass


class DItems(dict):
    def items(self):
        return [("overridden", True)]


NT = collections.namedtuple("NT", "a b")


@dataclasses.dataclass
class Point:
    x: Any
    y: Any


@dataclasses.dataclass(slots=True)
class SlotPoint:
    x: Any
    y: Any = 0


@dataclasses.dataclass
class WithExtras:
    a: Any
    b: dataclasses.InitVar[Any] = None
    c: ClassVar[int] = 5

    def __post_init__(self, b):
        self.extra = b


@dataclasses.dataclass
class DumpsItself:
    a: Any

    def model_dump(self):
        return {"dumped": self.a}


def _hook_class(attr: str) -> type:
    def __init__(self, v):
        self.v = v

    def method(self):
        return self.v

    return type(f"Has{attr.strip('_').title()}", (), {
        "__slots__": ("v",), "__init__": __init__, attr: method,
        "__repr__": lambda self: f"<{attr}>", "__str__": lambda self: f"<{attr}>"})


HOOK_CLASSES = [_hook_class(a) for a in ("__webcortex_json__", "model_dump", "dict", "_asdict", "tolist")]


class NotCallableHook:
    __webcortex_json__ = "not callable"

    def __init__(self, v):
        self.public = v
        self._private = "hidden"


class RaisingHook:
    __slots__ = ("exc",)

    def __init__(self, exc):
        self.exc = exc

    def model_dump(self):
        raise self.exc

    def __str__(self):
        return "RaisingHook"


class SelfHook:
    __slots__ = ()

    def model_dump(self):
        return self

    def __str__(self):
        return "SelfHook"


class Plain:
    def __init__(self, public, private):
        self.public = public
        self._private = private


class Opaque:
    __slots__ = ("label",)

    def __init__(self, label):
        self.label = label

    def __str__(self):
        return f"Opaque<{self.label}>"


class DescriptorLike:
    __slots__ = ()

    def __get__(self, obj, owner=None):
        return self

    def __str__(self):
        return "DescriptorLike"


class Map(collections.abc.Mapping):
    def __init__(self, d):
        self._d = d

    def __getitem__(self, k):
        return self._d[k]

    def __iter__(self):
        return iter(self._d)

    def __len__(self):
        return len(self._d)


def _a_function():
    return None


# ============================================================ encode strategies
# A strategy yields a *builder*: `build(side) -> value`, so each side gets a
# fresh value (generators are consumed) and its own Response class.


def const(v):
    return lambda side: v


def _chars():
    return st.one_of(
        st.integers(0x20, 0x7E), st.integers(0, 0x1F), st.just(0x7F), st.integers(0x80, 0x7FF),
        st.integers(0x800, 0xFFFF), st.integers(0xD800, 0xDFFF), st.integers(0x10000, 0x10FFFF))


TEXT = st.lists(_chars(), max_size=10).map(lambda cps: "".join(map(chr, cps)))
HUGE = 10 ** 4400  # past the 4,300-digit int/str limit
# Only ever produced through .map: Hypothesis repr()s the elements of
# sampled_from/just, and repr() of HUGE is itself refused by the digit limit.
HUGE_INT = st.just("HUGE").map(lambda _: HUGE)
INTS = st.one_of(
    st.integers(-1000, 1000), st.integers(),
    st.sampled_from([2**63 - 1, -2**63, 2**63, -2**63 - 1, 2**64, 10**30, -(10**30), 2**53 + 1]),
)
FLOATS = st.one_of(st.floats(allow_nan=True, allow_infinity=True),
                   st.sampled_from([0.0, -0.0, 1e16, 1e-5, 1e300, 5e-324, 0.1, 1.5, math.nan, math.inf, -math.inf]))
TZ = st.sampled_from([None, dt.timezone.utc, dt.timezone(dt.timedelta(hours=5, minutes=30))])
SPECIAL = [Point, _a_function, json, len, Opaque("o"), DescriptorLike(), str.upper, OddEnum.PAIR]

HASHABLE = st.one_of(
    st.none(), st.booleans(), st.integers(-50, 50), st.text(max_size=4),
    st.sampled_from([1.5, -0.0, math.inf]), st.sampled_from(list(Colour) + list(Level)),
    st.dates(), st.tuples(st.integers(0, 3), st.integers(0, 3)), st.decimals(places=2, allow_nan=False),
)

_ODD_KEYS = st.one_of(
    st.integers(-10**20, 10**20).map(const),
    st.sampled_from([1.5, -0.0, 1e16, math.nan, math.inf, True, False, None, (1, 2), decimal.Decimal("1.5"),
                     dt.date(2024, 1, 2), Colour.RED, Level.HIGH, Mood.SAD, frozenset({1}), 2**70]).map(const),
    TEXT.map(lambda s: lambda side: S(s)), st.integers(-5, 5).map(lambda i: lambda side: I(i)),
    HUGE_INT.map(const),
)
# Mostly string keys, as real payloads have; the odd ones exercise the second pass.
KEYS = st.one_of(*[TEXT.map(const)] * 6, _ODD_KEYS)

MESSAGES = st.sampled_from([
    "boom", "keys must be str, int, float, bool or None", "Out of range float values are not JSON compliant",
    "Circular reference detected", "",
])
EXCEPTIONS = st.tuples(st.sampled_from([ValueError, TypeError, RuntimeError, KeyError]), MESSAGES)


def _cyclic_list(side):
    v = [1]
    v.append(v)
    return v


def _cyclic_dict(side):
    v = {"a": 1}
    v["self"] = v
    return v


def _cyclic_mixed(side):
    v = {}
    v["l"] = [v]
    return v


def _shared(side):
    s = [1, {"x": 2}]
    return {"a": s, "b": s, "c": (s, s)}


def _raising_gen(first, exc):
    def gen(side):
        def g():
            yield first(side)
            raise exc[0](exc[1])
        return g()
    return gen


# What handlers mostly return: builtins, enums, dates, dataclasses. Weighted
# so they dominate; the rare kinds still appear every few dozen examples.
COMMON_LEAVES = st.one_of(
    st.none().map(const), st.booleans().map(const), INTS.map(const), INTS.map(const), FLOATS.map(const),
    FLOATS.map(const), TEXT.map(const), TEXT.map(const), TEXT.map(const),
    st.sampled_from(list(Colour) + list(Level) + list(Mood) + list(OddEnum) + list(HookedEnum)).map(const),
    st.dates().map(const), st.datetimes(timezones=TZ).map(const), st.times(timezones=TZ).map(const),
    st.decimals(allow_nan=True, allow_infinity=True).map(const), st.uuids().map(const),
)
RARE_LEAVES = st.one_of(
    TEXT.map(lambda s: lambda side: S(s)), st.integers(-10**20, 10**20).map(lambda i: lambda side: I(i)),
    FLOATS.map(lambda f: lambda side: F(f)), st.timedeltas().map(const),
    st.binary(max_size=8).map(lambda b: lambda side: b),
    st.binary(max_size=8).map(lambda b: lambda side: bytearray(b)),
    st.binary(max_size=8).map(lambda b: lambda side: memoryview(b)),
    st.sampled_from(SPECIAL).map(const),
    st.just(_cyclic_list), st.just(_cyclic_dict), st.just(_cyclic_mixed), st.just(_shared),
    st.just(lambda side: SelfHook()),
    EXCEPTIONS.map(lambda e: lambda side: RaisingHook(e[0](e[1]))),
    st.sets(HASHABLE, max_size=4).map(lambda s: lambda side: set(s)),
    st.frozensets(HASHABLE, max_size=4).map(lambda s: lambda side: frozenset(s)),
    st.integers(0, 6).map(lambda n: lambda side: range(n)),
    st.just(lambda side: HUGE),
)
LEAVES = st.one_of(COMMON_LEAVES, COMMON_LEAVES, COMMON_LEAVES, RARE_LEAVES)


def _extend(children):
    lists = st.lists(children, max_size=4)
    pair = st.tuples(children, children)
    items = st.lists(st.tuples(KEYS, children), max_size=4)

    def build_dict(kind):
        def outer(kvs):
            def build(side):
                d = {k(side): v(side) for k, v in kvs}
                if kind is dict:
                    return d
                if kind is collections.defaultdict:
                    return collections.defaultdict(list, d)
                return kind(d)
            return build
        return outer

    common = st.one_of(
        lists.map(lambda bs: lambda side: [b(side) for b in bs]),
        lists.map(lambda bs: lambda side: tuple(b(side) for b in bs)),
        items.map(build_dict(dict)), items.map(build_dict(dict)), items.map(build_dict(dict)),
        pair.map(lambda p: lambda side: Point(p[0](side), p[1](side))),
        pair.map(lambda p: lambda side: SlotPoint(p[0](side), p[1](side))),
    )
    rare = st.one_of(
        lists.map(lambda bs: lambda side: L(b(side) for b in bs)),
        lists.map(lambda bs: lambda side: T(b(side) for b in bs)),
        pair.map(lambda p: lambda side: NT(p[0](side), p[1](side))),
        items.map(build_dict(D)), items.map(build_dict(DItems)), items.map(build_dict(collections.OrderedDict)),
        items.map(build_dict(collections.defaultdict)), items.map(build_dict(types.MappingProxyType)),
        items.map(build_dict(Map)),
        lists.map(lambda bs: lambda side: (b(side) for b in bs)),
        lists.map(lambda bs: lambda side: iter([b(side) for b in bs])),
        lists.map(lambda bs: lambda side: map(lambda x: x, [b(side) for b in bs])),
        lists.map(lambda bs: lambda side: {i: b(side) for i, b in enumerate(bs)}.values()),
        lists.map(lambda bs: lambda side: {str(i): b(side) for i, b in enumerate(bs)}.items()),
        pair.map(lambda p: lambda side: WithExtras(p[0](side), p[1](side))),
        children.map(lambda c: lambda side: DumpsItself(c(side))),
        st.tuples(st.sampled_from(HOOK_CLASSES), children).map(lambda t: lambda side: t[0](t[1](side))),
        children.map(lambda c: lambda side: NotCallableHook(c(side))),
        pair.map(lambda p: lambda side: Plain(p[0](side), p[1](side))),
        st.tuples(children, EXCEPTIONS).map(lambda t: _raising_gen(t[0], t[1])),
    )
    return st.one_of(common, common, common, rare)


PAYLOAD = st.recursive(LEAVES, _extend, max_leaves=12)

# Valid shapes weighted 3:1 over refused ones, so most Responses get encoded.
_GOOD_STATUSES = [200, 201, 202, 204, 301, 400, 404, 418, 500, 503, 599, 100, http.HTTPStatus.CREATED]
_BAD_STATUSES = [99, 600, 0, -1, True, False, 200.0, "200", None, Level.LOW]
STATUSES = st.one_of(*[st.sampled_from(_GOOD_STATUSES)] * 3, st.sampled_from(_BAD_STATUSES))
_GOOD_NAMES = ["x-a", "X-Count", "set-cookie", "Content-Type", "content-type", "X-Mixed-Case", "ETag", "x_b~"]
_BAD_NAMES = ["x y", "", "ключ", "x:y", "x\r\n", 5, None, b"x-b"]
HNAMES = st.one_of(*[st.sampled_from(_GOOD_NAMES)] * 3, st.sampled_from(_BAD_NAMES))
_GOOD_VALUES = ["1", "a b", "", "tab\there", "é", "日本", 5, 0.5, -3, "text/html", "application/json; charset=utf-8",
                "application/problem+json"]
_BAD_VALUES = ["a\r\nb", "a\x00b", "del\x7f", True, None, b"v", ["l"]]
HVALUES = st.one_of(*[st.sampled_from(_GOOD_VALUES)] * 3, st.sampled_from(_BAD_VALUES))
HEADERS = st.one_of(
    st.none().map(const), st.just(lambda side: {}),
    *[st.dictionaries(HNAMES, HVALUES, max_size=3).map(lambda d: lambda side: dict(d))] * 2,
    *[st.lists(st.tuples(HNAMES, HVALUES), max_size=3).map(lambda p: lambda side: list(p))] * 2,
    st.lists(st.tuples(HNAMES, HVALUES), max_size=3).map(lambda p: lambda side: (x for x in p)),
    st.lists(st.sampled_from([("a", "b", "c"), "ab", 5, ("x",), ["x-l", "v"], ("x-ok", "1")]),
             min_size=1, max_size=2).map(lambda p: lambda side: list(p)),
)
_GOOD_TYPES = ["application/json", "text/html", "text/plain; charset=utf-8", "application/problem+json",
               " Application/JSON ; x=1", "application/vnd.api+json", "image/svg+xml", "text/csv", ""]
_BAD_TYPES = [5, None, "text/html\r\nx-evil: 1", "text/\x7fhtml"]
CONTENT_TYPES = st.one_of(*[st.sampled_from(_GOOD_TYPES)] * 3, st.sampled_from(_BAD_TYPES))
BODIES = st.one_of(
    PAYLOAD, PAYLOAD, PAYLOAD, st.none().map(const), TEXT.map(const),
    st.binary(max_size=6).map(lambda b: lambda side: b),
    st.binary(max_size=6).map(lambda b: lambda side: bytearray(b)),
    st.binary(max_size=6).map(lambda b: lambda side: memoryview(b)),
)


@st.composite
def responses(draw):
    body = draw(BODIES)
    status, headers, ctype = draw(STATUSES), draw(HEADERS), draw(CONTENT_TYPES)
    which = draw(st.sampled_from(["all", "all", "body", "status", "headers", "ctype"]))

    def build(side):
        kw: dict = {}
        if which in ("all", "status"):
            kw["status"] = status
        if which in ("all", "headers"):
            kw["headers"] = headers(side)
        if which in ("all", "ctype"):
            kw["content_type"] = ctype
        return side.Response(body(side), **kw)
    return build


TOP = st.one_of(PAYLOAD, PAYLOAD, responses())


def encode_outcome(side, build):
    try:
        status, body, ctype, headers = side._encode(build(side))
    except Exception as e:
        return ("err", type(e).__name__, str(e))
    return ("ok", status, bytes(body), ctype, [tuple(h) for h in headers])


# ============================================================ encode


@DIFF
@given(TOP)
def test_encode_matches_2_9_1(build):
    old, new = encode_outcome(oracle, build), encode_outcome(current, build)
    assert new == old


def _is_json_type(ctype: str) -> bool:
    media = ctype.split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def _no_constants(token):
    raise AssertionError(f"bare {token} in encoded output")


@DIFF
@given(TOP)
def test_encoded_output_is_strict_json(build):
    value = build(current)
    payload = value.body if isinstance(value, current.Response) else value
    try:
        status, body, ctype, _ = current._encode(value)
    except Exception:
        return
    if payload is None or isinstance(payload, (bytes, bytearray, memoryview)):
        return
    if isinstance(payload, str) and not _is_json_type(ctype):
        return
    json.loads(body, parse_constant=_no_constants)


# Every leaf kind in every position, deterministically: the random test above
# finds combinations, this one guarantees each rule is reached at least once.
ENCODE_GRID_LEAVES = [const(v) for v in [
    None, True, False, 0, -1, 2**63 - 1, 2**63, -2**63 - 1, 10**30, 0.0, -0.0, 1.5, 1e16, 1e-5, 1e300, 5e-324, 0.1,
    1 / 3, 1e22, 123456789.0, math.nan, math.inf, -math.inf, "", "a", "é", "日本", "😀", "\ud800", "\udfff", "\x7f",
    "\x00\x1f", '"\\/', "\b\f\n\r\t", "\u2028", Colour.RED, Level.HIGH, Mood.SAD, OddEnum.PAIR, OddEnum.NAN,
    OddEnum.LIST, OddEnum.NONE, HookedEnum.A, dt.date(2024, 1, 2), dt.datetime(2024, 1, 2, 3, 4, 5, 6),
    dt.datetime(2024, 1, 2, tzinfo=dt.timezone.utc), dt.time(1, 2, 3), dt.time(1, 2, tzinfo=dt.timezone.utc),
    dt.timedelta(days=1, microseconds=5), decimal.Decimal("1.50"), decimal.Decimal("NaN"),
    decimal.Decimal("-Infinity"), uuid.UUID(int=1), Point, _a_function, json, len, str.upper, Opaque("o"),
    DescriptorLike(), frozenset({3, 1}), frozenset({1, "a"}), (1, "t"),
]] + [
    lambda side: HUGE, lambda side: S("s"), lambda side: I(5), lambda side: F(2.5), lambda side: F(math.nan),
    lambda side: b"\x00\xff", lambda side: bytearray(b"ab"), lambda side: memoryview(b"ab"), lambda side: {3, 1, 2},
    lambda side: {1, "a"}, lambda side: set(), lambda side: range(3), lambda side: (x for x in [1, 2]),
    lambda side: iter([1]), lambda side: map(str, [1]), lambda side: {}.keys(), lambda side: {"a": 1}.items(),
    lambda side: L([1]), lambda side: T((1, 2)), lambda side: NT(1, 2), lambda side: D(a=1),
    lambda side: DItems(a=1), lambda side: collections.OrderedDict(a=1), lambda side: collections.defaultdict(int),
    lambda side: types.MappingProxyType({"a": 1}), lambda side: Map({"a": 1}), lambda side: Point(1, [2]),
    lambda side: SlotPoint(1), lambda side: WithExtras(1, 2), lambda side: DumpsItself(1),
    *[(lambda cls: lambda side: cls({"v": 1}))(c) for c in HOOK_CLASSES], lambda side: NotCallableHook(1),
    lambda side: Plain(1, 2), lambda side: RaisingHook(ValueError("Out of range float values are not JSON compliant")),
    lambda side: RaisingHook(TypeError("keys must be str")), lambda side: RaisingHook(RuntimeError("x")),
    lambda side: SelfHook(), _cyclic_list, _cyclic_dict, _cyclic_mixed, _shared,
    _raising_gen(const(1), (ValueError, "Out of range float values are not JSON compliant")),
    _raising_gen(const(1), (ValueError, "boom")), lambda side: [[[[1]]]], lambda side: {"a": {"b": {}}},
]
ENCODE_WRAPPERS = [
    lambda v, side: v,
    lambda v, side: [1, v, "x"],
    lambda v, side: {"k": v, "n": 1},
    lambda v, side: {"nan": math.nan, "k": v},  # forces the second pass first
    lambda v, side: {"k": v, "nan": math.nan},  # the second pass after v
    lambda v, side: {v: 1},
    lambda v, side: (v, v),
    lambda v, side: side.Response(v, status=201, headers={"x-a": "1"}),
    lambda v, side: side.Response(v, content_type="text/html"),
]


def test_encode_grid_matches_2_9_1():
    bad = []
    for i, leaf in enumerate(ENCODE_GRID_LEAVES):
        for j, wrap in enumerate(ENCODE_WRAPPERS):
            build = (lambda leaf, wrap: lambda side: wrap(leaf(side), side))(leaf, wrap)
            old, new = encode_outcome(oracle, build), encode_outcome(current, build)
            if old != new:
                bad.append((i, j, old, new))
    assert not bad, f"{len(bad)} differences, first: {bad[:5]}"


def test_encode_response_shapes_grid_matches_2_9_1():
    cases = []
    for name in _GOOD_NAMES + _BAD_NAMES:
        for value in _GOOD_VALUES + _BAD_VALUES:
            cases.append({"headers": {name: value}})
            cases.append({"headers": [(name, value), ("x-z", "1")]})
    cases += [{"headers": h} for h in ([("a", "b", "c")], ["ab"], [5], [("x",)], [["x-l", "v"]], "x-a", 5, None, {})]
    cases += [{"status": st_} for st_ in _GOOD_STATUSES + _BAD_STATUSES]
    bodies = [None, "text", {"a": 1}, b"raw", bytearray(b"r"), [math.nan]]
    cases += [{"content_type": ct, "body": b} for ct in _GOOD_TYPES + _BAD_TYPES for b in bodies]
    cases += [{"headers": {"Content-Type": ct}, "body": b} for ct in _GOOD_TYPES + ["text/html\r\n"] for b in bodies]
    bad = []
    for kw in cases:
        kw = dict(kw)
        body = kw.pop("body", {"a": 1})
        build = (lambda body, kw: lambda side: side.Response(copy.copy(body), **kw))(body, kw)
        old, new = encode_outcome(oracle, build), encode_outcome(current, build)
        if old != new:
            bad.append((body, kw, old, new))
    assert not bad, f"{len(bad)} differences, first: {bad[:5]}"


def _on_a_pool_thread(side, fn):
    out: dict = {}
    done = threading.Event()

    def task():
        try:
            out["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - reported to the test thread
            out["error"] = e
        finally:
            done.set()

    pool = side._Pool(1, "deep-encode")
    try:
        assert pool.try_submit(task)
        assert done.wait(30)
    finally:
        pool.shutdown()
    return out


def _nested_list(depth: int) -> list:
    value: list = []
    for _ in range(depth - 1):
        value = [value]
    return value


def test_a_1000_deep_list_encodes_on_a_pool_thread():
    """PLAN §3.5: the encoder's depth limit is a fixed 1,000 levels; a
    1,000-deep list must encode on a worker thread on every OS (a recursive
    encoder could overflow a small thread stack)."""
    deep = _nested_list(1000)
    want = b"[" * 1000 + b"]" * 1000
    new = _on_a_pool_thread(current, lambda: current._encode(deep))
    assert "error" not in new, new
    assert new["value"][:2] == (200, want)
    old = _on_a_pool_thread(oracle, lambda: oracle._encode(deep))
    if "error" not in old:
        assert old["value"][:2] == (200, want)
    limit = getattr(_core, "ENCODER_MAX_DEPTH", None)
    if limit is None:
        return  # the 2.9.1 encoder: its limit depends on the interpreter
    assert limit == 1000
    too_deep = _on_a_pool_thread(current, lambda: current._encode(_nested_list(1001)))
    assert isinstance(too_deep.get("error"), RecursionError), too_deep
    far_too_deep = _on_a_pool_thread(current, lambda: current._encode(_nested_list(50_000)))
    assert isinstance(far_too_deep.get("error"), RecursionError), far_too_deep


# ============================================================ request bodies

TOO_DEEP_OLD = "request body is not valid JSON: it is nested too deeply"
TOO_DEEP_NEW = f"request body is not valid JSON: it is nested more than {current.MAX_JSON_DEPTH} levels deep"


def _raw(body, **extra) -> dict:
    return {"method": "POST", "path": "/", "path_params": {}, "query": {}, "headers": {}, "body": body,
            "scopes": [], **extra}


def json_outcome(side, body):
    req = side.Request(_raw(body))
    try:
        value = req.json()
    except Exception as e:
        return ("err", type(e).__name__, str(e), getattr(e, "status", None), getattr(e, "code", None))
    if req.json() is not value:
        return ("not cached", value)
    return ("ok", value)


def assert_json_same(body, old, new, *, valid_deep: bool = False):
    if old[0] == "ok" and new[0] == "ok":
        assert same(old[1], new[1]), (body[:200], old, new)
        return
    if old[0] == "err" and new[0] == "err":
        if old[1] == "InvalidJSON":
            assert old[3:] == (400, "WC205"), old
        if old == new:
            return
        # The one intended difference (PLAN §3.3).
        assert valid_deep and old[2] == TOO_DEEP_OLD and new[1:] == ("InvalidJSON", TOO_DEEP_NEW, 400, "WC205"), \
            (body[:200], old, new)
        return
    pytest.fail(f"one side failed: body={body[:200]!r} old={old!r} new={new!r}")


JSON_TREE = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.integers(-10**30, 10**30),
              st.floats(allow_nan=True, allow_infinity=True), TEXT),
    lambda c: st.one_of(st.lists(c, max_size=4), st.dictionaries(TEXT, c, max_size=4)),
    max_leaves=20)
INTERESTING_BYTES = [ord(c) for c in '{}[],:"\\0123456789-+.eEntfalsu '] + [0x00, 0x1F, 0x7F, 0x80, 0xC0, 0xC3,
                                                                          0xED, 0xEF, 0xFE, 0xFF]


@st.composite
def json_bodies(draw):
    tree = draw(JSON_TREE)
    text = json.dumps(tree, ensure_ascii=draw(st.booleans()),
                      separators=draw(st.sampled_from([None, (",", ":"), (", ", ": ")])),
                      indent=draw(st.sampled_from([None, None, 0, 2])))
    pad = draw(st.sampled_from(["", "", " ", "\n\t", "\r\n ", "\x0b"]))
    data = bytearray((pad + text + pad).encode("utf-8", "surrogatepass"))
    for _ in range(draw(st.sampled_from([0, 0, 0, 1, 1, 2, 3]))):
        op = draw(st.sampled_from(["flip", "insert", "delete"]))
        pos = draw(st.integers(0, len(data)))
        byte = draw(st.sampled_from(INTERESTING_BYTES) | st.integers(0, 255))
        if op == "insert" or not data:
            data.insert(pos, byte)
        elif op == "flip":
            data[min(pos, len(data) - 1)] = byte
        else:
            del data[min(pos, len(data) - 1)]
    kind = draw(st.sampled_from(["bytes"] * 8 + ["str", "bytearray", "memoryview"]))
    raw = bytes(data)
    if kind == "str":
        return raw.decode("utf-8", "surrogateescape")
    if kind == "bytearray":
        return bytearray(raw)
    if kind == "memoryview":
        return memoryview(raw)
    return raw


@DIFF
@given(json_bodies())
def test_json_bodies_match_2_9_1(body):
    assert_json_same(body, json_outcome(oracle, body), json_outcome(current, body))


def _deep(depth: int, opener: bytes = b"[", closer: bytes = b"]", inner: bytes = b"") -> bytes:
    return opener * depth + inner + closer * depth


CORPUS = [
    ("empty", b""), ("whitespace", b" \n\t"), ("null", b"null"), ("zero", b"0"), ("string", b'"x"'),
    ("empty array", b"[]"), ("empty object", b"{}"), ("padded", b" [1] "), ("trailing comma", b"[1,]"),
    ("bad object", b"{,}"), ("leading zero", b"01"), ("bare dot", b"1."), ("dot first", b".5"), ("plus", b"+1"),
    ("double minus", b"--1"), ("bare e", b"1e"), ("truncated true", b"tru"), ("truncated null", b"nul"),
    ("bad escape", b'"\\x"'), ("short unicode escape", b'"\\u12"'), ("bad unicode escape", b'"\\u12G4"'),
    ("extra data", b"[1] [2]"), ("nul byte", b"\x00"), ("nul first", b"\x00{}"), ("vertical tab", b"\x0b[1]"),
    ("duplicate keys", b'{"a":1,"b":2,"a":3}'), ("duplicate keys nested", b'{"a":{"x":1},"a":{"y":2}}'),
    ("nan", b"[NaN]"), ("infinity", b"[Infinity, -Infinity]"), ("nan in object", b'{"a": NaN}'),
    ("19 digits", b"1" * 19), ("20 digits", b"1" * 20), ("i64 max", b"9223372036854775807"),
    ("i64 min", b"-9223372036854775808"), ("past i64", b"9223372036854775808"),
    ("4300 digits", b"9" * 4300), ("4301 digits", b"9" * 4301), ("5000 digits", b"[" + b"1" * 5000 + b"]"),
    ("negative 4301 digits", b"-" + b"9" * 4301),
    ("minus zero", b"-0"), ("minus zero float", b"-0.0"), ("float overflow", b"1e400"),
    ("negative overflow", b"-1e400"), ("upper E", b"1E5"), ("tiny", b"5e-324"), ("underflow", b"2e-400"),
    ("max float", b"1.7976931348623157e308"), ("long fraction", b"0." + b"1" * 400),
    ("exponent sign", b"[1e+2, 1e-2, 1E-0]"),
    ("bom object", b'\xef\xbb\xbf{"a": 1}'), ("bom only", b"\xef\xbb\xbf"),
    ("utf-16-le", '{"a": "é"}'.encode("utf-16-le")), ("utf-16-be", '{"a": "é"}'.encode("utf-16-be")),
    ("utf-16 bom", '{"a": 1}'.encode("utf-16")), ("utf-32", '[1, "x"]'.encode("utf-32")),
    ("utf-32-le", '[1]'.encode("utf-32-le")), ("utf-32-be", '[1]'.encode("utf-32-be")),
    ("lone high surrogate", b'"\\ud800"'), ("lone low surrogate", b'"\\udc00"'),
    ("surrogate pair", b'"\\ud83d\\ude00"'), ("reversed pair", b'"\\ude00\\ud83d"'),
    ("high then letter", b'"\\ud800\\u0041"'), ("pair in key", b'{"\\ud83d\\ude00": 1}'),
    ("escapes", b'"\\"\\\\\\/\\b\\f\\n\\r\\t"'), ("upper hex escape", b'"\\u00E9\\u00e9"'),
    ("raw control", b'"a\x01b"'), ("raw tab", b'"a\tb"'), ("raw newline", b'"a\nb"'), ("raw del", b'"a\x7fb"'),
    ("invalid utf-8", b'"\xff"'), ("truncated utf-8", b'"\xc3"'), ("overlong utf-8", b'"\xc0\xaf"'),
    ("utf-8 surrogate", b'"\xed\xa0\x80"'), ("astral utf-8", '"😀"'.encode()), ("latin-1", '"é"'.encode()),
    ("depth 511", _deep(511)), ("depth 512", _deep(512)), ("depth 513", _deep(513)),
    ("depth 512 objects", _deep(512, b'{"a":', b"}", b"1")), ("depth 513 objects", _deep(513, b'{"a":', b"}", b"1")),
    ("depth 513 mixed", b'{"k":' + _deep(512) + b"}"),
    ("depth 1000", _deep(1000)), ("depth 1000 objects", _deep(1000, b'{"a":', b"}", b"0")),
    ("depth 100k", _deep(100_000)),
    ("depth 513 unclosed", b"[" * 513), ("depth 1000 unclosed", b"[" * 1000), ("depth 100k unclosed", b"[" * 100_000),
    ("depth 1000 bad tail", _deep(1000) + b"x"), ("depth 600 with NaN", _deep(600, inner=b"NaN")),
    ("depth 600 with bad escape", _deep(600, inner=b'"\\q"')),
    ("depth 600 with long int", _deep(600, inner=b"9" * 5000)),
    ("brackets in strings", b'["' + b"[" * 600 + b'"]'),
    ("str body", '{"a": [1, 2]}'), ("str body bom", "﻿{}"), ("str empty", ""), ("str surrogate", '"\udc80"'),
    ("str deep", "[" * 600 + "]" * 600),
    ("bytearray", bytearray(b'{"a": 1}')), ("memoryview", memoryview(b'{"a": 1}')),
]
VALID_DEEP = {"depth 1000", "depth 1000 objects", "depth 100k", "depth 513", "depth 513 objects",
              "depth 513 mixed", "str deep"}


@pytest.mark.parametrize("name,body", CORPUS, ids=[c[0] for c in CORPUS])
def test_json_corpus_matches_2_9_1(name, body):
    assert_json_same(body, json_outcome(oracle, body), json_outcome(current, body), valid_deep=name in VALID_DEEP)


def test_json_is_cached_and_get_reads_path_then_query_then_body():
    for side in (oracle, current):
        req = side.Request(_raw(b'{"a": 1, "b": 2, "c": 3}', path_params={"a": "p"},
                                query={"a": "q", "b": "qb"}))
        assert req.json() is req.json()
        assert (req.get("a"), req.get("b"), req.get("c"), req.get("d"), req.get("d", "dflt")) == \
            ("p", "qb", 3, None, "dflt")
        listed = side.Request(_raw(b"[1, 2]", query={"z": "1"}))
        assert listed.get("c", "dflt") == "dflt" and listed.get("z") == "1"
        empty = side.Request(_raw(b""))
        assert empty.json() is None and empty.get("a", 0) == 0
        assert repr(req) == "<Request POST />"
        assert req.user == {"id": "anonymous", "authenticated": False, "scopes": []}
        assert side.Request(_raw(b"", query={"t": "b"}, query_all=[("t", "a"), ("u", "x"), ("t", "b")])
                            ).query_list("t") == ["a", "b"]
        assert side.Request(_raw(b"", query={"t": "b"})).query_list("t") == ["b"]
        assert side.Request(_raw(b"")).query_list("t") == []


# ============================================================ coercion


@dataclasses.dataclass
class CPoint:
    x: int
    y: float = 0.0


@dataclasses.dataclass
class CItem:
    name: str
    qty: int
    tags: list[str]
    when: Optional[dt.date] = None
    colour: Colour = Colour.RED


@dataclasses.dataclass
class CNested:
    point: CPoint
    items: list[CItem] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class CNode:
    name: str
    kids: "list[CNode] | None" = None
    parent: "Optional[CNode]" = None


@dataclasses.dataclass(slots=True, frozen=True)
class CFrozen:
    a: int
    b: str = "b"


@dataclasses.dataclass
class CInit:
    a: int
    b: dataclasses.InitVar[int] = 0
    c: ClassVar[int] = 1

    def __post_init__(self, b):
        self.seen = b


@dataclasses.dataclass
class CBroken:
    a: "NoSuchName"  # noqa: F821 - deliberately unresolvable
    b: int = 0


@dataclasses.dataclass
class CValidating:
    n: int

    def __post_init__(self):
        if isinstance(self.n, int) and self.n < 0:
            raise ValueError("negative")
        if self.n == 13:
            raise RuntimeError("unlucky: not one of the exceptions coerce swallows")


class CTD(typing.TypedDict):
    a: int
    b: list[float]


class CTDPartial(typing.TypedDict, total=False):
    a: int
    c: dt.date


class CTDMixed(typing.TypedDict):
    a: int
    b: typing.NotRequired[str]
    c: typing.Required[Colour]


class Flags(enum.Flag):
    A = 1
    B = 2


class Num(enum.IntEnum):
    ONE = 1
    TWO = 2


class Shade(str, enum.Enum):
    DARK = "dark"
    LIGHT = "light"


class Mixed(enum.Enum):
    X = 1
    Y = "y"
    Z = 2.5


UserId = NewType("UserId", int)
Name = NewType("Name", str)


def _safe(make, *args):
    """Build a typing construct; typing refuses some arguments (Optional[5])."""
    try:
        return make(*args)
    except Exception:
        return args[0]


LEAF_ANNOTATIONS = st.sampled_from([
    str, int, float, bool, Any, inspect.Parameter.empty, None, type(None), bytes, dt.date, dt.datetime, dt.time,
    uuid.UUID, decimal.Decimal, Colour, Num, Shade, Mixed, Flags, Level, UserId, Name,
    CPoint, CItem, CNested, CNode, CFrozen, CInit, CBroken, CValidating, CTD, CTDPartial, CTDMixed,
    list, tuple, dict, set, frozenset, typing.List, typing.Tuple, typing.Dict, typing.Set,
    collections.abc.Sequence[int], "int", 5,
    Literal[1, 2], Literal["a", "b"], Literal[True], Literal[Colour.RED, "x"], Literal[1, True, "1", 1.5, None],
    Literal[Num.ONE], Literal[2.5, "2.5"],
])


def _extend_annotations(inner):
    pair = st.tuples(inner, inner)
    return st.one_of(
        inner.map(lambda a: _safe(lambda x: Optional[x], a)),
        inner.map(lambda a: list[a]), inner.map(lambda a: _safe(lambda x: typing.List[x], a)),
        inner.map(lambda a: set[a]), inner.map(lambda a: frozenset[a]),
        inner.map(lambda a: tuple[a, ...]), pair.map(lambda p: tuple[p[0], p[1]]),
        inner.map(lambda a: dict[str, a]),
        inner.map(lambda a: _safe(lambda x: Annotated[x, "meta"], a)),
        pair.map(lambda p: _safe(lambda x, y: Union[x, y], *p)),
        pair.map(lambda p: _safe(lambda x, y: Union[x, y, None], *p)),
        inner.map(lambda a: _safe(lambda x: x | None, a)),
    )


ANNOTATIONS = st.recursive(LEAF_ANNOTATIONS, _extend_annotations, max_leaves=4)

_LOOK_LIST = [
    "1", "-7", "+3", " 42 ", "1_000", "١٢٣", "007", "3.7", "1e5", "-0.0", "nan", "inf", "-Infinity", "1e400",
    "9" * 30, "true", "False", " YES ", "on", "0", "off", "\xa0true\xa0", "tRuE\x1c", "TRUE",
    "2026-01-02", "2026-01-02T03:04:05", "2026-01-02T03:04:05+05:30", "12:30", "12:30:45.123456", "not a date",
    str(uuid.UUID(int=5)), "{12345678-1234-5678-1234-567812345678}", "aGVsbG8=", "aGVsbG8", "!!", "",
    "red", "RED", "blue", "dark", "DARK", "X", "y", "2.5", "a", "b", "x", "1.0", "0x10", "1.5e3",
]
LOOKALIKES = st.sampled_from(_LOOK_LIST)
LOOKALIKES = LOOKALIKES | st.just("5000 nines").map(lambda _: "9" * 5000)
KEY_NAMES = st.sampled_from(["x", "y", "name", "qty", "tags", "when", "colour", "point", "items", "kids", "parent",
                             "a", "b", "c", "n", "z"])
VALUES = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(),
              st.sampled_from([2**53 + 1, 10**400, -(2**63), 2**64, 2**53, -13, 13]), HUGE_INT,
              st.floats(allow_nan=True, allow_infinity=True), st.sampled_from([-0.0, 3.0, 1e300, 2.5, 2.0**53]),
              LOOKALIKES, LOOKALIKES, TEXT),
    lambda c: st.one_of(st.lists(c, max_size=4), st.dictionaries(KEY_NAMES | TEXT, c, max_size=4)),
    max_leaves=10)


_INT_LOOK = ["1", "-7", "+3", " 42 ", "1_000", "١٢٣", "007", "3.7", "1e5", "0x10", "", "9" * 30, "1.0", "-0"]
_FLOAT_LOOK = ["3.7", "-0.0", "1e5", "1.5e3", "nan", "inf", "-Infinity", "1e400", " 2.5 ", "1_0.5", "١.٥", ".5", "5."]
_BOOL_LOOK = ["true", "False", " YES ", "on", "0", "off", "\xa0true\xa0", "tRuE\x1c", "TRUE", "y", "2", "１"]
_DATE_LOOK = ["2026-01-02", "2026-01-02T03:04:05", "2026-01-02T03:04:05+05:30", "12:30", "12:30:45.123456",
              "20260102", "2026-W01-1", "not a date", "2026-13-01"]
_UUID_LOOK = [str(uuid.UUID(int=5)), "{12345678-1234-5678-1234-567812345678}", "urn:uuid:" + str(uuid.UUID(int=9)),
              "12345678123456781234567812345678", "nope"]
_DEC_LOOK = ["1.50", "-0", "1e5", "NaN", "Infinity", "-inf", "sNaN", "1_000.5", " 2 ", "x"]
_B64_LOOK = ["aGVsbG8=", "aGVsbG8", "!!", "", "aGk=\n", "YQ=="]


def _field_hints(cls) -> dict:
    try:
        return typing.get_type_hints(cls)
    except Exception:
        return {}


def values_for(annotation, depth: int = 0):
    """Values that reach `annotation`'s real conversion path, plus near misses."""
    if depth > 3:
        return VALUES
    origin, args = typing.get_origin(annotation), typing.get_args(annotation)
    if origin is Annotated:
        return values_for(args[0], depth)
    if getattr(annotation, "__supertype__", None) is not None:
        return values_for(annotation.__supertype__, depth)
    if origin in (Union, types.UnionType):
        return st.one_of(st.none(), *[values_for(a, depth) for a in args if a is not type(None)])
    if origin is Literal:
        texts = [str(c.value if isinstance(c, enum.Enum) else c) for c in args]
        return st.one_of(st.sampled_from(args), st.sampled_from(texts), st.sampled_from([1, 1.0, True, "1", None]))
    scalars = st.one_of(st.integers(-5, 5), st.floats(allow_nan=True), st.booleans(), st.none(),
                        st.sampled_from([2**53 + 1, 2.0**53, 10**400, 3.0, -0.0]), HUGE_INT)
    if annotation is bool:
        return st.one_of(st.sampled_from(_BOOL_LOOK), scalars)
    if annotation is int:
        return st.one_of(st.sampled_from(_INT_LOOK), LOOKALIKES, scalars, st.integers())
    if annotation is float:
        return st.one_of(st.sampled_from(_FLOAT_LOOK), st.sampled_from(_INT_LOOK), scalars, st.integers(),
                         st.floats(allow_nan=True, allow_infinity=True))
    if annotation is str:
        return st.one_of(TEXT, scalars, st.lists(st.integers(), max_size=2), st.just({"a": 1}))
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        members = list(annotation)
        names = [m.name for m in members] + [m.name.lower() for m in members]
        values = [m.value for m in members] + [str(m.value) for m in members]
        return st.one_of(st.sampled_from(members), st.sampled_from(names), st.sampled_from(values), scalars,
                         st.sampled_from(["RED", "red", "X", "dark", "3"]))
    if annotation in (dt.date, dt.datetime, dt.time):
        return st.one_of(st.sampled_from(_DATE_LOOK), st.dates(), st.datetimes(), st.times(), scalars)
    if annotation is uuid.UUID:
        return st.one_of(st.sampled_from(_UUID_LOOK), st.uuids(), scalars)
    if annotation is decimal.Decimal:
        return st.one_of(st.sampled_from(_DEC_LOOK), scalars, st.floats(allow_nan=True, allow_infinity=True))
    if annotation is bytes:
        return st.one_of(st.sampled_from(_B64_LOOK), st.binary(max_size=4), scalars)
    if origin in (list, set, frozenset):
        item = values_for(args[0], depth + 1) if args else VALUES
        return st.one_of(st.lists(item, max_size=4), st.lists(item, max_size=4), item, st.just({"a": 1}))
    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return st.one_of(st.lists(values_for(args[0], depth + 1), max_size=4), VALUES)
        if args:
            exact = st.tuples(*[values_for(a, depth + 1) for a in args]).map(list)
            return st.one_of(exact, exact, st.lists(VALUES, max_size=3))
        return st.lists(VALUES, max_size=3)
    if origin is dict:
        inner = values_for(args[1], depth + 1) if len(args) == 2 else VALUES
        return st.one_of(st.dictionaries(TEXT | KEY_NAMES, inner, max_size=3), VALUES)
    if dataclasses.is_dataclass(annotation) and isinstance(annotation, type):
        hints = _field_hints(annotation)
        fields = {f.name: (values_for(hints[f.name], depth + 1) if f.name in hints else VALUES)
                  for f in dataclasses.fields(annotation)}
        names = list(fields)
        return st.one_of(
            st.fixed_dictionaries(fields), st.fixed_dictionaries(fields),
            st.fixed_dictionaries({}, optional=fields),
            st.fixed_dictionaries(fields, optional={"extra": VALUES}),
            st.dictionaries(st.sampled_from(names) | KEY_NAMES, VALUES, max_size=3), VALUES)
    if current_schema._is_typeddict(annotation):
        hints = _field_hints(annotation)
        fields = {k: values_for(v, depth + 1) for k, v in hints.items()}
        return st.one_of(st.fixed_dictionaries(fields), st.fixed_dictionaries({}, optional=fields),
                         st.fixed_dictionaries(fields, optional={"extra": VALUES}), VALUES)
    return VALUES


@st.composite
def coerce_cases(draw):
    annotation = draw(ANNOTATIONS)
    aimed = values_for(annotation)
    value = draw(st.one_of(aimed, aimed, aimed, VALUES))
    return value, annotation


def coerce_outcome(fn, value, annotation):
    try:
        out = fn(value, annotation)
    except Exception as e:
        return ("err", type(e).__name__)
    return ("ok", out, out is value)


@DIFF
@given(coerce_cases())
def test_coerce_matches_2_9_1(case):
    value, annotation = case
    old = coerce_outcome(oracle.coerce, copy.deepcopy(value), annotation)
    new = coerce_outcome(current_coerce, copy.deepcopy(value), annotation)
    if old[0] == "ok" and new[0] == "ok":
        assert same(old[1], new[1]), show(value, annotation, old[1], new[1])
        assert old[2] == new[2], show("identity differs", value, annotation)
    else:
        assert old == new, show(value, annotation, old, new)


GRID_ANNOTATIONS = [
    str, int, float, bool, Any, None, bytes, dt.date, dt.datetime, dt.time, uuid.UUID, decimal.Decimal, Colour, Num,
    Shade, Mixed, Flags, Level, UserId, Name, Literal[1, 2], Literal["a", "b"], Literal[True], Literal[Colour.RED, "x"],
    Literal[1, True, "1", 1.5, None], Literal[2.5, "2.5"], Literal[Num.ONE], Optional[int], Optional[bool],
    Annotated[float, "m"], Union[int, str], list[int], list[bool], set[int], frozenset[str], tuple[int, ...],
    tuple[int, str], tuple[()], dict[str, float], typing.List, typing.Tuple, typing.Dict, list, CPoint, CItem, CNode,
    CFrozen, CInit, CBroken, CValidating, CTD, CTDPartial, CTDMixed, "int", 5,
]
GRID_VALUES = (
    _LOOK_LIST + _INT_LOOK + _FLOAT_LOOK + _BOOL_LOOK + _DATE_LOOK + _UUID_LOOK + _DEC_LOOK + _B64_LOOK
    + ["9" * 4300, "9" * 4301, "ONE", "one", "A", "3"]
    + [None, True, False, 0, 1, 2, -1, 13, -13, 2**53, 2**53 + 1, 2**63, 10**400, HUGE, 0.0, -0.0, 1.0, 2.5, 3.7,
       1e300, math.nan, math.inf, -math.inf, 2.0**53, [], ["1", "2"], [1, "x"], ["1", "1"], [[1]], {}, {"x": "1"},
       {"x": "1", "y": "2.5"}, {"x": 1, "z": 2}, {"name": "n", "qty": "2", "tags": ["a", 1]},
       {"name": "n", "kids": [{"name": "k"}]}, {"a": "1", "b": ["1.5", 2]}, {"a": 1, "c": "red"}, {"n": -1},
       {"n": 13}, {"a": "x", "b": 1}, b"bytes"]
)


def test_coerce_grid_matches_2_9_1():
    """Every grid annotation against every edge value: the scalar rules
    (ASCII fast paths, whitespace, digit limits, enum names) each get hit."""
    bad = []
    for annotation in GRID_ANNOTATIONS:
        for value in GRID_VALUES:
            old = coerce_outcome(oracle.coerce, copy.deepcopy(value), annotation)
            new = coerce_outcome(current_coerce, copy.deepcopy(value), annotation)
            if old[0] == "ok" and new[0] == "ok":
                ok = same(old[1], new[1]) and old[2] == new[2]
            else:
                ok = old == new
            if not ok:
                bad.append((annotation, value if not isinstance(value, int) or abs(value) < 10**50 else "big", old, new))
    assert not bad, f"{len(bad)} differences, first: {bad[:5]}"


@DIFF
@given(coerce_cases())
def test_coerce_never_raises_what_it_promises_to_swallow(case):
    value, annotation = case
    try:
        current_coerce(value, annotation)
    except (RecursionError, ArithmeticError, ValueError, TypeError) as e:
        pytest.fail(f"coerce({show(value)}, {annotation!r}) raised {type(e).__name__}: {e}")
    except Exception:
        pass  # anything else (a dataclass's own RuntimeError) propagates by design


@DIFF
@given(st.one_of(st.integers(), st.sampled_from([2**53 + 1, 2**53, 10**400, -(2**63)]), HUGE_INT))
def test_coerce_loses_no_information_between_int_float_and_str(i):
    f = current_coerce(i, float)
    assert (type(f) is float and f == i) or f is i, (i, f)
    if abs(i) < 10**4300:  # within the int/str digit limit
        assert same(current_coerce(str(i), int), i)
        assert current_coerce(i, str) == str(i)
    else:
        assert current_coerce(i, str) is i  # str() of it raises; passed through


@DIFF
@given(st.floats(allow_nan=True, allow_infinity=True))
def test_coerce_loses_no_information_between_float_int_and_str(f):
    g = current_coerce(f, int)
    if math.isfinite(f) and f.is_integer():
        assert type(g) is int and g == f
    else:
        assert g is f
    back = current_coerce(repr(f), float)
    if math.isfinite(f):
        assert same(back, f), (f, back)
    else:
        assert back == repr(f)  # "nan" and "inf" are not JSON numbers: passed through
    assert current_coerce(f, str) == str(f)


# ============================================================ binding and dispatch


def make_handlers(m):
    """The same handler signatures for either side, raising that side's errors."""
    Response, HTTPError = m.Response, m.HTTPError

    def typed(id: int, limit: int = 10, active: bool = False, day: Optional[dt.date] = None,
              ratio: float = 1.0, colour: Colour = Colour.RED):
        vals = (id, limit, active, day, ratio, colour)
        return {"id": id, "limit": limit, "active": active, "day": day, "ratio": ratio, "colour": colour,
                "types": [type(v).__name__ for v in vals]}

    def lists(tags: list[str], n: Optional[list[int]] = None, fixed: tuple[int, str] = (0, "")):
        return {"tags": tags, "n": n, "fixed": fixed, "types": [type(v).__name__ for v in (tags, n, fixed)]}

    def posonly(a: int, /, b: str = "x", *args, **kwargs):
        return {"a": a, "b": b, "args": list(args), "kwargs": kwargs}

    def with_req(req, x: int = 0):
        return {"method": req.method, "path": req.path, "params": req.params, "query": req.query,
                "t": req.query_list("t"), "user": req.user, "scopes": req.scopes, "x": x, "repr": repr(req),
                "headers": req.headers}

    def body_json(req):
        return {"json": req.json(), "a": req.get("a", "absent")}

    def item(item: CItem):
        return item

    def spec(spec: CTD):
        return spec

    async def asynch(x: int = 1, colour: Colour = Colour.RED):
        await asyncio.sleep(0)
        return {"x": x, "colour": colour}

    def gen(n: int = 3):
        yield from range(max(0, min(n, 20)))

    def returns(kind: str = "dict"):
        def cyclic():
            d = {}
            d["d"] = d
            return d
        table = {
            "dict": lambda: {"a": 1}, "none": lambda: None, "bytes": lambda: b"\x00raw",
            "resp": lambda: Response({"a": [1, 2]}, status=201, headers={"x-a": "1", "x-n": 2}),
            "html": lambda: Response("<p>hi</p>", content_type="text/html"),
            "item": lambda: CItem("n", 1, ["t"]), "set": lambda: {3, 1, 2}, "nan": lambda: {"v": float("nan")},
            "status": lambda: Response({}, status=1000), "header": lambda: Response({}, headers={"x": "a\r\nb"}),
            "pairs": lambda: Response([], headers=[("set-cookie", "a=1"), ("set-cookie", "b=2")]),
            "empty": lambda: Response(None, status=201), "cyclic": cyclic,
        }
        return table.get(kind, lambda: kind)()

    def raises(how: str = "http"):
        if how == "http":
            raise HTTPError(404, "nope", hint="look elsewhere")
        if how == "code":
            raise HTTPError(409, {"why": "dup"}, code="WC999")
        if how == "status":
            raise HTTPError("418", "teapot")
        if how == "bad":
            raise HTTPError(9999, "nonsense")
        if how == "value":
            raise ValueError("boom")
        if how == "exit":
            raise SystemExit(2)
        if how == "interrupt":
            raise KeyboardInterrupt
        if how == "invalid":
            raise m.InvalidJSON("custom")
        return {"how": how}

    def required(a: int, b: str):
        return {"a": a, "b": b}

    def kwonly(*, k: int = 0, d: Optional[decimal.Decimal] = None, u: Optional[uuid.UUID] = None,
               raw: Optional[bytes] = None, lit: Literal["a", "b", 1] = "a"):
        return {"k": k, "d": d, "u": u, "raw": raw, "lit": lit}

    return [typed, lists, posonly, with_req, body_json, item, spec, asynch, gen, returns, raises, required, kwonly]


HANDLER_COUNT = len(make_handlers(oracle))
ASYNC_INDEX = 7
# Each handler's own parameter names, so most requests reach its binder's
# real work (repeated `tags`, an `item` body, a `kind` that picks a path).
HANDLER_NAMES = [
    ["id", "limit", "active", "day", "ratio", "colour"], ["tags", "n", "fixed"], ["a", "b", "args", "kwargs"],
    ["x", "t", "req"], ["a"], ["item", "name", "qty", "tags"], ["spec"], ["x", "colour"], ["n"], ["kind"],
    ["how"], ["a", "b"], ["k", "d", "u", "raw", "lit"],
]
_RETURN_KINDS = ["dict", "none", "bytes", "resp", "html", "item", "set", "nan", "status", "header", "pairs",
                 "empty", "cyclic", "other"]
_RAISE_KINDS = ["http", "code", "status", "bad", "value", "exit", "interrupt", "invalid", "other"]
_SMALL_TEXT = st.one_of(st.sampled_from(["a", "b", "x", "", "日本", "a b", "1"]), TEXT)
_POOLS = {
    "id": st.sampled_from(_INT_LOOK), "limit": st.sampled_from(_INT_LOOK), "x": st.sampled_from(_INT_LOOK),
    "n": st.sampled_from(_INT_LOOK + ["25", "-1", "3"]), "k": st.sampled_from(_INT_LOOK),
    "qty": st.sampled_from(_INT_LOOK), "a": st.sampled_from(_INT_LOOK) | _SMALL_TEXT,
    "active": st.sampled_from(_BOOL_LOOK), "day": st.sampled_from(_DATE_LOOK),
    "ratio": st.sampled_from(_FLOAT_LOOK), "colour": st.sampled_from(["red", "blue", "RED", "BLUE", "green", "1"]),
    "kind": st.sampled_from(_RETURN_KINDS), "how": st.sampled_from(_RAISE_KINDS), "d": st.sampled_from(_DEC_LOOK),
    "u": st.sampled_from(_UUID_LOOK), "raw": st.sampled_from(_B64_LOOK),
    "lit": st.sampled_from(["a", "b", "1", "c", "A", "1.0"]),
}
ALL_NAMES = sorted({n for names in HANDLER_NAMES for n in names} | {"item", "spec", "zzz"})


def _pool(name):
    return _POOLS.get(name, _SMALL_TEXT)


_JSONISH = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(-100, 100), st.floats(allow_nan=False), _SMALL_TEXT),
    lambda c: st.one_of(st.lists(c, max_size=3), st.dictionaries(st.sampled_from(ALL_NAMES), c, max_size=3)),
    max_leaves=6)


def _body_value(name):
    typed = {"id": st.integers(-5, 5), "qty": st.integers(-5, 5), "n": st.integers(-2, 30), "x": st.integers(),
             "active": st.booleans() | st.integers(0, 2), "ratio": st.floats(allow_nan=False) | st.integers(),
             "tags": st.lists(_SMALL_TEXT | st.integers(), max_size=3), "fixed": st.lists(_JSONISH, max_size=3),
             "item": st.fixed_dictionaries({"name": _SMALL_TEXT, "qty": st.integers(-3, 3) | _pool("qty"),
                                            "tags": st.lists(_SMALL_TEXT, max_size=2)},
                                           optional={"when": _pool("day"), "colour": _pool("colour"),
                                                     "bogus": _JSONISH}),
             "spec": st.fixed_dictionaries({"a": _pool("a") | st.integers(), "b": st.lists(_pool("ratio") |
                                                                                            st.floats(), max_size=2)},
                                           optional={"extra": _JSONISH})}
    return st.one_of(_pool(name), typed.get(name, _JSONISH), _JSONISH)


@st.composite
def handler_requests(draw, exclude=()):
    index = draw(st.integers(0, HANDLER_COUNT - 1).filter(lambda i: i not in exclude))
    own = st.sampled_from(HANDLER_NAMES[index])
    names = st.one_of(own, own, own, st.sampled_from(ALL_NAMES))
    path_params = {n: draw(_pool(n)) for n in draw(st.lists(names, max_size=2))}
    pairs = [(n, draw(_pool(n))) for n in draw(st.lists(names, max_size=6))]
    query: dict = {}
    for k, v in pairs:
        query[k] = v
    body_kind = draw(st.sampled_from(["empty", "json", "json", "json", "bad", "list"]))
    if body_kind == "json":
        body = json.dumps({n: draw(_body_value(n)) for n in draw(st.lists(names, max_size=4))}).encode()
    elif body_kind == "bad":
        body = draw(st.sampled_from([b"{bad", b'{"a": NaN}', b"\xff", b"[" * 600 + b"]" * 600, b" "]))
    elif body_kind == "list":
        body = b"[1, 2]"
    else:
        body = b""
    raw = {"method": draw(st.sampled_from(["GET", "POST", "PUT"])), "path": draw(st.sampled_from(["/p", "/a/b", "/ü"])),
           "path_params": path_params, "query": query, "headers": {"x-h": "1"}, "body": body, "scopes": ["read"]}
    if draw(st.booleans()):
        raw["query_all"] = pairs
    if draw(st.booleans()):
        raw["user"] = {"id": "u1", "authenticated": True, "scopes": ["read"]}
    return index, raw


class Sink:
    """A duck-typed completer: no `abandoned`, as a test or a custom caller has."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.calls: list = []

    def complete(self, status, body, content_type="application/json", headers=None):
        self.calls.append(("complete", status, bytes(body), content_type,
                           None if headers is None else [tuple(h) for h in headers]))
        self.done.set()

    def fail(self, message):
        self.calls.append(("fail", message))
        self.done.set()

    def wait(self):
        assert self.done.wait(30), "the completer was never called"
        return self.calls


@pytest.fixture(scope="module")
def bound():
    """(old handlers, new handlers, old Dispatcher, new Dispatcher), tracebacks hidden."""
    saved = (oracle._EXPOSE_TRACEBACKS, current._EXPOSE_TRACEBACKS)
    oracle._EXPOSE_TRACEBACKS = current._EXPOSE_TRACEBACKS = False
    old_h = [oracle._bind_handler(fn, oracle._request_param(fn)) for fn in make_handlers(oracle)]
    new_h = [current_app._bind_handler(fn, current_app._request_param(fn)) for fn in make_handlers(current)]
    old_d, new_d = oracle.Dispatcher(old_h, workers=1), current.Dispatcher(new_h, workers=1)
    try:
        yield old_h, new_h, old_d, new_d
    finally:
        old_d.shutdown()
        new_d.shutdown()
        oracle._EXPOSE_TRACEBACKS, current._EXPOSE_TRACEBACKS = saved


def bind_outcome(handler, req):
    try:
        out = handler(req)
        if inspect.isgenerator(out):
            out = list(out)
    except (Exception, SystemExit, KeyboardInterrupt) as e:
        return ("err", type(e).__name__, str(e), getattr(e, "status", None))
    return ("ok", out)


@DIFF
@given(handler_requests(exclude=(ASYNC_INDEX,)))
def test_binding_matches_2_9_1(bound, case):
    index, raw = case
    old_h, new_h, _, _ = bound
    old = bind_outcome(old_h[index], oracle.Request(copy.deepcopy(raw)))
    new = bind_outcome(new_h[index], current.Request(copy.deepcopy(raw)))
    if old[0] == "ok" and new[0] == "ok":
        # Compared through each side's own encoder: handlers expose the bound
        # types in their results, and a cyclic result must not hang `same`.
        assert type(old[1]).__name__ == type(new[1]).__name__
        assert encode_outcome(oracle, const(old[1])) == encode_outcome(current, const(new[1])), (index, raw)
    else:
        assert old == new, (index, raw, old, new)


def as_2_9_1(calls: list) -> list:
    """The 2.11.0 delivery of an unhandled exception, as 2.9.1 made it: a
    500 WC002 response whose body is exactly the runtime's own error plus
    ``type`` becomes ``("fail", message)``. Anything else is left alone."""
    out = []
    for call in calls:
        if call[0] == "complete" and call[1] == 500 and call[3] == "application/json" \
                and call[4] == [("x-webcortex-error", "WC002")]:
            from webcortex.errors import error_body

            body = json.loads(call[2])
            err = body.get("error", {})
            expected = error_body(500, err.get("message", ""), "WC002")
            if isinstance(err.get("type"), str) and err["type"] and \
                    {"error": {k: v for k, v in err.items() if k != "type"}} == expected:
                out.append(("fail", err["message"]))
                continue
        out.append(call)
    return out


@DIFF
@given(handler_requests())
def test_dispatch_matches_2_9_1(bound, case):
    index, raw = case
    _, _, old_d, new_d = bound
    old, new = Sink(), Sink()
    with open(os.devnull, "w") as devnull, contextlib.redirect_stderr(devnull):
        old_d.submit(index, copy.deepcopy(raw), old)
        new_d.submit(index, copy.deepcopy(raw), new)
        old_calls, new_calls = old.wait(), new.wait()
    assert len(new_calls) == 1, new_calls
    assert as_2_9_1(new_calls) == old_calls, (index, raw)


def _req(query=None, path_params=None, body=b"", query_all=None, **extra):
    raw = {"method": "GET", "path": "/p", "path_params": path_params or {}, "query": query or {}, "headers": {},
           "body": body, "scopes": [], **extra}
    if query_all is not None:
        raw["query_all"] = query_all
    return raw


DISPATCH_GRID = (
    [(9, _req({"kind": k})) for k in _RETURN_KINDS]
    + [(10, _req({"how": h})) for h in _RAISE_KINDS]
    + [(0, _req(path_params={"id": v})) for v in _INT_LOOK]
    + [(0, _req({"active": v}, {"id": "1"})) for v in _BOOL_LOOK]
    + [(0, _req({"day": v}, {"id": "1"})) for v in _DATE_LOOK]
    + [(0, _req({"ratio": v}, {"id": "1"})) for v in _FLOAT_LOOK]
    + [(0, _req({"colour": v}, {"id": "1"})) for v in ["red", "blue", "RED", "green", "1"]]
    + [(0, _req()), (0, _req(body=b'{"id": 3, "active": 1, "ratio": 2}')), (0, _req(body=b'{"id": true}'))]
    + [(1, _req({"tags": "b"}, query_all=[("tags", "a"), ("tags", "b")])), (1, _req({"tags": "b"})),
       (1, _req({"tags": "x", "n": "2"}, query_all=[("tags", "x"), ("n", "1"), ("n", "2")])),
       (1, _req({"tags": "x", "n": "q"}, query_all=[("tags", "x"), ("n", "1"), ("n", "q")])),
       (1, _req({"tags": "x", "fixed": "y"}, query_all=[("tags", "x"), ("fixed", "1"), ("fixed", "y")])),
       (1, _req({"tags": "x", "fixed": "y"}, query_all=[("fixed", "1"), ("fixed", "y"), ("fixed", "z")])),
       (1, _req(path_params={"tags": "p"}, query={"tags": "q"}, query_all=[("tags", "q"), ("tags", "r")])),
       (1, _req(body=b'{"tags": ["a", 1], "n": ["1", 2.0, "x"], "fixed": [1, 2]}')), (1, _req())]
    + [(2, _req({"a": "1", "b": "x"})), (2, _req({"a": "x"})), (2, _req()), (2, _req({"a": "1", "args": "z"}))]
    + [(3, _req({"x": "5", "t": "b"}, query_all=[("t", "a"), ("t", "b")])), (3, _req({"t": "b"})),
       (3, _req(user={"id": "u", "authenticated": True, "scopes": ["a"]}))]
    + [(4, _req(body=b)) for b in (b"", b"{bad", b'{"a": 1}', b"[1]", b"\xff", b'{"a": NaN}', "[" * 600 + "]" * 600,
                                   '{"a": "str body"}', b"9" * 4301)]
    + [(5, _req(body=b)) for b in (b'{"item": {"name": "n", "qty": "2", "tags": ["a"]}}',
                                   b'{"item": {"name": "n", "qty": 2, "tags": "a", "when": "2026-01-02"}}',
                                   b'{"item": {"name": "n"}}', b'{"item": {"bogus": 1}}', b'{"item": [1]}', b"")]
    + [(6, _req(body=b)) for b in (b'{"spec": {"a": "1", "b": ["2.5", 3]}}', b'{"spec": {"a": 1, "z": 2}}',
                                   b'{"spec": 5}')]
    + [(7, _req({"x": v, "colour": c})) for v in ("1", "x", "") for c in ("red", "RED", "no")]
    + [(8, _req({"n": v})) for v in ("0", "3", "25", "-1", "x", "1e2")]
    + [(11, _req()), (11, _req({"a": "1"})), (11, _req({"a": "1", "b": "2"})), (11, _req(body=b'{"b": 1}'))]
    + [(12, _req({"k": k, "d": d, "u": u, "raw": r, "lit": lit}))
       for k, d, u, r, lit in zip(_INT_LOOK, _DEC_LOOK * 2, _UUID_LOOK * 3, _B64_LOOK * 3, ["a", "b", "1", "c", "A"] * 3)]
)


def test_dispatch_grid_matches_2_9_1(bound):
    _, _, old_d, new_d = bound
    bad = []
    with open(os.devnull, "w") as devnull, contextlib.redirect_stderr(devnull):
        for index, raw in DISPATCH_GRID:
            old, new = Sink(), Sink()
            old_d.submit(index, copy.deepcopy(raw), old)
            new_d.submit(index, copy.deepcopy(raw), new)
            old_calls, new_calls = old.wait(), new.wait()
            if old_calls != as_2_9_1(new_calls) or len(new_calls) != 1:
                bad.append((index, raw, old_calls, new_calls))
    assert not bad, f"{len(bad)} differences, first: {bad[:3]}"
