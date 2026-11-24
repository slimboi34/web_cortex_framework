"""The guard core: capability checks for tool servers and agent CLIs.

Framework-neutral and standard-library only. The same bytes ship in Jongo (jongo/guard/_core.py)
and WebCortex (python/webcortex/guard/_core.py); a test in each repository pins this file's
sha256 against tests/agent_security_vectors.json, so the two cannot drift. Change it in both
projects or in neither. Nothing here imports either framework.

What it gives a tool server, so the developer does not write the dangerous parts:

* :class:`HttpClient` / :class:`Upstream`: outbound HTTP to declared origins only. The name is
  resolved once, every address is classified (loopback, private, link-local, metadata, ...)
  and the connection goes to the vetted address (no second lookup, so DNS rebinding can't
  move it). No redirects unless asked, and credentials are dropped when a redirect changes
  origin. One deadline, response and decompression caps, no proxy variables, TLS always
  verified.
* :class:`Root`: files under a named directory. Relative names only; ``..``, absolute paths,
  NUL, Windows drive/UNC/stream/reserved names refused; opened one component at a time with
  ``O_NOFOLLOW`` and ``dir_fd`` on POSIX (no check-then-open gap); regular files only; a size cap.
* :class:`Program`: a declared executable run with an argument list (never a shell), a
  rebuilt environment, a timeout that kills the process group, and capped output.
* :class:`Secret` and :class:`Redactor`: a secret loaded by name, that never prints, and whose
  value (and its base64 and URL-encoded forms) is scrubbed from every outgoing text.
* :func:`strip_invisible`: removes text a human can't see but a model reads.
* :func:`install_tripwire`: an audit hook (PEP 578) that, during a tool call, refuses
  connections, programs and file writes the policy doesn't declare. It is a TRIPWIRE, NOT A
  SANDBOX: code that uses ctypes, a C extension or a child process can step around it.
* :func:`definitions_digest` and :func:`audit_record`: the shared "agent-defs-v1" hash and the
  audit-log record.

Every refusal is a :class:`GuardError` carrying ``kind`` (net, fs, proc, secret, limit, policy),
a stable ``reason`` token and a ``detail`` dict; each framework maps (kind, reason) to its codes.
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import errno
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import zlib

__all__ = [
    "GuardError", "Policy", "Origin", "Secret", "Redactor", "REDACTOR", "redact", "classify_ip", "vet_url",
    "HttpClient", "Response", "Upstream", "Root", "Program", "Completed", "run_program", "after_options",
    "refuse_options", "sqlite_readonly", "strip_invisible", "definitions_digest", "canonical_json",
    "audit_record", "validate_audit", "install_tripwire", "scope", "trusted", "deadline_scope", "remaining",
    "upstream_log", "KINDS", "CORE_VERSION",
]

CORE_VERSION = 1
KINDS = ("net", "fs", "proc", "secret", "limit", "policy")
MiB = 1024 * 1024


class GuardError(Exception):
    """A refusal or failure of a guard helper.

    ``kind`` is one of :data:`KINDS`; ``reason`` a short stable token (``"origin_not_allowed"``);
    ``detail`` a dict of facts, already free of secret values. ``str()`` is the message.
    """

    def __init__(self, kind: str, reason: str, message: str = "", detail: dict | None = None, *,
                 retryable: bool | None = None):
        self.kind = kind
        self.reason = reason
        self.message = REDACTOR.scrub(message or f"{kind}: {reason}")
        self.detail = _scrub_detail(detail or {})
        self.retryable = retryable
        super().__init__(self.message)

    def __repr__(self):
        return f"GuardError({self.kind!r}, {self.reason!r}, {self.message!r})"


def _scrub_detail(detail: dict) -> dict:
    out = {}
    for key, value in detail.items():
        if isinstance(value, str):
            value = REDACTOR.scrub(value)
        elif isinstance(value, (list, tuple)):
            value = [REDACTOR.scrub(v) if isinstance(v, str) else v for v in value]
        out[str(key)] = value
    return out


# ------------------------------------------------------------------------------ redaction --

# Every pattern runs in linear time on any input (no catastrophic backtracking): whitespace runs
# are bounded ({0,64}); a URL's user part and password exclude "/" (RFC 3986 userinfo can't hold
# one unencoded), so a scan from one "://" stops before the next and scans never overlap; and each
# value pattern ends in a class that nothing follows, so it can't backtrack, costs the length of
# what it masks, and masks a secret of any length whole (a bound there would show the tail of a
# longer secret). The shared vectors time each pattern on adversarial input and mask
# 100,000-character secrets.
_CREDENTIAL_URL = re.compile(r"(://[^:/@\s]*:)[^@\s/]*@")
_AUTH_HEADER = re.compile(r"(?i)\b((?:proxy-)?authorization[\"']?\s{0,64}[:=]\s{0,64}[\"']?)"
                          r"(?:(bearer|basic|token|digest)\s{1,64})?"
                          r"(?!\[(?:redacted|secret:)|(?:bearer|basic|token|digest)\s{1,64}\[(?:redacted|secret:))"
                          r"[^\s,;\"'}]+")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s{1,64}(?!\[(?:redacted|secret:))[A-Za-z0-9._~+/=:-]{6,}")
_SECRET_PARAM = re.compile(r"(?i)(?<!\[)\b((?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token|"
                           r"client[_-]?secret|token|secret|password|passwd|pwd|signature|sig|x-api-key)"
                           r"[\"']?\s{0,64}[=:]\s{0,64}[\"']?)(?!\[(?:redacted|secret:))[^&\s#\"',;}]+")
_QUOTED_PASSWORD = re.compile(r"(?i)(\"(?:password|passwd|secret|token|api_key|apikey)\"\s{0,64}:\s{0,64}\")[^\"]*(\")")

#: The shortest value :meth:`Redactor.add` registers; shorter values would scrub ordinary words.
MIN_REDACT = 6


class Redactor:
    """Scrubs registered secret values, and credential-shaped text, out of outgoing text.

    A registered value is replaced wherever it appears, together with its standard and URL-safe
    base64 forms (padded or not) and its URL-encoded forms, by ``[secret:NAME]``. Credential
    patterns are masked whether registered or not: ``Authorization: <scheme> <value>``, a bare
    ``Bearer <value>``, ``api_key=``/``token=``/``secret=``/``password=``/``signature=``
    parameters and ``scheme://user:password@``.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._forms: list[tuple[str, str]] = []   # (form, NAME), longest first
        self._names: dict[str, set] = {}

    def add(self, name: str, value: str) -> None:
        """Register ``value`` under ``name`` (values shorter than :data:`MIN_REDACT` are ignored)."""
        if not isinstance(value, str) or len(value) < MIN_REDACT:
            return
        raw = value.encode("utf-8")
        forms = {value, urllib.parse.quote(value, safe=""), urllib.parse.quote_plus(value, safe=""),
                 urllib.parse.quote(value)}
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            text = encode(raw).decode("ascii")
            forms.add(text)
            forms.add(text.rstrip("="))
        forms = {f for f in forms if len(f) >= MIN_REDACT}
        with self._lock:
            known = self._names.setdefault(name, set())
            new = forms - known
            known |= new
            self._forms.extend((f, name) for f in new)
            self._forms.sort(key=lambda item: -len(item[0]))

    def forget(self, name: str) -> None:
        with self._lock:
            self._names.pop(name, None)
            self._forms = [(f, n) for f, n in self._forms if n != name]

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._names)

    def longest(self) -> int:
        with self._lock:
            return len(self._forms[0][0]) if self._forms else 0

    def scrub(self, text, limit: int | None = None):
        """``text`` with every registered value and credential pattern masked, cut to ``limit``.

        Scrubbing happens before the cut, so a secret straddling the cut is never shown in part.
        Non-str values are returned unchanged.
        """
        if not isinstance(text, str):
            return text
        if limit is not None and len(text) > limit * 4:
            text = text[: limit * 4 + self.longest() + 1]  # bounded work; a secret near the window stays whole
        with self._lock:
            forms = list(self._forms)
        for form, name in forms:
            if form in text:
                text = text.replace(form, f"[secret:{name}]")
        text = _CREDENTIAL_URL.sub(r"\1***@", text)
        text = _AUTH_HEADER.sub(lambda m: m.group(1) + (m.group(2) + " " if m.group(2) else "") + "[redacted]", text)
        text = _BEARER.sub(lambda m: m.group(1) + " [redacted]", text)
        text = _QUOTED_PASSWORD.sub(r"\1[redacted]\2", text)
        text = _SECRET_PARAM.sub(lambda m: m.group(1) + "[redacted]", text)
        if limit is not None and len(text) > limit:
            text = text[: max(limit - 1, 0)] + "…"
        return text


#: The process-wide redactor every guard helper and both frameworks use.
REDACTOR = Redactor()


def redact(text, limit: int | None = None):
    """:meth:`Redactor.scrub` with the process redactor."""
    return REDACTOR.scrub(text, limit)


# -------------------------------------------------------------------------------- secrets --

_PLACEHOLDERS = re.compile(r"(?i)^(?:changeme|change[-_ ]?me|replace[-_ ]?me|your[-_ ].*|<.*>|\$\{.*\}|x+|todo|"
                           r"secret|password|token|test|example|placeholder|dummy|none|null|undefined|\.\.\.|\*+)$")


class Secret:
    """A secret loaded by name: from the environment variable ``NAME``, else the file named by
    ``NAME_FILE`` (one trailing newline removed). It never prints: ``repr``/``str`` show
    ``Secret(NAME)``; it can't be pickled; JSON encoders refuse it. Its value is registered with
    :data:`REDACTOR` as soon as it is known. ``reveal()`` returns the value or raises
    ``GuardError("secret", "missing" | "too_short" | "placeholder")``.
    """

    __slots__ = ("name", "required", "min_length", "_value", "_source", "_loaded", "_lock")

    def __init__(self, name: str, *, required: bool = True, min_length: int = 8):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            raise GuardError("secret", "name_invalid", f"a secret is named by an UPPER_CASE environment variable, "
                                                       f"not {name[:3] + '...' if isinstance(name, str) else name!r}")
        self.name = name
        self.required = bool(required)
        self.min_length = int(min_length)
        self._value = None
        self._source = None
        self._loaded = False
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        with self._lock:
            value, source = os.environ.get(self.name), "env"
            if not value:
                path = os.environ.get(self.name + "_FILE")
                value, source = None, None
                if path:
                    try:
                        with open(path, encoding="utf-8") as fh:
                            value = fh.read(64 * 1024)
                        if value.endswith("\n"):
                            value = value[:-1]
                        if value.endswith("\r"):
                            value = value[:-1]
                        source = "file"
                    except OSError:
                        value, source = None, "file_unreadable"
            self._value, self._source, self._loaded = (value or None), source, True
            if value and not _PLACEHOLDERS.match(value.strip()):  # a placeholder isn't a secret: don't scrub it
                REDACTOR.add(self.name, value)
                stripped = value.strip()
                if stripped != value:
                    REDACTOR.add(self.name, stripped)

    def reload(self) -> None:
        """Read the environment (and ``NAME_FILE``) again."""
        self._load()

    @property
    def source(self) -> str | None:
        """``"env"``, ``"file"``, ``"file_unreadable"`` or None (not found). Never the value."""
        return self._source

    @property
    def present(self) -> bool:
        return self._value is not None

    def problem(self) -> str | None:
        """Why the secret can't be used (``missing``, ``too_short``, ``placeholder``), or None."""
        value = self._value
        if value is None:
            return "missing"
        if len(value.strip()) < self.min_length:
            return "too_short"
        if _PLACEHOLDERS.match(value.strip()):
            return "placeholder"
        return None

    def reveal(self) -> str:
        """The value. Raises ``GuardError("secret", ...)`` when it is missing or unusable."""
        problem = self.problem()
        if problem == "missing":
            where = f"set {self.name} (or {self.name}_FILE, a file holding it)"
            raise GuardError("secret", "missing", f"the secret {self.name} is not set; {where}",
                             {"secret": self.name, "source": self._source})
        if problem == "too_short":
            raise GuardError("secret", "too_short", f"the secret {self.name} is shorter than {self.min_length} "
                                                    "characters", {"secret": self.name, "min_length": self.min_length})
        if problem == "placeholder":
            raise GuardError("secret", "placeholder", f"the secret {self.name} holds a placeholder value",
                             {"secret": self.name})
        return self._value

    def __repr__(self):
        return f"Secret({self.name})"

    __str__ = __repr__

    def __format__(self, spec):
        return repr(self)

    def __reduce__(self):
        raise TypeError(f"Secret({self.name}) can't be pickled")

    def __bool__(self):
        return self.present

    def __eq__(self, other):
        return isinstance(other, Secret) and other.name == self.name

    def __hash__(self):
        return hash(("Secret", self.name))


