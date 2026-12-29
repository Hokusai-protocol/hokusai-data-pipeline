"""Replace obvious secrets in a private repository's text before a model reads it (HOK-3550).

High-confidence shapes only: tokens with a known prefix, private key blocks, passwords inside
connection strings, and literal values given to a name like ``api_key`` or ``PASSWORD``. It
cannot find every secret, so nothing may promise that it does.

Only private repositories' text goes through here. Public text is already public, and the
threshold and every published score were measured without this.
"""

from __future__ import annotations

import re

HIDDEN = "[secret]"

_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,30}PRIVATE KEY(?: BLOCK)?-----"
    r"(?:(?!-----BEGIN)[\s\S]){0,20000}?-----END [A-Z0-9 ]{0,30}PRIVATE KEY(?: BLOCK)?-----"
)
# A block whose end is outside the diff: its header and the base64 lines after it.
_KEY_START = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,30}PRIVATE KEY(?: BLOCK)?-----"
    r"(?:(?:\\n|\r?\n)[+\- ]?[ \t]{0,40}[A-Za-z0-9+/=]{16,})*"
)
_TOKEN = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}|glpat-[\w-]{20,}"
    r"|sk-(?:ant|proj|svcacct|or)-[\w-]{20,}|sk-[A-Za-z0-9]{32,}"
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9+/=]{20,}"
    r"|xox[abeoprs]-[A-Za-z0-9-]{10,}|xapp-[A-Za-z0-9-]{20,}"
    r"|AIza[\w-]{35}|ya29\.[\w-]{20,}"
    r"|npm_[A-Za-z0-9]{36}|pypi-[\w-]{50,}|hf_[A-Za-z0-9]{30,}"
    r"|SG\.[\w-]{16,}\.[\w-]{16,}"
    r"|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]{10,}"
    r")(?![A-Za-z0-9])"
)
_URL_PASSWORD = re.compile(
    r"(\b[a-z][a-z0-9+.-]{1,20}://[^\s:/@\"'`]{0,100}:)([^\s/@\"'`]{1,200})(?=@)", re.I
)

_NAME = (
    r"(?<![\w-])[\w-]{0,60}?(?:(?P<password>passw(?:or)?d|passphrase)"
    r"|secret|api[_-]?key|access[_-]?key|private[_-]?key|token|credential)[\w-]{0,30}"
)
_QUOTED = re.compile(
    _NAME
    + r"[\"'`]?\s{0,4}(?::=|=>|[:=])\s{0,4}(?P<quote>[\"'`])(?P<value>[^\s\"'`]{6,500})(?P=quote)",
    re.I,
)
# NAME=value and name: value to the end of the line, as in .env and YAML files.
_BARE = re.compile(
    _NAME + r"(?:=|:[ \t]{1,4})(?P<value>[^\s\"'`(){}\[\],;<>$]{8,500})(?=[ \t]*\r?$)", re.I | re.M
)
_REFERENCE = re.compile(
    r"\$|\{\{|<|%\(|^(?:process|os|env|secrets|vars|var|config)\.|\[secret\]", re.I
)


# Public by design: contract addresses, AWS resource names, links and paths.
_PUBLIC = re.compile(r"0x[0-9a-f]{40}$|arn:|https?://|[./]", re.I)


def _is_secret(value: str, *, password: bool) -> bool:
    """Leave names and references: ``"access_token"``, ``${TOKEN}``, ``process.env.KEY``."""
    if _REFERENCE.search(value) or _PUBLIC.match(value):
        return False
    mixed = any(c.isdigit() for c in value) and any(c.isalpha() for c in value)
    return mixed and len(value) >= (6 if password else 12)


def _value(match: re.Match[str]) -> str:
    whole = match[0]
    if not _is_secret(match["value"], password=match["password"] is not None):
        return whole
    start, end = (at - match.start() for at in match.span("value"))
    return whole[:start] + HIDDEN + whole[end:]


def hide_secrets(text: str) -> str:
    """Return ``text`` with every secret of a known shape replaced by ``[secret]``."""
    text = _KEY_BLOCK.sub(HIDDEN, text)
    text = _KEY_START.sub(HIDDEN, text)
    text = _TOKEN.sub(HIDDEN, text)
    text = _URL_PASSWORD.sub(lambda m: m[0] if _REFERENCE.search(m[2]) else m[1] + HIDDEN, text)
    return _BARE.sub(_value, _QUOTED.sub(_value, text))
