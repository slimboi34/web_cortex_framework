"""Credential patterns masked in text the framework writes to logs and errors.

``scrub(text)`` masks, wherever they appear in a message or a traceback:

* the password of ``scheme://user:password@host``;
* the value of an ``Authorization`` (or ``Proxy-Authorization``) header, with
  or without its scheme, and a bare ``Bearer <value>`` / ``Basic <value>``;
* the value of ``api_key=``, ``token=``, ``secret=``, ``password=``,
  ``signature=`` and similar parameters, in a query string or a message.

First, every value registered with the guard's process redactor (each
``app.secret(...)`` and the upstream credentials built from one, with their
base64 and URL-encoded forms) becomes ``[secret:NAME]``. Then the patterns: a
pattern match catches credentials in the shapes libraries put them in, not
every secret. Every quantifier is bounded, so a long hostile message costs
linear time (the shared core's own patterns are not yet: see
SHARED_CHANGE_REQUESTS, so they are not run here).
"""

from __future__ import annotations

import re

from .guard._core import REDACTOR

MASK = "[redacted]"

_CREDENTIALS = re.compile(r"(://[^:/@\s]{0,256}:)[^@\s]{1,1024}@")
#: ``Authorization: Bearer <value>`` (any scheme, or none).
_AUTH_HEADER = re.compile(
    r"(?i)\b((?:proxy-)?authorization[\"']?\s{0,8}[:=]\s{0,8}[\"']?)"
    r"(?!(?:(?:bearer|basic|token|digest)\s{1,8})?\[redacted\])(?:(bearer|basic|token|digest)\s{1,8})?"
    r"[^\s,;\"'}]{1,4096}")
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s{1,8}(?!\[redacted\])[A-Za-z0-9._~+/=:-]{6,4096}")
#: ``api_key=...``, ``token=...`` and the like.
_SECRET_PARAM = re.compile(
    r"(?i)\b((?:api[_-]?key|apikey|access[_-]?token|auth[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"token|secret|password|passwd|pwd|signature|sig|x-api-key)[\"']?\s{0,8}[=:]\s{0,8}[\"']?)"
    r"(?!\[redacted\])[^&\s#\"',;}]{1,4096}")


def registered(text: str) -> str:
    """``text`` with every value registered with the process redactor as ``[secret:NAME]``."""
    if not isinstance(text, str) or not text:
        return text
    with REDACTOR._lock:  # a snapshot: adds from other threads land in a new list
        forms = list(REDACTOR._forms)
    for form, name in forms:
        if form in text:
            text = text.replace(form, f"[secret:{name}]")
    return text


def scrub(text: str) -> str:
    """``text`` with registered secret values and the credential shapes above masked."""
    if not isinstance(text, str) or not text:
        return text
    text = registered(text)
    text = _CREDENTIALS.sub(r"\1" + MASK + "@", text)
    text = _AUTH_HEADER.sub(lambda m: m.group(1) + (m.group(2) + " " if m.group(2) else "") + MASK, text)
    text = _BEARER.sub(lambda m: m.group(1) + " " + MASK, text)
    return _SECRET_PARAM.sub(lambda m: m.group(1) + MASK, text)