def _value_of(item) -> str:
    """A header or credential value: a Secret is revealed, anything else must be a str."""
    if isinstance(item, Secret):
        return item.reveal()
    if not isinstance(item, str):
        raise GuardError("policy", "header_invalid", "header values are str or a Secret")
    return item


# ----------------------------------------------------------------------- invisible text --

_INVISIBLE = re.compile("[\U000E0000-\U000E007F‪-‮⁦-⁩​‌‎‏⁠-⁤﻿"
                        "\x00-\x08\x0b-\x1f\x7f-\x9f]|‍")


def _emoji_like(char: str) -> bool:
    cp = ord(char)
    return (0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF or 0x2300 <= cp <= 0x23FF or 0x2B00 <= cp <= 0x2BFF
            or cp in (0xFE0F, 0x200D, 0x2640, 0x2642, 0x2695, 0x2696, 0x2708, 0x2764) or 0x1F3FB <= cp <= 0x1F3FF)


def strip_invisible(text):
    """``text`` without characters a reader can't see but a model reads.

    Removed: the Unicode tag block (U+E0000-E007F), bidi embeddings and overrides
    (U+202A-202E) and isolates (U+2066-2069), zero-width space/non-joiner and direction marks
    (U+200B, 200C, 200E, 200F), U+2060-2064, U+FEFF, and C0/C1 control characters except
    newline and tab. A zero-width joiner (U+200D) is kept only between emoji, where it builds
    one picture (a family, a rainbow flag). Non-str values are returned unchanged.
    """
    if not isinstance(text, str) or not text:
        return text
    if text.isascii() and text.isprintable():
        return text

    def keep_or_drop(match):
        char = match.group(0)
        if char == "\n" or char == "\t":
            return char
        if char == "‍":
            start, end = match.start(), match.end()
            before = text[start - 1] if start > 0 else ""
            after = text[end] if end < len(text) else ""
            if before and after and _emoji_like(before) and _emoji_like(after):
                return char
        return ""

    return _INVISIBLE.sub(keep_or_drop, text)


# -------------------------------------------------------------------------- addresses --

_METADATA = {ipaddress.ip_address(a) for a in (
    "169.254.169.254", "169.254.170.2", "169.254.169.253", "100.100.100.200", "168.63.129.16", "192.0.0.192",
    "fd00:ec2::254", "fd00:ec2::23")}
_V4_RESERVED = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "192.0.0.0/24", "192.0.2.0/24", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "240.0.0.0/4",
    "255.255.255.255/32")]
_V4_PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
_SIX_TO_FOUR = ipaddress.ip_network("2002::/16")
_V6_RESERVED = [ipaddress.ip_network(n) for n in ("::/128", "2001:db8::/32", "100::/64", "2001::/32", "2001:10::/28",
                                                   "2001:20::/28", "3fff::/20", "5f00::/16")]
_V6_PRIVATE = ipaddress.ip_network("fc00::/7")


def classify_ip(addr) -> str:
    """``"public"``, ``"loopback"``, ``"private"``, ``"link_local"``, ``"cgnat"``, ``"multicast"``,
    ``"reserved"`` or ``"metadata"`` for an address (str or ipaddress object).

    IPv4-mapped (``::ffff:a.b.c.d``), NAT64 (``64:ff9b::/96``) and 6to4 (``2002::/16``) forms are
    judged by the IPv4 address they carry. Cloud metadata addresses are ``"metadata"`` (refused
    even where private addresses are allowed). Anything unparseable is ``"reserved"``.
    """
    try:
        ip = addr if isinstance(addr, (ipaddress.IPv4Address, ipaddress.IPv6Address)) else ipaddress.ip_address(
            str(addr).strip("[]").split("%")[0])
    except ValueError:
        return "reserved"
    if ip in _METADATA:
        return "metadata"
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return classify_ip(ip.ipv4_mapped)
        for net in _NAT64:
            if ip in net:
                return classify_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip in _SIX_TO_FOUR:
            return classify_ip(ipaddress.IPv4Address((int(ip) >> 80) & 0xFFFFFFFF))
        if ip.is_loopback:
            return "loopback"
        if ip.is_multicast:
            return "multicast"
        if ip.is_link_local:
            return "link_local"
        if any(ip in net for net in _V6_RESERVED) or ip.is_unspecified or ip.is_reserved:
            return "reserved"
        if ip in _V6_PRIVATE or ip.is_site_local:
            return "private"
        return "public"
    if ip.is_loopback:
        return "loopback"
    if ip.is_multicast:
        return "multicast"
    if ip.is_link_local:
        return "link_local"
    if any(ip in net for net in _V4_RESERVED):
        return "reserved"
    if any(ip in net for net in _V4_PRIVATE):
        return "private"
    if ip in _CGNAT:
        return "cgnat"
    if ip.is_reserved or ip.is_unspecified:
        return "reserved"
    return "public"


#: Address classes ``allow_private=True`` permits. Metadata, multicast and reserved never are.
PRIVATE_CLASSES = ("loopback", "private", "link_local", "cgnat")


# ------------------------------------------------------------------------------ origins --

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_SHORTHAND = re.compile(r"(?i)^(?:0x[0-9a-f]*|[0-9]+)(?:\.(?:0x[0-9a-f]*|[0-9]+)){0,3}$")


def _ascii_host(host: str) -> str:
    """A lower-case ASCII host name (IDNA for non-ASCII), or raises GuardError host_invalid."""
    if not host:
        raise GuardError("net", "host_invalid", "the URL has no host")
    if not host.isascii():
        if any(c in host for c in "。．｡"):  # full-width dots that IDNA would map to "."
            raise GuardError("net", "host_invalid", "the host contains a full-width dot")
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise GuardError("net", "host_invalid", "the host name isn't valid") from None
    host = host.lower()
    if host.endswith("."):
        raise GuardError("net", "host_invalid", "the host ends with a dot")
    labels = host.split(".")
    if len(host) > 253 or not all(_LABEL.fullmatch(label) for label in labels):
        raise GuardError("net", "host_invalid", "the host name isn't valid")
    return host


def _ip_literal(host: str):
    """The address if ``host`` is a canonical IP literal (``[v6]`` or dotted IPv4), else None."""
    if host.startswith("[") and host.endswith("]"):
        try:
            return ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            raise GuardError("net", "host_invalid", "the IPv6 address isn't valid") from None
    if _SHORTHAND.match(host):
        try:
            ip = ipaddress.IPv4Address(host)
        except ValueError:
            ip = None
        if ip is None or str(ip) != host:
            raise GuardError("net", "ip_shorthand", "an IPv4 address in shorthand, decimal, octal or hex form is refused",
                             {"host": host})
        return ip
    return None


class Origin:
    """An origin a tool may reach: ``scheme://host[:port]``. ``host`` may be ``*.example.com``
    (one or more labels to the left; never a bare ``*``). ``allow_private`` permits loopback,
    private, link-local and CGNAT addresses for this origin (metadata never)."""

    __slots__ = ("scheme", "host", "port", "allow_private", "wildcard", "ip")

    def __init__(self, scheme: str, host: str, port: int | None = None, allow_private: bool = False):
        scheme = str(scheme).lower()
        if scheme not in ("http", "https"):
            raise GuardError("net", "origin_invalid", f"an origin is http or https, not {scheme!r}")
        self.scheme = scheme
        self.wildcard = host.startswith("*.")
        name = host[2:] if self.wildcard else host
        if "*" in name or not name:
            raise GuardError("net", "origin_invalid", f"{host!r}: a wildcard is one leading '*.' before at least two "
                                                      "labels (e.g. *.example.com)")
        self.ip = None
        if name.startswith("["):
            self.ip = _ip_literal(name)
            if self.ip is None:
                raise GuardError("net", "origin_invalid", f"{host!r}: an IPv6 literal is [address]")
            self.host = f"[{self.ip.compressed}]"
        else:
            self.host = _ascii_host(name)
            ip = None
            if _SHORTHAND.match(self.host):
                ip = _ip_literal(self.host)
            self.ip = ip
        if self.wildcard and (self.ip is not None or self.host.count(".") < 1):
            raise GuardError("net", "origin_invalid", f"{host!r}: a wildcard needs a domain of at least two labels")
        self.port = int(port) if port is not None else (443 if scheme == "https" else 80)
        if not 0 < self.port < 65536:
            raise GuardError("net", "origin_invalid", f"port {self.port} is out of range")
        self.allow_private = bool(allow_private)

    @classmethod
    def parse(cls, text: str, *, allow_private: bool = False) -> Origin:
        """``Origin.parse("https://api.example.com")`` (no path, query, fragment or user info)."""
        if not isinstance(text, str) or "://" not in text or any(c in text for c in "\\@ \t\r\n?#"):
            raise GuardError("net", "origin_invalid", f"{text!r} isn't an origin such as https://api.example.com")
        scheme, _, rest = text.partition("://")
        if "/" in rest.rstrip("/"):
            raise GuardError("net", "origin_invalid", f"{text!r}: an origin has no path")
        rest = rest.rstrip("/")
        port = None
        if rest.startswith("["):
            if "]" not in rest:
                raise GuardError("net", "origin_invalid", f"{text!r}: an IPv6 literal is missing its ]")
            host, _, tail = rest.partition("]")
            host += "]"
            if tail:
                if not tail.startswith(":") or not tail[1:].isdigit():
                    raise GuardError("net", "origin_invalid", f"{text!r}: bad port")
                port = int(tail[1:])
        elif ":" in rest:
            host, _, port_text = rest.rpartition(":")
            if not port_text.isdigit():
                raise GuardError("net", "origin_invalid", f"{text!r}: bad port")
            port = int(port_text)
        else:
            host = rest
        return cls(scheme, host, port, allow_private=allow_private)

    def matches(self, scheme: str, host: str, port: int) -> bool:
        if scheme != self.scheme or port != self.port:
            return False
        if self.wildcard:
            return host.endswith("." + self.host) and len(host) > len(self.host) + 1
        return host == self.host

    def text(self) -> str:
        default = 443 if self.scheme == "https" else 80
        host = ("*." if self.wildcard else "") + self.host
        return f"{self.scheme}://{host}" + ("" if self.port == default else f":{self.port}")

    def __repr__(self):
        return f"Origin({self.text()!r}{', allow_private=True' if self.allow_private else ''})"

    def __eq__(self, other):
        return isinstance(other, Origin) and (self.text(), self.allow_private) == (other.text(), other.allow_private)

    def __hash__(self):
        return hash((self.text(), self.allow_private))


