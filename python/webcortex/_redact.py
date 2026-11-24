"""Credential patterns masked in text the framework writes to logs and errors.

``scrub(text)`` masks, wherever they appear in a message or a traceback:

* the password of ``scheme://user:password@host``;
* the value of an ``Authorization`` (or ``Proxy-Authorization``) header, with
  or without its scheme, and a bare ``Bearer <value>`` / ``Basic <value>``;
* the value of ``api_key=``, ``token=``, ``secret=``, ``password=``,
  ``signature=`` and similar parameters, in a query string or a message.

It is a pattern match, so it catches credentials in the shapes libraries put
them in, not every secret: a value with none of those shapes around it is not
recognised. Every quantifier is bounded, so a long hostile message costs
linear time.
"""

from __future__ import annotations

import re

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


def scrub(text: str) -> str:
    """``text`` with the credential shapes above masked as ``[redacted]``."""
    if not isinstance(text, str) or not text:
        return text
    text = _CREDENTIALS.sub(r"\1" + MASK + "@", text)
    text = _AUTH_HEADER.sub(lambda m: m.group(1) + (m.group(2) + " " if m.group(2) else "") + MASK, text)
    text = _BEARER.sub(lambda m: m.group(1) + " " + MASK, text)
    return _SECRET_PARAM.sub(lambda m: m.group(1) + MASK, text)
