"""Seeded fuzzing of the guard core (PLAN-shared 8.3): CI-safe, no Hypothesis.

* URLs: whatever vet_url allows must, by an independent oracle (urllib.parse + ipaddress),
  name a declared host and port, with no user info.
* File names: whatever check_name allows stays inside the root by a normpath oracle.
* Redaction: no registered value (or its encoded forms) survives any generated message.
"""
from __future__ import annotations

import base64
import ipaddress
import os
import random
import urllib.parse

import pytest

from webcortex.guard import _core as core

SEEDS = range(int(os.environ.get("GUARD_FUZZ_SEEDS", "6")))

DECLARED = [("https", "api.acme.com", 443, False), ("https", "*.acme.com", 443, False),
            ("http", "127.0.0.1", 8931, True)]
PIECES = {
    "scheme": ["https", "http", "HTTPS", "ftp", "file", "javascript", "", "hTTp"],
    "sep": ["://", ":/", ":", "://", "://", ":\\\\"],
    "user": ["", "", "", "user@", "user:pw@", "api.acme.com@", "@", "%40@"],
    "host": ["api.acme.com", "API.acme.com", "eu.acme.com", "acme.com", "evil-acme.com", "acme.com.evil.io",
             "127.0.0.1", "127.1", "0x7f.1", "2130706433", "0177.0.0.1", "[::1]", "[::ffff:127.0.0.1]",
             "169.254.169.254", "api.acme.com.", "*.acme.com", "", "api.аcme.com", "a.b.acme.com", "10.0.0.1",
             "[fd00:ec2::254]", "0.0.0.0", "api.acme.com\\evil.io", "api.acme.com%2f.evil.io"],
    "port": ["", "", ":443", ":8931", ":80", ":8443", ":0", ":99999", ":-1", ":", ":443:443"],
    "path": ["", "/", "/v1/issues", "/a%2Fb", "/..", "/../x", "?q=1", "#frag", "/x\r\n", "/ x", "/\t", "/%00",
             "/@evil.example", "//evil.example/x"],
}


def _oracle_allows(url: str, host: str, port: int) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.username is not None or parts.password is not None or "\\" in url:
        return False
    oracle_host = (parts.hostname or "").lower()
    if not oracle_host.isascii():  # an IDN label: compare its ASCII (punycode) form
        try:
            oracle_host = oracle_host.encode("idna").decode("ascii")
        except UnicodeError:
            return False
    try:
        oracle_port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        return False
    try:
        ipaddress.ip_address(oracle_host)
        literal = True
    except ValueError:
        literal = False
    shown = f"[{oracle_host}]" if literal and ":" in oracle_host else oracle_host
    if shown != host or oracle_port != port:
        return False
    for scheme, declared, declared_port, private in DECLARED:
        if scheme != parts.scheme.lower() or declared_port != port:
            continue
        if declared.startswith("*.") and host.endswith(declared[1:]) and len(host) > len(declared) - 1:
            return True
        if host == declared:
            return True
    return False


@pytest.mark.parametrize("seed", SEEDS)
def test_vet_url_never_allows_what_the_oracle_refuses(seed):
    rng = random.Random(seed)
    policy = core.Policy()
    for scheme, host, port, private in DECLARED:
        policy.add_origin(core.Origin(scheme, host, port, allow_private=private))
    allowed = 0
    bases = ["https://api.acme.com/v1/issues?state=open", "https://eu.acme.com/x", "http://127.0.0.1:8931/issues",
             "https://a.b.acme.com:443/"]
    tricky = list("@:/\\.%#?[]* \t\r\n\x00\u3002\uff0e") + ["%2e", "%40", "..", "0x", "\u0430", "A", "Z"]
    for i in range(6000):
        if i % 2:
            url = "".join(rng.choice(PIECES[k]) for k in ("scheme", "sep", "user", "host", "port", "path"))
        else:
            url = rng.choice(bases)
            for _ in range(rng.randint(0, 2)):
                at = rng.randrange(len(url) + 1)
                url = url[:at] + rng.choice(tricky) + url[at + rng.choice([0, 0, 1]):]
        try:
            origin, host, port, target = core.vet_url(policy, url)
        except core.GuardError as exc:
            assert exc.kind == "net"
            continue
        allowed += 1
        assert _oracle_allows(url, host, port), url
        assert target.startswith("/") and "#" not in target and "\\" not in target
        assert not any(ord(c) < 0x21 for c in target)
    assert allowed > 300


@pytest.mark.parametrize("seed", SEEDS)
def test_allowed_names_stay_inside_the_root(seed):
    rng = random.Random(seed)
    alphabet = ["a", "b", "notes", ".", "..", "/", "\\", ":", "~", "\x00", " ", "%2f", "%2e", "CON", "nul", "x.txt",
                "é", "‮", "-", "_", "\n"]
    root = os.path.realpath("/guard-fuzz-root")
    allowed = 0
    for _ in range(5000):
        name = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 8)))
        try:
            parts = core.check_name(name)
        except core.GuardError as exc:
            assert exc.reason == "path_refused"
            continue
        allowed += 1
        joined = os.path.normpath(os.path.join(root, *parts))
        assert joined.startswith(root + os.sep), name
        assert ".." not in parts and "" not in parts
    assert allowed > 100


@pytest.mark.parametrize("seed", SEEDS)
def test_no_registered_value_survives(seed):
    rng = random.Random(seed)
    redactor = core.Redactor()
    charset = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.~+/=@:&%!$"
    secrets = {}
    for i in range(5):
        value = "".join(rng.choice(charset) for _ in range(rng.randint(8, 40)))
        secrets[f"S{i}"] = value
        redactor.add(f"S{i}", value)
    filler = "lorem ipsum dolor sit amet, consectetur adipiscing elit ".split()
    for _ in range(400):
        pieces = []
        for _ in range(rng.randint(1, 12)):
            if rng.random() < 0.4:
                value = rng.choice(list(secrets.values()))
                form = rng.choice([value, base64.b64encode(value.encode()).decode(),
                                   base64.urlsafe_b64encode(value.encode()).decode().rstrip("="),
                                   urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value)])
                pieces.append(form)
            else:
                pieces.append(rng.choice(filler))
        text = rng.choice([" ", "", "\n", "&", "="]).join(pieces)
        limit = rng.choice([None, 50, 200, 500])
        shown = redactor.scrub(text, limit)
        for value in secrets.values():
            assert value not in shown, (value, shown)
            assert base64.b64encode(value.encode()).decode().rstrip("=") not in shown
            assert urllib.parse.quote(value, safe="") not in shown
        if limit:
            assert len(shown) <= limit