class Policy:
    """What a server may reach: origins, file roots, programs, secrets, and how it is enforced.

    ``enforce`` is ``"strict"`` (the helpers refuse, and the tripwire watches everything else
    during a tool call) or ``"helpers"`` (the helpers refuse; other code is not watched).
    Environment variables can't loosen it; only code can (principle P1).
    """

    def __init__(self, *, net=(), roots=None, programs=None, secrets=None, enforce: str = "helpers"):
        if enforce not in ("strict", "helpers"):
            raise GuardError("policy", "enforce_invalid", "enforce is 'strict' or 'helpers'")
        self.net: tuple = tuple(net)
        self.roots: dict = dict(roots or {})
        self.programs: dict = dict(programs or {})
        self.secrets: dict = dict(secrets or {})
        self.enforce = enforce
        self._lock = threading.Lock()

    def add_origin(self, origin: Origin) -> None:
        with self._lock:
            if origin not in self.net:
                self.net = self.net + (origin,)

    def origin_for(self, scheme: str, host: str, port: int) -> Origin | None:
        for origin in self.net:
            if origin.matches(scheme, host, port):
                return origin
        return None

    def describe(self) -> dict:
        """The declaration as data (names and paths only, never a secret value), for manifests."""
        return {"enforce": self.enforce,
                "net": [{"origin": o.text(), "allow_private": o.allow_private} for o in self.net],
                "fs": [{"name": r.name, "path": r.display, "write": r.write} for r in self.roots.values()],
                "programs": sorted(self.programs),
                "secrets": [{"name": s.name, "required": s.required} for s in self.secrets.values()]}


def vet_url(policy: Policy, url: str):
    """Check ``url`` against ``policy``: ``(origin, host, port, target)`` or raises GuardError("net", ...).

    Refused: anything but http/https; user info; control characters, spaces and backslashes;
    a host that is empty, ends with a dot, or is an IPv4 address in shorthand, decimal, octal
    or hex form; an IP literal outside public space unless declared with ``allow_private``; a
    scheme, host or port no declared origin matches. The fragment is dropped.
    """
    if not isinstance(url, str) or not url:
        raise GuardError("net", "url_invalid", "the URL is empty")
    if "\\" in url:
        raise GuardError("net", "backslash", "the URL contains a backslash")
    if any(ord(c) < 0x21 or 0x7F <= ord(c) <= 0x9F for c in url):
        raise GuardError("net", "control_character", "the URL contains a control character or whitespace")
    scheme, sep, rest = url.partition(":")
    if not sep or not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*", scheme):
        raise GuardError("net", "url_invalid", "the URL has no scheme")
    scheme = scheme.lower()
    if scheme not in ("http", "https"):
        raise GuardError("net", "scheme_not_allowed", f"the scheme {scheme}: is refused (http and https only)")
    if not rest.startswith("//"):
        raise GuardError("net", "url_invalid", "the URL has no host")
    rest = rest[2:]
    cut = min([i for i in (rest.find("/"), rest.find("?"), rest.find("#")) if i != -1], default=len(rest))
    authority, remainder = rest[:cut], rest[cut:]
    if "@" in authority:
        raise GuardError("net", "userinfo", "user info in a URL is refused (credentials are injected by name)")
    if authority.startswith("["):
        close = authority.find("]")
        if close == -1:
            raise GuardError("net", "url_invalid", "an IPv6 literal is missing its ]")
        host_text, port_text = authority[:close + 1], authority[close + 1:]
        if port_text and not port_text.startswith(":"):
            raise GuardError("net", "url_invalid", "text after the IPv6 literal isn't a port")
        port_text = port_text[1:] if port_text else ""
    else:
        host_text, _, port_text = authority.partition(":")
    if port_text:
        if not port_text.isdigit() or not 0 < int(port_text) < 65536:
            raise GuardError("net", "url_invalid", "the port isn't a number from 1 to 65535")
        port = int(port_text)
    elif ":" in authority.rpartition("]")[2]:
        raise GuardError("net", "url_invalid", "the port is empty")
    else:
        port = 443 if scheme == "https" else 80
    if not host_text:
        raise GuardError("net", "host_invalid", "the URL has no host")
    if "*" in host_text:
        raise GuardError("net", "host_invalid", "a host can't contain *")
    ip = _ip_literal(host_text) if (host_text.startswith("[") or _SHORTHAND.match(host_text)) else None
    host = f"[{ip.compressed}]" if ip is not None and ip.version == 6 else (str(ip) if ip is not None else
                                                                           _ascii_host(host_text))
    path, _, fragment = remainder.partition("#")
    if not path.isascii():
        raise GuardError("net", "url_invalid", "the path or query has a non-ASCII character: percent-encode it "
                                               "(an upstream's path variables and params= are encoded for you)")
    if not path.startswith("/"):
        path = "/" + path
    origin = policy.origin_for(scheme, host, port)
    if ip is not None:
        kind = classify_ip(ip)
        if kind != "public" and not (origin is not None and origin.allow_private and kind in PRIVATE_CLASSES):
            raise GuardError("net", "address_refused", f"the address {host} is {kind.replace('_', '-')}, which a tool "
                                                       "may not reach", {"host": host, "class": kind})
    if origin is None:
        same_host = [o for o in policy.net if o.matches(o.scheme, host, o.port)]
        if same_host and not any(o.scheme == scheme for o in same_host):
            raise GuardError("net", "scheme_not_allowed", f"{scheme}://{host} is declared only as "
                                                          f"{same_host[0].scheme}", {"host": host})
        raise GuardError("net", "origin_not_allowed", f"{scheme}://{host}:{port} is not a declared origin",
                         {"origin": f"{scheme}://{host}:{port}", "declared": [o.text() for o in policy.net]})
    return origin, host, port, path


def _default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    out = []
    for info in infos:
        address = info[4][0]
        if address not in out:
            out.append(address)
    return out


def resolve_vetted(origin: Origin, host: str, port: int, resolver=None) -> list[str]:
    """The addresses to connect to for ``host``. Every answer must be allowed; one that isn't
    refuses the whole lookup (a rebinding name that answers public then private is refused)."""
    if origin.ip is not None or host.startswith("["):
        ip = origin.ip if origin.ip is not None else ipaddress.ip_address(host.strip("[]"))
        return [ip.compressed]
    try:
        with trusted():
            answers = list((resolver or _default_resolver)(host, port))
    except (OSError, UnicodeError) as exc:
        raise GuardError("net", "unreachable", f"{host} doesn't resolve: {exc}", {"host": host}, retryable=True) from None
    if not answers:
        raise GuardError("net", "unreachable", f"{host} has no addresses", {"host": host}, retryable=True)
    for answer in answers:
        kind = classify_ip(answer)
        if kind == "public" or (origin.allow_private and kind in PRIVATE_CLASSES):
            continue
        raise GuardError("net", "address_refused", f"{host} resolves to a {kind.replace('_', '-')} address, which a "
                                                   "tool may not reach", {"host": host, "class": kind})
    return [str(ipaddress.ip_address(a.split("%")[0])) for a in answers]


# --------------------------------------------------------------------------- deadlines --

_DEADLINE: contextvars.ContextVar = contextvars.ContextVar("guard_deadline", default=None)
_UPSTREAM_LOG: contextvars.ContextVar = contextvars.ContextVar("guard_upstream_log", default=None)


@contextlib.contextmanager
def deadline_scope(deadline: float | None):
    """Within this block, helpers stop at ``deadline`` (a ``time.monotonic()`` instant) at the latest."""
    current = _DEADLINE.get()
    if current is not None and (deadline is None or current < deadline):
        deadline = current
    token = _DEADLINE.set(deadline)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def remaining(default: float | None = None) -> float | None:
    """Seconds left before the current deadline (``default`` when there is none)."""
    deadline = _DEADLINE.get()
    if deadline is None:
        return default
    left = deadline - time.monotonic()
    if default is not None:
        left = min(left, default)
    return left


@contextlib.contextmanager
def upstream_log():
    """Collect ``{origin, method, status, ms}`` for every upstream request made inside the block."""
    entries: list = []
    token = _UPSTREAM_LOG.set(entries)
    try:
        yield entries
    finally:
        _UPSTREAM_LOG.reset(token)


def _budget(timeout: float) -> float:
    """The seconds this operation may take: its own timeout, cut to the call's deadline."""
    left = remaining(timeout)
    if left is None:
        left = timeout
    if left <= 0:
        raise GuardError("limit", "timeout", "the call's time ran out", retryable=True)
    return left


# --------------------------------------------------------------------------------- http --

_HOP = ("authorization", "proxy-authorization", "cookie")
_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


class _Headers:
    """Case-insensitive response headers: ``get``, ``[]``, ``items()``, ``get_all``."""

    def __init__(self, pairs):
        self._pairs = [(str(k), str(v)) for k, v in pairs]

    def get(self, name: str, default=None):
        name = name.lower()
        for key, value in self._pairs:
            if key.lower() == name:
                return value
        return default

    def get_all(self, name: str) -> list:
        name = name.lower()
        return [v for k, v in self._pairs if k.lower() == name]

    def __getitem__(self, name):
        value = self.get(name)
        if value is None:
            raise KeyError(name)
        return value

    def __contains__(self, name):
        return self.get(name) is not None

    def items(self):
        return list(self._pairs)

    def __repr__(self):
        return f"_Headers({self._pairs!r})"


class Response:
    """An HTTP response: ``status``, ``reason``, ``headers`` (case-insensitive), ``bytes``,
    ``text``, ``json()``, ``url`` (the final URL) and ``ok`` (2xx)."""

    def __init__(self, status: int, reason: str, headers, body: bytes, url: str):
        self.status = status
        self.reason = reason
        self.headers = headers if isinstance(headers, _Headers) else _Headers(headers)
        self.bytes = body
        self.url = url

    @property
    def content(self) -> bytes:
        return self.bytes

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    @property
    def text(self) -> str:
        kind = self.headers.get("content-type", "")
        match = re.search(r"charset=([\w.-]+)", kind, re.I)
        encoding = match.group(1) if match else "utf-8"
        try:
            return self.bytes.decode(encoding, "replace")
        except LookupError:
            return self.bytes.decode("utf-8", "replace")

    def json(self):
        try:
            return json.loads(self.bytes.decode("utf-8-sig") if self.bytes else "null")
        except (ValueError, RecursionError, UnicodeDecodeError):
            raise GuardError("net", "upstream_invalid", f"the response from {_origin_text(self.url)} isn't JSON",
                             {"status": self.status}) from None

    def __repr__(self):
        return f"<Response {self.status} {len(self.bytes)} bytes>"


def _origin_text(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, port, address, timeout):
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self):
        with trusted():
            self.sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, address, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self._address = address
        self._tls_host = host

    def connect(self):
        with trusted():
            sock = socket.create_connection((self._address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self._tls_host)
        except BaseException:
            sock.close()
            raise


class _Watchdog:
    """Closes a connection's socket at the deadline, so a server that trickles bytes (one a
    second) can't hold a call past it: every blocking read then fails at once."""

    def __init__(self, connection, seconds: float):
        self.fired = False
        self._connection = connection
        self._timer = threading.Timer(max(seconds, 0.0), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self):
        self.fired = True
        sock = getattr(self._connection, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def cancel(self):
        self._timer.cancel()


class HttpClient:
    """Outbound HTTP for one :class:`Policy`. See the module docstring for what it refuses.

    ``resolver(host, port) -> [address, ...]`` replaces DNS (tests). ``ca_file`` adds a CA
    bundle; verification can't be turned off.
    """

    def __init__(self, policy: Policy, *, resolver=None, ca_file: str | None = None):
        self.policy = policy
        self.resolver = resolver
        self._context = ssl.create_default_context(cafile=ca_file)
        self._context.check_hostname = True
        self._context.verify_mode = ssl.CERT_REQUIRED

    def request(self, method: str, url: str, *, params=None, headers=None, json=None, data=None,  # noqa: A002
                credentials: dict | None = None, timeout: float = 30.0, max_bytes: int = MiB,
                max_body: int = MiB, redirects: int = 0) -> Response:
        """Send one request (following up to ``redirects`` redirects) and return the Response.

        ``credentials`` are headers (str or :class:`Secret` values) that are sent only to the
        origin of ``url``: a redirect that changes scheme, host or port drops them, together
        with Authorization, Proxy-Authorization and Cookie. ``timeout`` is one budget for the
        whole exchange, cut to the call's deadline. More than ``max_bytes`` of response (raw or
        inflated) is ``GuardError("net", "response_too_large")``.
        """
        method = str(method).upper()
        if not re.fullmatch(r"[A-Z]{1,16}", method):
            raise GuardError("policy", "header_invalid", "the method isn't a token")
        start = time.monotonic()
        budget = _budget(timeout)
        stop = start + budget
        if params:
            query = urllib.parse.urlencode(params, doseq=True)
            url = url + ("&" if urllib.parse.urlsplit(url).query else ("" if url.endswith("?") else "?")) + query
        body = None
        base_headers = {}
        if json is not None and data is not None:
            raise GuardError("policy", "header_invalid", "give json= or data=, not both")
        if json is not None:
            import json as _json

            body = _json.dumps(json, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            base_headers["Content-Type"] = "application/json"
        elif data is not None:
            body = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if body is not None and len(body) > max_body:
            raise GuardError("limit", "input_too_large", f"the request body is {len(body)} bytes, over the "
                                                         f"{max_body}-byte cap", {"size": len(body), "limit": max_body})
        user_headers = dict(base_headers)
        for name, value in (headers or {}).items():
            user_headers[str(name)] = _value_of(value)
        secret_headers = {str(k): _value_of(v) for k, v in (credentials or {}).items()}
        for name, value in list(user_headers.items()) + list(secret_headers.items()):
            if not _HEADER_NAME.fullmatch(name) or any(c in value for c in "\r\n\x00"):
                raise GuardError("policy", "header_invalid", f"the header {name[:40]!r} has a forbidden character")
        origin, host, port, target = vet_url(self.policy, url)
        first = (origin.scheme, host, port)
        hops = 0
        current_url = url
        while True:
            same = (origin.scheme, host, port) == first
            send = dict(user_headers)
            if same:
                send.update(secret_headers)
            else:
                send = {k: v for k, v in send.items() if k.lower() not in _HOP}
            response = self._once(method, origin, host, port, target, send, body, stop, max_bytes, current_url)
            if response.status not in (301, 302, 303, 307, 308) or redirects <= 0:
                return response
            location = response.headers.get("location")
            if not location:
                return response
            hops += 1
            if hops > redirects:
                raise GuardError("net", "redirect_refused", f"more than {redirects} redirect(s)",
                                 {"status": response.status, "limit": redirects})
            next_url = urllib.parse.urljoin(current_url, location)
            try:
                next_origin, next_host, next_port, next_target = vet_url(self.policy, next_url)
            except GuardError as exc:
                raise GuardError("net", "redirect_refused", f"a redirect to {_origin_text(next_url)} is refused: "
                                                            f"{exc.message}", {"to": exc.reason}) from None
            if origin.scheme == "https" and next_origin.scheme == "http":
                raise GuardError("net", "redirect_refused", "a redirect from https to http is refused",
                                 {"to": "http_downgrade"})
            if response.status == 303 or (response.status in (301, 302) and method not in ("GET", "HEAD")):
                method, body = ("GET" if method != "HEAD" else "HEAD"), None
                user_headers = {k: v for k, v in user_headers.items() if k.lower() not in ("content-type",
                                                                                         "content-length")}
            origin, host, port, target, current_url = next_origin, next_host, next_port, next_target, next_url

    def _once(self, method, origin, host, port, target, headers, body, stop, max_bytes, url) -> Response:
        addresses = resolve_vetted(origin, host, port, self.resolver)
        tls_host = host.strip("[]")
        last_error = None
        started = time.monotonic()
        for address in addresses:
            left = stop - time.monotonic()
            if left <= 0:
                break
            if origin.scheme == "https":
                connection = _PinnedHTTPS(tls_host, port, address, left, self._context)
            else:
                connection = _PinnedHTTP(tls_host, port, address, left)
            watchdog = None
            try:
                send = dict(headers)
                if not any(k.lower() == "accept-encoding" for k in send):
                    send["Accept-Encoding"] = "gzip"
                send.setdefault("User-Agent", "guard/1")
                connection.connect()
                watchdog = _Watchdog(connection, stop - time.monotonic())
                connection.request(method, target, body=body, headers=send)
                raw = connection.getresponse()
                payload = _read_capped(raw, max_bytes, method)
                response = Response(raw.status, raw.reason, raw.getheaders(), payload, url)
                if watchdog.fired:
                    raise socket.timeout("deadline")
                _note(origin, method, response.status, started)
                return response
            except GuardError:
                raise
            except ssl.SSLCertVerificationError as exc:
                _note(origin, method, None, started)
                raise GuardError("net", "tls_failed", f"TLS verification failed for {host}: {exc.verify_message}",
                                 {"host": host}) from None
            except (OSError, http.client.HTTPException) as exc:
                timed_out = (watchdog is not None and watchdog.fired) or isinstance(exc, (socket.timeout,
                                                                                          TimeoutError))
                last_error = exc
                if timed_out:
                    _note(origin, method, None, started)
                    raise GuardError("net", "timeout", f"{origin.text()} didn't answer in time", {"host": host},
                                     retryable=True) from None
                continue  # the next address
            finally:
                if watchdog is not None:
                    watchdog.cancel()
                connection.close()
        _note(origin, method, None, started)
        if time.monotonic() >= stop:
            raise GuardError("net", "timeout", f"{origin.text()} didn't answer in time", {"host": host}, retryable=True)
        reason = type(last_error).__name__ if last_error else "no address"
        raise GuardError("net", "unreachable", f"can't reach {origin.text()} ({reason})", {"host": host},
                         retryable=True)


def _note(origin, method, status, started):
    log = _UPSTREAM_LOG.get()
    if log is not None and len(log) < 1000:
        log.append({"origin": origin.text(), "method": method, "status": status,
                    "ms": round((time.monotonic() - started) * 1000, 1)})


def _read_capped(raw, max_bytes: int, method: str) -> bytes:
    """The body, read in chunks against ``max_bytes`` and inflated (gzip/deflate) against it too."""
    if method == "HEAD":
        return b""
    length = raw.getheader("content-length")
    if length is not None and length.isdigit() and int(length) > max_bytes:
        raise GuardError("net", "response_too_large", f"the response is {length} bytes, over the {max_bytes}-byte cap",
                         {"limit": max_bytes})
    encoding = (raw.getheader("content-encoding") or "").strip().lower()
    inflater = None
    if encoding in ("gzip", "x-gzip"):
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        inflater = "deflate"
    parts: list[bytes] = []
    total = raw_total = 0
    read = getattr(raw, "read1", None) or raw.read
    while True:
        chunk = read(65536)
        if not chunk:
            break
        raw_total += len(chunk)
        if raw_total > max_bytes:
            raise GuardError("net", "response_too_large", f"the response is over the {max_bytes}-byte cap",
                             {"limit": max_bytes})
        if inflater == "deflate":
            inflater = zlib.decompressobj(zlib.MAX_WBITS if (chunk[0] & 0x0F) == 8 and len(chunk) > 1 and
                                          ((chunk[0] << 8) | chunk[1]) % 31 == 0 else -zlib.MAX_WBITS)
        if inflater is not None:
            data = chunk
            while data:
                try:
                    out = inflater.decompress(data, max_bytes - total + 1)
                except zlib.error:
                    raise GuardError("net", "upstream_invalid", "the response's compression is corrupt") from None
                total += len(out)
                parts.append(out)
                if total > max_bytes:
                    raise GuardError("net", "response_too_large", f"the inflated response is over the {max_bytes}-byte "
                                                                  "cap", {"limit": max_bytes})
                data = inflater.unconsumed_tail
        else:
            total += len(chunk)
            parts.append(chunk)
    if inflater is not None and not isinstance(inflater, str):
        tail = inflater.flush()
        total += len(tail)
        if total > max_bytes:
            raise GuardError("net", "response_too_large", f"the inflated response is over the {max_bytes}-byte cap",
                             {"limit": max_bytes})
        parts.append(tail)
    return b"".join(parts)


_TEMPLATE_VAR = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _segment(name: str, value) -> str:
    """One path variable as ONE percent-encoded segment: '/', '..', '@', '?' can't change the route."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise GuardError("policy", "path_invalid", f"path variable {name} must be a str or a number")
    text = str(value)
    if text == "" or any(ord(c) < 0x20 or ord(c) == 0x7F for c in text):
        raise GuardError("policy", "path_invalid", f"path variable {name} is empty or holds a control character")
    if text in (".", ".."):
        return text.replace(".", "%2E")
    return urllib.parse.quote(text, safe="")


class Upstream:
    """An API a tool calls: one base URL (its origin is declared), credentials injected by name.

    ``get/post/put/patch/delete(path_template, *, params=, json=, data=, headers=, **path_vars)``:
    each path variable is percent-encoded as ONE segment, so ``"../x"``, ``"a/b"`` and
    ``"@host"`` can't change the route. A 2xx response is returned; any other status raises
    ``GuardError("net", "upstream_status", {status, retry_after})`` unless ``check=False``,
    and a redirect that isn't followed raises ``GuardError("net", "redirect_refused")``.
    """

    def __init__(self, policy: Policy, name: str, base_url: str, *, bearer: Secret | None = None,
                 headers: dict | None = None, basic: tuple | None = None, timeout: float = 30.0,
                 max_response_bytes: int = MiB, max_request_bytes: int = MiB, redirects: int = 0,
                 allow_private: bool = False, allow_http: bool = False, ca_file: str | None = None, resolver=None):
        parts = urllib.parse.urlsplit(base_url) if isinstance(base_url, str) else None
        if parts is None or parts.scheme.lower() not in ("http", "https") or not parts.netloc or parts.query \
                or parts.fragment or "@" in parts.netloc:
            raise GuardError("net", "origin_invalid", f"{name}: base_url is an http(s) URL with no query, fragment or "
                                                      "user info, e.g. https://api.example.com/v1")
        if parts.scheme.lower() == "http" and not allow_http:
            raise GuardError("net", "scheme_not_allowed", f"{name}: {base_url} is plain http; pass allow_http=True "
                                                          "to allow it (credentials would travel unencrypted)")
        self.origin = Origin.parse(f"{parts.scheme}://{parts.netloc}", allow_private=allow_private)
        if self.origin.ip is not None and classify_ip(self.origin.ip) != "public" and not allow_private:
            raise GuardError("net", "address_refused", f"{name}: {self.origin.host} isn't a public address; pass "
                                                       "allow_private=True for a local service")
        policy.add_origin(self.origin)
        self.policy = policy
        self.name = name
        self.base_path = parts.path.rstrip("/")
        self.timeout = float(timeout)
        self.max_response_bytes = int(max_response_bytes)
        self.max_request_bytes = int(max_request_bytes)
        self.redirects = int(redirects)
        self.allow_private, self.allow_http = bool(allow_private), bool(allow_http)
        self.ca_file = ca_file
        self._credentials = {}
        if bearer is not None:
            if not isinstance(bearer, Secret):
                raise GuardError("secret", "not_a_secret", f"{name}: bearer= takes a Secret (app.secret(\"NAME\"))")
            self._credentials["Authorization"] = bearer
        if basic is not None:
            user, password = basic
            if not isinstance(password, Secret):
                raise GuardError("secret", "not_a_secret", f"{name}: basic=(user, Secret)")
            self._credentials["Authorization"] = ("basic", user, password)
        self._headers = {}
        for key, value in (headers or {}).items():
            if isinstance(value, Secret):
                self._credentials[str(key)] = value
            elif isinstance(value, str):
                self._headers[str(key)] = value
            else:
                raise GuardError("policy", "header_invalid", f"{name}: header values are str or Secret")
        self.client = HttpClient(policy, resolver=resolver, ca_file=ca_file)

    @property
    def base_url(self) -> str:
        return self.origin.text() + self.base_path

    def secrets(self) -> list:
        out = []
        for value in self._credentials.values():
            if isinstance(value, Secret):
                out.append(value)
            elif isinstance(value, tuple):
                out += [v for v in value[1:] if isinstance(v, Secret)]
        return out

    def _credential_headers(self) -> dict:
        out = {}
        for key, value in self._credentials.items():
            if isinstance(value, tuple):
                user = _value_of(value[1])
                token = base64.b64encode(f"{user}:{value[2].reveal()}".encode()).decode("ascii")
                REDACTOR.add(value[2].name, token)
                out[key] = "Basic " + token
            elif key.lower() == "authorization":
                out[key] = "Bearer " + value.reveal()
            else:
                out[key] = value.reveal()
        return out

    def url(self, path_template: str, **path_vars) -> str:
        if not isinstance(path_template, str) or not path_template.startswith("/") or path_template.startswith("//") \
                or any(c in path_template for c in "?#\\") or "://" in path_template:
            raise GuardError("policy", "path_invalid", f"{self.name}: a path template starts with one / and has no "
                                                       "query, fragment or scheme (pass params= for the query)")
        names = _TEMPLATE_VAR.findall(path_template)
        missing = [n for n in names if n not in path_vars]
        extra = [n for n in path_vars if n not in names]
        if missing or extra:
            raise GuardError("policy", "path_invalid", f"{self.name}: path variables missing {missing} or unknown "
                                                       f"{extra} for {path_template}")
        if _TEMPLATE_VAR.sub("", path_template).count("{") or _TEMPLATE_VAR.sub("", path_template).count("}"):
            raise GuardError("policy", "path_invalid", f"{self.name}: a stray brace in {path_template}")
        path = _TEMPLATE_VAR.sub(lambda m: _segment(m.group(1), path_vars[m.group(1)]), path_template)
        return self.origin.text() + self.base_path + path

    def request(self, method: str, path_template: str, *, params=None, json=None, data=None, headers=None,  # noqa: A002
                timeout: float | None = None, check: bool = True, **path_vars) -> Response:
        url = self.url(path_template, **path_vars)
        response = self.client.request(method, url, params=params, headers={**self._headers, **(headers or {})},
                                       json=json, data=data, credentials=self._credential_headers(),
                                       timeout=self.timeout if timeout is None else min(timeout, self.timeout),
                                       max_bytes=self.max_response_bytes, max_body=self.max_request_bytes,
                                       redirects=self.redirects)
        if not check:
            return response
        if response.status in (301, 302, 303, 307, 308):
            raise GuardError("net", "redirect_refused", f"{self.name} answered with a redirect ({response.status}); "
                                                        "redirects aren't followed unless the upstream sets redirects=N",
                             {"status": response.status})
        if not response.ok:
            retry = response.headers.get("retry-after")
            retry_after = int(retry) if retry and retry.isdigit() else None
            raise GuardError("net", "upstream_status", f"{self.name} answered {response.status} {response.reason}".strip(),
                             {"status": response.status, "retry_after": retry_after, "upstream": self.name},
                             retryable=response.status == 429 or response.status >= 500)
        return response

    def get(self, path_template: str, **kw) -> Response:
        return self.request("GET", path_template, **kw)

    def head(self, path_template: str, **kw) -> Response:
        return self.request("HEAD", path_template, **kw)

    def post(self, path_template: str, **kw) -> Response:
        return self.request("POST", path_template, **kw)

    def put(self, path_template: str, **kw) -> Response:
        return self.request("PUT", path_template, **kw)

    def patch(self, path_template: str, **kw) -> Response:
        return self.request("PATCH", path_template, **kw)

    def delete(self, path_template: str, **kw) -> Response:
        return self.request("DELETE", path_template, **kw)

    def replace(self, base_url: str, **changes) -> Upstream:
        """A copy pointing elsewhere (tests: a fake upstream on 127.0.0.1). The framework decides
        when this is allowed; the core only builds it."""
        options = {"bearer": None, "headers": None, "timeout": self.timeout, "max_response_bytes":
                   self.max_response_bytes, "max_request_bytes": self.max_request_bytes, "redirects": self.redirects,
                   "allow_private": self.allow_private, "allow_http": self.allow_http, "ca_file": self.ca_file}
        options.update(changes)
        copy = Upstream(self.policy, self.name, base_url, **options)
        copy._credentials = dict(self._credentials)
        copy._headers = dict(self._headers)
        return copy

    def __repr__(self):
        return f"<Upstream {self.name} {self.base_url}>"


# ---------------------------------------------------------------------------------- files --

_RESERVED_NAMES = {"con", "prn", "aux", "nul", "conin$", "conout$", *(f"com{i}" for i in "0123456789"),
                   *(f"lpt{i}" for i in "0123456789"), "com¹", "com²", "com³", "lpt¹", "lpt²",
                   "lpt³"}
_MAX_NAME = 255
_MAX_PATH = 4096


def check_name(name) -> list[str]:
    """The components of a relative file name, or raises ``GuardError("fs", "path_refused", {why})``."""
    def refuse(why, message):
        raise GuardError("fs", "path_refused", message, {"why": why})

    if not isinstance(name, str):
        refuse("type", "a file name is a str")
    if name == "":
        refuse("empty", "the file name is empty")
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in name):
        refuse("control", "the file name contains a control character")
    if "\\" in name:
        refuse("backslash", "the file name contains a backslash")
    if name.startswith("/"):
        refuse("absolute", "the file name is absolute; give a name relative to the root")
    if ":" in name:
        refuse("colon", "the file name contains ':' (a drive, stream or URL)")
    if len(name.encode("utf-8")) > _MAX_PATH:
        refuse("too_long", "the file name is too long")
    parts = name.split("/")
    for part in parts:
        if part == "":
            refuse("empty_component", "the file name has an empty component (// or a trailing /)")
        if part == "..":
            refuse("dotdot", "the file name contains '..'")
        if part == ".":
            refuse("dot", "the file name contains '.' as a component")
        if part.startswith("~"):
            refuse("tilde", "a component starts with '~'")
        if len(part.encode("utf-8")) > _MAX_NAME:
            refuse("too_long", "a component is longer than 255 bytes")
        if part.endswith((".", " ")):
            refuse("trailing_dot_or_space", "a component ends with a dot or a space")
        if part.split(".")[0].rstrip(" ").lower() in _RESERVED_NAMES:
            refuse("reserved_name", f"{part!r} is a reserved device name on Windows")
    return parts


_POSIX_WALK = os.name == "posix" and os.open in getattr(os, "supports_dir_fd", set()) and hasattr(os, "O_NOFOLLOW")
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)


class Root:
    """A directory a tool may use, by name. ``write=False`` (the default) refuses every write.

    Names are relative (``"notes/today.md"``). On POSIX each component is opened with
    ``O_NOFOLLOW`` relative to the one before (``dir_fd``), so a symlink swapped in between a
    check and the open can't redirect it; only regular files are read or written (a FIFO is
    opened non-blocking and refused), on the root's own device. ``symlinks=True`` follows links
    whose every hop stays inside the root. On Windows the checks are lexical, plus a containment
    check of the real path before and after the open and a refusal of reparse points: best
    effort, documented as such.
    """

    def __init__(self, name: str, path, *, write: bool = False, max_bytes: int = MiB, symlinks: bool = False,
                 create: bool = False):
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
            raise GuardError("fs", "root_invalid", f"a root's name is lowercase letters, digits and _, not {name!r}")
        self.name = name
        self.display = str(path)
        expanded = os.path.expanduser(os.fspath(path))
        if not os.path.isabs(expanded):
            expanded = os.path.abspath(expanded)
        if create and not os.path.exists(expanded):
            os.makedirs(expanded, mode=0o700, exist_ok=True)
        self.path = os.path.realpath(expanded)
        self.write = bool(write)
        self.max_bytes = int(max_bytes)
        self.symlinks = bool(symlinks)

    def __repr__(self):
        return f"<Root {self.name} {self.path}{' (write)' if self.write else ''}>"

    def _problem(self) -> str | None:
        if not os.path.isdir(self.path):
            return "missing"
        return None

    # -- walking --------------------------------------------------------------------------------

    def _root_fd(self) -> int:
        try:
            return os.open(self.path, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)
        except FileNotFoundError:
            raise GuardError("fs", "not_found", f"the root {self.name} ({self.display}) doesn't exist",
                             {"root": self.name}) from None
        except OSError as exc:
            raise GuardError("fs", "path_refused", f"the root {self.name} can't be opened: {exc.strerror}",
                             {"root": self.name, "why": "root"}) from None

    def _walk(self, name: str, *, final: str, flags: int = os.O_RDONLY, mode: int = 0o666, parents: bool = False):
        """Open ``name`` under the root: ``(fd, stat)``. ``final`` is "file", "dir" or "any"."""
        parts = [] if name == "" and final == "dir" else check_name(name)
        if not _POSIX_WALK:
            return self._walk_lexical(parts, final=final, flags=flags, mode=mode, parents=parents)
        hops = 0
        while True:
            dirfd = self._root_fd()
            try:
                root_dev = os.fstat(dirfd).st_dev
                for index, part in enumerate(parts):
                    last = index == len(parts) - 1
                    if not last or final == "dir":
                        try:
                            fd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dirfd)
                        except FileNotFoundError:
                            if parents and (not last or final == "dir"):
                                os.mkdir(part, 0o777, dir_fd=dirfd)
                                fd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dirfd)
                            else:
                                raise GuardError("fs", "not_found", f"{name} doesn't exist in {self.name}",
                                                 {"root": self.name}) from None
                        except OSError as exc:
                            link = self._link_target(part, dirfd, exc)
                            if link is not None:
                                parts = self._follow(parts, index, link)
                                hops += 1
                                if hops > 40:
                                    raise GuardError("fs", "symlink", "too many symbolic links", {"root": self.name})
                                break  # restart the walk from the root
                            raise
                    else:
                        try:
                            fd = os.open(part, flags | _O_NOFOLLOW | _O_CLOEXEC | _O_NONBLOCK, mode, dir_fd=dirfd)
                        except FileNotFoundError:
                            raise GuardError("fs", "not_found", f"{name} doesn't exist in {self.name}",
                                             {"root": self.name}) from None
                        except IsADirectoryError:
                            raise GuardError("fs", "special_file", f"{name} is a directory, not a file",
                                             {"root": self.name}) from None
                        except OSError as exc:
                            link = self._link_target(part, dirfd, exc)
                            if link is not None:
                                parts = self._follow(parts, index, link)
                                hops += 1
                                if hops > 40:
                                    raise GuardError("fs", "symlink", "too many symbolic links", {"root": self.name})
                                break
                            raise
                    info = os.fstat(fd)
                    os.close(dirfd)
                    dirfd = fd
                    if info.st_dev != root_dev:
                        raise GuardError("fs", "special_file", f"{name} is on another device (a mount inside the "
                                                               "root)", {"root": self.name})
                    if not last or final == "dir":
                        if not stat.S_ISDIR(info.st_mode):
                            raise GuardError("fs", "special_file", f"{'/'.join(parts[:index + 1])} isn't a directory",
                                             {"root": self.name})
                else:
                    info = os.fstat(dirfd)
                    if final == "file" and not stat.S_ISREG(info.st_mode):
                        raise GuardError("fs", "special_file", f"{name or '.'} isn't a regular file",
                                         {"root": self.name})
                    if final == "dir" and not stat.S_ISDIR(info.st_mode):
                        raise GuardError("fs", "special_file", f"{name} isn't a directory", {"root": self.name})
                    if final == "file" and _O_NONBLOCK:
                        try:
                            import fcntl

                            current = fcntl.fcntl(dirfd, fcntl.F_GETFL)
                            fcntl.fcntl(dirfd, fcntl.F_SETFL, current & ~_O_NONBLOCK)
                        except (ImportError, OSError):
                            pass
                    fd, dirfd = dirfd, -1
                    return fd, info
            except BaseException:
                if dirfd >= 0:
                    try:
                        os.close(dirfd)
                    except OSError:
                        pass
                raise
            finally:
                pass

    def _link_target(self, part: str, dirfd: int, exc: OSError):
        """The link text if ``part`` is a symlink (and symlinks are followed), else refuse or None."""
        try:
            info = os.stat(part, dir_fd=dirfd, follow_symlinks=False)
        except OSError:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise GuardError("fs", "symlink", f"{part} is a symbolic link", {"root": self.name}) from None
            raise GuardError("fs", "path_refused", f"{part}: {exc.strerror}", {"root": self.name, "why": "os"}) from None
        if stat.S_ISLNK(info.st_mode):
            if not self.symlinks:
                raise GuardError("fs", "symlink", f"{part} is a symbolic link; links are refused unless the root is "
                                                  "declared with symlinks=True", {"root": self.name})
            return os.readlink(part, dir_fd=dirfd)
        if exc.errno in (errno.ENOTDIR,):
            raise GuardError("fs", "special_file", f"{part} isn't a directory", {"root": self.name}) from None
        if exc.errno in (errno.ENXIO, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)):
            raise GuardError("fs", "special_file", f"{part} isn't a regular file", {"root": self.name}) from None
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise GuardError("fs", "path_refused", f"{part}: permission denied", {"root": self.name,
                                                                                  "why": "permission"}) from None
        raise GuardError("fs", "path_refused", f"{part}: {exc.strerror}", {"root": self.name, "why": "os"}) from None

    def _follow(self, parts: list, index: int, link: str) -> list:
        """The components after replacing ``parts[index]`` by the link's target; it must stay inside."""
        if os.path.isabs(link):
            target = os.path.normpath(link)
            if target != self.path and not target.startswith(self.path.rstrip(os.sep) + os.sep):
                raise GuardError("fs", "symlink", "a symbolic link points outside the root", {"root": self.name})
            relative = os.path.relpath(target, self.path)
            base = [] if relative == "." else relative.split(os.sep)
        else:
            joined = os.path.normpath(os.path.join(*(parts[:index] or ["."]), link))
            if joined == ".." or joined.startswith(".." + os.sep) or os.path.isabs(joined):
                raise GuardError("fs", "symlink", "a symbolic link points outside the root", {"root": self.name})
            base = [] if joined == "." else joined.split(os.sep)
        rest = base + parts[index + 1:]
        if not rest:
            return rest
        return check_name("/".join(rest))

    def _walk_lexical(self, parts, *, final, flags, mode, parents):
        """Windows (and any system without dir_fd): lexical checks plus real-path containment
        before and after the open, and no reparse points. Best effort: a race remains."""
        full = os.path.join(self.path, *parts)

        def inside(path):
            real = os.path.realpath(path)
            return real == self.path or real.startswith(self.path.rstrip(os.sep) + os.sep)

        current = self.path
        for part in parts:
            current = os.path.join(current, part)
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                if parents and current != full:
                    os.mkdir(current)
                    continue
                if flags & os.O_CREAT and current == full:
                    break
                raise GuardError("fs", "not_found", f"{'/'.join(parts)} doesn't exist in {self.name}",
                                 {"root": self.name}) from None
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                if not self.symlinks or not inside(current):
                    raise GuardError("fs", "symlink", f"{part} is a link or reparse point", {"root": self.name})
        if not inside(full):
            raise GuardError("fs", "symlink", "the path leaves the root", {"root": self.name})
        try:
            fd = os.open(full, flags | _O_BINARY | _O_CLOEXEC, mode)
        except FileNotFoundError:
            raise GuardError("fs", "not_found", f"{'/'.join(parts)} doesn't exist in {self.name}",
                             {"root": self.name}) from None
        except (IsADirectoryError, PermissionError) as exc:
            raise GuardError("fs", "special_file", f"{'/'.join(parts)}: {exc.strerror}", {"root": self.name}) from None
        info = os.fstat(fd)
        if not inside(full):
            os.close(fd)
            raise GuardError("fs", "symlink", "the path left the root during the open", {"root": self.name})
        if (final == "file" and not stat.S_ISREG(info.st_mode)) or (final == "dir" and not stat.S_ISDIR(info.st_mode)):
            os.close(fd)
            raise GuardError("fs", "special_file", f"{'/'.join(parts) or '.'} isn't a {final}", {"root": self.name})
        return fd, info

    # -- reading and writing ----------------------------------------------------------------------

    def read_bytes(self, name: str, *, max_bytes: int | None = None) -> bytes:
        """The file's bytes; more than ``max_bytes`` (default the root's) is ``GuardError("fs", "too_large")``."""
        cap = self.max_bytes if max_bytes is None else int(max_bytes)
        with trusted():
            fd, info = self._walk(name, final="file")
            try:
                if info.st_size > cap:
                    raise GuardError("fs", "too_large", f"{name} is {info.st_size} bytes, over the {cap}-byte cap",
                                     {"size": info.st_size, "limit": cap})
                chunks, total = [], 0
                while True:
                    chunk = os.read(fd, min(65536, cap + 1 - total))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > cap:
                        raise GuardError("fs", "too_large", f"{name} grew past the {cap}-byte cap", {"limit": cap})
                    chunks.append(chunk)
                return b"".join(chunks)
            finally:
                os.close(fd)

    def read_text(self, name: str, *, encoding: str = "utf-8", errors: str = "replace",
                  max_bytes: int | None = None) -> str:
        return self.read_bytes(name, max_bytes=max_bytes).decode(encoding, errors)

    def exists(self, name: str) -> bool:
        """Whether ``name`` is a regular file or directory under the root (a refused name still raises)."""
        try:
            fd, _ = self._walk(name, final="any")
        except GuardError as exc:
            if exc.reason in ("not_found",):
                return False
            raise
        os.close(fd)
        return True

    def list(self, name: str = "") -> list[dict]:  # noqa: A003 - the documented name
        """The entries of a directory: ``[{name, type: file|dir|link|other, size}]``, sorted."""
        with trusted():
            fd, _ = self._walk(name, final="dir") if name else (self._root_fd(), None)
            try:
                entries = []
                if _POSIX_WALK and os.scandir in getattr(os, "supports_fd", set()):
                    iterator = os.scandir(fd)
                else:
                    iterator = os.scandir(os.path.join(self.path, *(check_name(name) if name else [])))
                with iterator as it:
                    for entry in it:
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        kind = ("link" if stat.S_ISLNK(info.st_mode) else "dir" if stat.S_ISDIR(info.st_mode)
                                else "file" if stat.S_ISREG(info.st_mode) else "other")
                        entries.append({"name": entry.name, "type": kind, "size": info.st_size if kind == "file"
                                        else None})
                return sorted(entries, key=lambda e: e["name"])
            finally:
                os.close(fd)

    def _require_write(self, name: str) -> None:
        if not self.write:
            raise GuardError("fs", "read_only", f"the root {self.name} is read-only; declare it with write=True to "
                                                f"write {name}", {"root": self.name})

    def write_bytes(self, name: str, data: bytes, *, parents: bool = False) -> int:
        """Write ``data`` to ``name`` (atomically: a temporary file in the same directory, renamed)."""
        self._require_write(name)
        data = bytes(data)
        if len(data) > self.max_bytes:
            raise GuardError("fs", "too_large", f"{len(data)} bytes is over the {self.max_bytes}-byte cap",
                             {"size": len(data), "limit": self.max_bytes})
        parts = check_name(name)
        directory = "/".join(parts[:-1])
        with trusted():
            if _POSIX_WALK:
                dirfd, _ = self._walk(directory, final="dir", parents=parents) if directory else (self._root_fd(),
                                                                                                   None)
                temp = f".{parts[-1]}.{os.getpid()}.{threading.get_ident()}.tmp"
                try:
                    try:
                        existing = os.stat(parts[-1], dir_fd=dirfd, follow_symlinks=False)
                        if not stat.S_ISREG(existing.st_mode):
                            raise GuardError("fs", "symlink" if stat.S_ISLNK(existing.st_mode) else "special_file",
                                             f"{name} exists and isn't a regular file", {"root": self.name})
                    except FileNotFoundError:
                        pass
                    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o644,
                                 dir_fd=dirfd)
                    try:
                        view = memoryview(data)
                        while view:
                            view = view[os.write(fd, view):]
                    finally:
                        os.close(fd)
                    os.rename(temp, parts[-1], src_dir_fd=dirfd, dst_dir_fd=dirfd)
                except BaseException:
                    try:
                        os.unlink(temp, dir_fd=dirfd)
                    except OSError:
                        pass
                    raise
                finally:
                    os.close(dirfd)
            else:
                fd, _ = self._walk(name, final="file", flags=os.O_WRONLY | os.O_CREAT | os.O_TRUNC, parents=parents)
                try:
                    view = memoryview(data)
                    while view:
                        view = view[os.write(fd, view):]
                finally:
                    os.close(fd)
        return len(data)

    def write_text(self, name: str, text: str, *, encoding: str = "utf-8", parents: bool = False) -> int:
        return self.write_bytes(name, text.encode(encoding), parents=parents)

    def open(self, name: str, mode: str = "rb"):  # noqa: A003 - the documented name
        """A file object for ``name`` (``"rb"`` or ``"r"``; a write root also ``"wb"``/``"w"``/``"ab"``)."""
        if mode not in ("rb", "r", "wb", "w", "ab", "a"):
            raise GuardError("fs", "path_refused", f"mode {mode!r} isn't supported", {"why": "mode"})
        if mode[0] in "wa":
            self._require_write(name)
            flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode[0] == "a" else os.O_TRUNC)
        else:
            flags = os.O_RDONLY
        with trusted():
            fd, info = self._walk(name, final="file", flags=flags)
        if mode[0] == "r" and info.st_size > self.max_bytes:
            os.close(fd)
            raise GuardError("fs", "too_large", f"{name} is over the {self.max_bytes}-byte cap",
                             {"size": info.st_size, "limit": self.max_bytes})
        return os.fdopen(fd, mode, **({"encoding": "utf-8"} if "b" not in mode else {}))

    def resolve(self, name: str) -> str:
        """The checked absolute path of ``name``, for handing to a library that wants a path.

        The check (no ``..``, no link, a regular file or directory inside the root) is only
        valid at the moment of the call: the library opens the path again later, so prefer
        :meth:`read_bytes`, :meth:`open` and friends, which use the checked descriptor itself.
        """
        with trusted():
            fd, _ = self._walk(name, final="any")
        os.close(fd)
        return os.path.join(self.path, *check_name(name))


# ------------------------------------------------------------------------------- programs --


class Completed:
    """A finished program: ``returncode``, ``stdout`` and ``stderr`` (text, UTF-8 with replacement)."""

    __slots__ = ("returncode", "stdout", "stderr", "argv")

    def __init__(self, returncode: int, stdout: str, stderr: str, argv: list):
        self.returncode, self.stdout, self.stderr, self.argv = returncode, stdout, stderr, argv

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def __repr__(self):
        return f"<Completed {self.argv[0] if self.argv else '?'} exit {self.returncode}>"


_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "SYSTEMDRIVE",
             "COMSPEC", "PATHEXT", "WINDIR", "USERPROFILE")


class Program:
    """A declared executable, pinned to the absolute path found at declaration."""

    def __init__(self, policy: Policy, name: str, path: str | None = None):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}", name):
            raise GuardError("proc", "not_declared", f"a program is declared by its name (e.g. \"git\"), not {name!r}")
        self.name = name
        if path is None:
            found = shutil.which(name)
            self.path = os.path.realpath(found) if found else None
        else:
            if not os.path.isabs(path):
                raise GuardError("proc", "not_declared", f"{name}: path= must be absolute")
            self.path = os.path.realpath(path)
        self.policy = policy
        policy.programs[name] = self

    def problem(self) -> str | None:
        if self.path is None or not os.path.isfile(self.path):
            return "not_found"
        if not os.access(self.path, os.X_OK):
            return "not_executable"
        return None

    def run(self, *args: str, timeout: float = 30.0, max_output: int = MiB, cwd: Root | None = None, input=None,  # noqa: A002
            env: dict | None = None) -> Completed:
        """Run the program with ``args`` (each a str; never through a shell)."""
        return run_program(self.policy, [self.name, *args], timeout=timeout, max_output=max_output, cwd=cwd,
                           input=input, env=env)

    def __repr__(self):
        return f"<Program {self.name} {self.path}>"


def after_options(prefix: list, values: list) -> list:
    """``prefix + ["--"] + values``: user values after ``--`` can't be read as options."""
    for value in values:
        if not isinstance(value, str) or "\x00" in value:
            raise GuardError("proc", "argument_invalid", "arguments are str without NUL")
    return [*prefix, "--", *values]


def refuse_options(values: list) -> list:
    """``values`` unchanged, or ``GuardError("proc", "argument_invalid")`` if one begins with ``-``."""
    for value in values:
        if not isinstance(value, str) or "\x00" in value:
            raise GuardError("proc", "argument_invalid", "arguments are str without NUL")
        if value.startswith("-"):
            raise GuardError("proc", "argument_invalid", f"the value {value[:20]!r} begins with '-' and would be read "
                                                         "as an option; pass it after '--' (after_options)")
    return list(values)


def run_program(policy: Policy, argv, *, timeout: float = 30.0, max_output: int = MiB, cwd: Root | None = None,
                input=None, env: dict | None = None) -> Completed:  # noqa: A002
    """Run a declared program. ``argv`` is a list (a str is refused: there is no shell); ``argv[0]``
    is a declared program's name, replaced by its pinned absolute path. The environment is
    rebuilt (PATH, HOME, LANG, TMPDIR and the like, plus ``env``); stdin is closed unless
    ``input`` is given; the process runs in its own group and the group is killed on timeout
    or when the output passes ``max_output`` bytes."""
    if isinstance(argv, (str, bytes)):
        raise GuardError("proc", "shell_string", "a command is a list of arguments, never a string (there is no shell)")
    if not isinstance(argv, (list, tuple)) or not argv:
        raise GuardError("proc", "argument_invalid", "argv is a non-empty list")
    if not all(isinstance(a, str) for a in argv) or any("\x00" in a for a in argv):
        raise GuardError("proc", "argument_invalid", "arguments are str without NUL")
    program = policy.programs.get(argv[0])
    if program is None:
        raise GuardError("proc", "not_declared", f"{argv[0]!r} isn't a declared program",
                         {"program": os.path.basename(argv[0]), "declared": sorted(policy.programs)})
    problem = program.problem()
    if problem:
        raise GuardError("proc", "not_found", f"the program {program.name} isn't installed or executable",
                         {"program": program.name})
    full = [program.path, *argv[1:]]
    environ = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    for key, value in (env or {}).items():
        if not isinstance(key, str) or not isinstance(value, str) or "\x00" in key + value or "=" in key:
            raise GuardError("proc", "argument_invalid", "env= maps str names to str values")
        environ[key] = value
    budget = _budget(timeout)
    stdin_data = input.encode("utf-8") if isinstance(input, str) else input
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    with trusted():
        try:
            process = subprocess.Popen(full, shell=False, cwd=cwd.path if isinstance(cwd, Root) else None, env=environ,
                                       stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, **kwargs)
        except OSError as exc:
            raise GuardError("proc", "not_found", f"{program.name} couldn't start: {exc.strerror}",
                             {"program": program.name}) from None
    over = threading.Event()
    buffers = {"out": [], "err": []}
    totals = [0]
    lock = threading.Lock()

    def pump(stream, key):
        try:
            while True:
                chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
                if not chunk:
                    return
                with lock:
                    totals[0] += len(chunk)
                    if totals[0] > max_output:
                        over.set()
                        return
                    buffers[key].append(chunk)
        except (OSError, ValueError):
            return

    readers = [threading.Thread(target=pump, args=(process.stdout, "out"), daemon=True),
               threading.Thread(target=pump, args=(process.stderr, "err"), daemon=True)]
    for reader in readers:
        reader.start()
    if stdin_data is not None:
        def feed():
            try:
                process.stdin.write(stdin_data)
            except OSError:
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass
        threading.Thread(target=feed, daemon=True).start()
    stop = time.monotonic() + budget
    timed_out = False
    while process.poll() is None:
        if over.is_set():
            break
        if time.monotonic() >= stop:
            timed_out = True
            break
        time.sleep(0.01)
    if process.poll() is None:
        _kill_group(process)
    process.wait()
    for reader in readers:
        reader.join(1.0)
    if over.is_set():
        raise GuardError("proc", "output_too_large", f"{program.name} wrote more than {max_output} bytes",
                         {"program": program.name, "limit": max_output})
    if timed_out:
        raise GuardError("proc", "timeout", f"{program.name} ran past its {budget:.1f} s limit",
                         {"program": program.name}, retryable=True)
    out = b"".join(buffers["out"]).decode("utf-8", "replace")
    err = b"".join(buffers["err"]).decode("utf-8", "replace")
    return Completed(process.returncode, out, err, [program.name, *argv[1:]])


def _kill_group(process) -> None:
    try:
        if os.name == "nt":
            with trusted():
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, timeout=10)
        else:
            import signal

            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass


# ------------------------------------------------------------------------------- sqlite --


def sqlite_readonly(root: Root, name: str):
    """A read-only SQLite connection to ``name`` under ``root``: ``mode=ro``, ``query_only``, and a
    progress handler that stops a query at the call's deadline. The SQL text is the
    developer's; pass values as parameters (the lint flags SQL built from strings)."""
    import sqlite3

    path = root.resolve(name)
    uri = "file:" + urllib.parse.quote(path) + "?mode=ro"
    with trusted():
        connection = sqlite3.connect(uri, uri=True, check_same_thread=False)
    connection.execute("PRAGMA query_only = ON")
    deadline = _DEADLINE.get()
    if deadline is not None:
        connection.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
    return connection


# ------------------------------------------------------------------------------- digest --


def _nfc(value):
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, dict):
        return {_nfc(k): _nfc(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [_nfc(v) for v in value]
    return value


def canonical_json(value) -> bytes:
    """Sorted keys, ``(",", ":")`` separators, UTF-8, strings NFC, ``None`` values omitted."""
    return json.dumps(_nfc(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha(value) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


_TOOL_KEYS = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")
_RESOURCE_KEYS = ("uri", "uriTemplate", "name", "title", "description", "mimeType")
_PROMPT_KEYS = ("name", "title", "description", "arguments")


def definitions_digest(definitions: dict) -> dict:
    """The "agent-defs-v1" digest of a server's definitions (contract 10.7).

    ``definitions`` is ``{"tools": [...], "resources": [...], "prompts": [...], "instructions":
    str | None}`` in MCP's 2025-06-18 shape. Returns ``{"algorithm", "sha256", "tools": {name:
    hex}, "resources": {uri: hex}, "prompts": {name: hex}}``.
    """
    def pick(item, keys):
        return {k: item[k] for k in keys if item.get(k) is not None}

    tools = sorted((pick(t, _TOOL_KEYS) for t in definitions.get("tools") or []), key=lambda t: t["name"])
    resources = sorted((pick(r, _RESOURCE_KEYS) for r in definitions.get("resources") or []),
                       key=lambda r: r.get("uri") or r.get("uriTemplate"))
    prompts = sorted((pick(p, _PROMPT_KEYS) for p in definitions.get("prompts") or []), key=lambda p: p["name"])
    document = {"algorithm": "agent-defs-v1", "tools": tools, "resources": resources, "prompts": prompts}
    if definitions.get("instructions") is not None:
        document["instructions"] = definitions["instructions"]
    return {"algorithm": "agent-defs-v1", "sha256": _sha(document),
            "tools": {t["name"]: _sha(t) for t in tools},
            "resources": {(r.get("uri") or r.get("uriTemplate")): _sha(r) for r in resources},
            "prompts": {p["name"]: _sha(p) for p in prompts}}


# -------------------------------------------------------------------------------- audit --

_SURFACES = ("mcp-stdio", "mcp-http", "cli", "http")
_OUTCOMES = ("ok", "error", "refused", "cancelled", "timeout")
_TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_AUDIT_KEYS = {"audit", "id", "ts", "server", "surface", "client", "principal", "tool", "resource", "prompt",
               "arguments_sha256", "argument_keys", "destructive", "dry_run", "outcome", "code", "capability",
               "duration_ms", "output_bytes", "upstream", "arguments"}


def audit_record(*, server: dict, surface: str, principal: str, target: tuple, arguments: dict | None,
                 destructive: bool, dry_run: bool, outcome: str, duration_ms: float, output_bytes: int,
                 code: str | None = None, capability: str | None = None, client: dict | None = None,
                 upstream: list | None = None, record_values: bool = False, record_id: str | None = None) -> dict:
    """One audit record (contract 10.6). ``target`` is ``("tool" | "resource" | "prompt", name)``.

    Arguments are recorded as a sha256 of their canonical JSON and the list of their keys;
    their values only when ``record_values`` (each redacted and cut to 500 characters). Never
    a result body, never a secret value.
    """
    arguments = arguments or {}
    try:
        digest = hashlib.sha256(canonical_json(arguments)).hexdigest()
    except (TypeError, ValueError):
        digest = hashlib.sha256(repr(sorted(arguments)).encode()).hexdigest()
    now = time.time()
    record = {"audit": 1, "id": record_id or os.urandom(8).hex(),
              "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z",
              "server": {"name": str(server.get("name")), "version": str(server.get("version"))},
              "surface": surface}
    if client:
        record["client"] = {"name": str(client.get("name", ""))[:100], "version": str(client.get("version", ""))[:50]}
    record["principal"] = str(principal)
    record[target[0]] = REDACTOR.scrub(str(target[1]), 500)
    record.update({"arguments_sha256": digest, "argument_keys": sorted(str(k) for k in arguments)[:100],
                   "destructive": bool(destructive), "dry_run": bool(dry_run), "outcome": outcome})
    if code:
        record["code"] = code
    if capability:
        record["capability"] = capability
    record["duration_ms"] = round(float(duration_ms), 1)
    record["output_bytes"] = int(output_bytes)
    if upstream:
        record["upstream"] = [{"origin": u.get("origin"), "method": u.get("method"), "status": u.get("status"),
                               "ms": u.get("ms")} for u in upstream[:100]]
    if record_values:
        record["arguments"] = {str(k): REDACTOR.scrub(v if isinstance(v, str) else json.dumps(v, default=str), 500)
                               for k, v in arguments.items()}
    return record


def validate_audit(record) -> list[str]:
    """Problems with an audit record against contract 10.6 (empty list: valid)."""
    problems = []
    if not isinstance(record, dict):
        return ["not an object"]
    if record.get("audit") != 1:
        problems.append("audit must be 1")
    for key in record:
        if key not in _AUDIT_KEYS:
            problems.append(f"unknown key {key}")
    for key, kind in (("id", str), ("ts", str), ("server", dict), ("surface", str), ("principal", str),
                      ("arguments_sha256", str), ("argument_keys", list), ("destructive", bool), ("dry_run", bool),
                      ("outcome", str), ("duration_ms", (int, float)), ("output_bytes", int)):
        value = record.get(key)
        if not isinstance(value, kind) or (kind is not bool and isinstance(value, bool)):
            problems.append(f"{key} missing or not {getattr(kind, '__name__', 'a number')}")
    if isinstance(record.get("ts"), str) and not _TS.fullmatch(record["ts"]):
        problems.append("ts is not RFC 3339 UTC")
    if record.get("surface") not in _SURFACES:
        problems.append("unknown surface")
    if record.get("outcome") not in _OUTCOMES:
        problems.append("unknown outcome")
    if sum(k in record for k in ("tool", "resource", "prompt")) != 1:
        problems.append("exactly one of tool, resource, prompt")
    if isinstance(record.get("arguments_sha256"), str) and not re.fullmatch(r"[0-9a-f]{64}", record["arguments_sha256"]):
        problems.append("arguments_sha256 is not 64 hex digits")
    if "capability" in record and record["capability"] not in KINDS:
        problems.append("unknown capability")
    server = record.get("server")
    if isinstance(server, dict) and not (isinstance(server.get("name"), str) and isinstance(server.get("version"), str)):
        problems.append("server needs name and version")
    return problems


# ------------------------------------------------------------------------------ tripwire --

_SCOPE: contextvars.ContextVar = contextvars.ContextVar("guard_scope", default=None)
_TRUSTED: contextvars.ContextVar = contextvars.ContextVar("guard_trusted", default=False)
_INSTALLED = {"hook": False, "getter": None}
_TRIP_LOCK = threading.Lock()


class _Scope:
    __slots__ = ("policy", "resolved", "violation")

    def __init__(self, policy):
        self.policy = policy
        self.resolved: set = set()
        self.violation: GuardError | None = None


@contextlib.contextmanager
def scope(policy: Policy | None = None):
    """Mark the block as "inside a tool call": the tripwire (when installed and the policy is
    strict) watches it. Threads started inside don't inherit it unless started through
    ``contextvars.copy_context().run``."""
    state = _Scope(policy)
    token = _SCOPE.set(state)
    try:
        yield state
    finally:
        _SCOPE.reset(token)


@contextlib.contextmanager
def trusted():
    """Mark the block as "inside a guard helper", which has already vetted what it does."""
    token = _TRUSTED.set(True)
    try:
        yield
    finally:
        _TRUSTED.reset(token)


_WRITE_EVENTS = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.truncate",
                 "os.symlink", "os.link", "shutil.rmtree", "shutil.move", "shutil.copyfile", "shutil.copymode",
                 "shutil.copystat", "shutil.copytree", "os.utime", "os.chflags", "os.lchflags", "os.setxattr",
                 "os.removexattr"}
_PROC_EVENTS = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "pty.spawn", "os.fork",
                "os.forkpty", "os.startfile", "os.popen"}


def _trip(state: _Scope, event: str, message: str, detail: dict) -> None:
    error = GuardError("policy", "tripwire", f"strict mode refused {event}: {message} (the tripwire is not a sandbox; "
                                             "declare the capability, or use the guard helper)", {"event": event, **detail})
    if state.violation is None:
        state.violation = error
    raise error


def _under_write_root(policy: Policy, path) -> bool:
    if isinstance(path, int):
        return True  # an already-open descriptor: the open was judged
    try:
        text = os.fsdecode(path)
    except (TypeError, ValueError):
        return False
    real = os.path.realpath(os.path.abspath(text))
    if "__pycache__" in (os.path.basename(real), os.path.basename(os.path.dirname(real))):
        return True  # an import inside the call writing its bytecode cache
    allowed = [r.path for r in policy.roots.values() if r.write]
    allowed.append(os.path.realpath(tempfile.gettempdir()))
    return any(real == base or real.startswith(base.rstrip(os.sep) + os.sep) for base in allowed)


def _check_address(state: _Scope, event: str, address) -> None:
    policy = state.policy
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        path = os.fsdecode(address)
        if any(os.path.realpath(path).startswith(r.path.rstrip(os.sep) + os.sep) for r in policy.roots.values()):
            return
        _trip(state, event, "a unix socket outside every declared root", {"address": "unix"})
    if not isinstance(address, tuple) or not address:
        return
    host = str(address[0]).split("%")[0]
    try:
        ipaddress.ip_address(host)
    except ValueError:
        _trip(state, event, "a connection by name (resolve first)", {"address": host})
    kind = classify_ip(host)
    port = address[1] if len(address) > 1 else None
    for origin in policy.net:
        if origin.port != port:
            continue
        if origin.ip is not None and ipaddress.ip_address(host) == ipaddress.ip_address(str(origin.ip)):
            if kind == "public" or (origin.allow_private and kind in PRIVATE_CLASSES):
                return
        if (host, port) in state.resolved and (kind == "public" or (origin.allow_private and kind in PRIVATE_CLASSES)):
            return
    _trip(state, event, f"a connection to an undeclared address ({kind})", {"address": host, "class": kind})


def _hook(event: str, args) -> None:
    state = _SCOPE.get()
    if state is None or _TRUSTED.get():
        return
    policy = state.policy
    if policy is None or policy.enforce != "strict":
        return
    # Anything the hook itself does (the first tempfile.gettempdir() creates a probe file, under a
    # lock that isn't reentrant) must not come back into the hook: that would deadlock.
    token = _TRUSTED.set(True)
    try:
        _judge(state, policy, event, args)
    finally:
        _TRUSTED.reset(token)


def _judge(state: _Scope, policy: Policy, event: str, args) -> None:
    if event in ("socket.getaddrinfo",):
        host, port = args[0], args[1]
        host = host.decode("idna") if isinstance(host, bytes) else host
        if host is None:
            return
        if isinstance(port, bytes):
            port = port.decode("ascii", "replace")
        port = int(port) if isinstance(port, (int, str)) and str(port).isdigit() else _SERVICES.get(port, port)
        try:
            literal = ipaddress.ip_address(str(host))
        except ValueError:
            literal = None
        matched = [o for o in policy.net if (o.port == port or port is None) and
                   (o.matches(o.scheme, _safe_host(host), o.port) or (literal is not None and o.ip == literal))]
        if not matched:
            _trip(state, event, f"a lookup of an undeclared host {host}:{port}", {"host": str(host)})
        _TRUSTED_LOOKUP.set((str(host), port, matched))
        return
    if event == "socket.gethostbyname":
        _trip(state, event, "gethostbyname (use getaddrinfo through a declared origin)", {"host": str(args[0])})
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        address = args[1] if len(args) > 1 else None
        _check_address(state, event, address)
        return
    if event in _PROC_EVENTS:
        executable = args[0] if args else None
        declared = {p.path for p in policy.programs.values() if p.path}
        if event == "subprocess.Popen" and executable is not None:
            exe = os.fsdecode(executable) if isinstance(executable, (str, bytes, os.PathLike)) else None
            if exe and os.path.isabs(exe) and os.path.realpath(exe) in declared:
                return
        _trip(state, event, "running a program that isn't declared through the guard",
              {"program": os.path.basename(os.fsdecode(executable)) if isinstance(executable, (str, bytes))
               else "?"})
    if event == "open":
        path, mode = args[0], args[1] if len(args) > 1 else "r"
        flags = args[2] if len(args) > 2 else 0
        writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            mode is None and isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
                                                                 | os.O_APPEND))
        if writing and not _under_write_root(policy, path):
            _trip(state, event, "a file write outside the declared write roots", {"path": _short(path)})
        return
    if event in _WRITE_EVENTS:
        paths = [a for a in args[:2] if isinstance(a, (str, bytes, os.PathLike))]
        for path in paths:
            if not _under_write_root(policy, path):
                _trip(state, event, "a file change outside the declared write roots", {"path": _short(path)})
        return
    if event == "ctypes.dlopen":
        _trip(state, event, "loading a native library inside a tool call", {})


_TRUSTED_LOOKUP: contextvars.ContextVar = contextvars.ContextVar("guard_lookup", default=None)
_SERVICES = {"http": 80, "https": 443}


def _safe_host(host) -> str:
    try:
        return _ascii_host(str(host))
    except GuardError:
        return str(host).lower()


def _short(path) -> str:
    try:
        return os.path.basename(os.fsdecode(path))[:80]
    except (TypeError, ValueError):
        return "?"


def install_tripwire() -> bool:
    """Install the strict-mode audit hook (once per process; it can't be removed). Returns True
    when it is installed. Outside a :func:`scope` it costs one ContextVar read per event."""
    with _TRIP_LOCK:
        if _INSTALLED["hook"]:
            return True
        _patch_getaddrinfo()
        sys.addaudithook(_hook)
        _INSTALLED["hook"] = True
        return True


def tripwire_installed() -> bool:
    return bool(_INSTALLED["hook"])


def _patch_getaddrinfo() -> None:
    """Wrap socket.getaddrinfo so the addresses a declared name resolved to are remembered for
    the call (the audit event fires before resolution and can't see the answers)."""
    original = socket.getaddrinfo
    if getattr(original, "_guard_wrapped", False):
        return

    def getaddrinfo(host, port, *args, **kwargs):
        infos = original(host, port, *args, **kwargs)
        state = _SCOPE.get()
        if state is not None and not _TRUSTED.get():
            lookup = _TRUSTED_LOOKUP.get()
            if lookup is not None:
                _, wanted_port, matched = lookup
                for info in infos:
                    address = str(info[4][0]).split("%")[0]
                    kind = classify_ip(address)
                    if kind == "public" or any(o.allow_private and kind in PRIVATE_CLASSES for o in matched):
                        state.resolved.add((address, info[4][1]))
                    else:
                        _trip(state, "socket.getaddrinfo", f"{host} resolves to a {kind} address",
                              {"host": str(host), "class": kind})
                _TRUSTED_LOOKUP.set(None)
        return infos

    getaddrinfo._guard_wrapped = True
    socket.getaddrinfo = getaddrinfo
