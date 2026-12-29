"""Remove credentials and email addresses from PR text before it is stored (HOK-3646).

``jev_state.redact`` removes what would let a model look a PR up. This removes
what must not be kept at all. It runs only on text that contributing repos let
us store, never on the text that is scored, so a score does not depend on it.

It prefers removing too much. A long random-looking string is dropped even when
it is only a hash, because nothing about a change's risk rests on its value.
Pattern matching cannot find every secret, and the consent text says so.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

VERSION = "secret-scrub/1.0.0"
SECRET = "[secret]"  # noqa: S105 - the replacement text
EMAIL = "[email]"

# The end marker may be missing: a diff can show only the first lines of a key.
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"
    r"(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|(?:\s*[+\- ]?[A-Za-z0-9+/=:,\- ]+$)*)",
    re.DOTALL | re.MULTILINE,
)
_KNOWN = re.compile(
    r"""(?x)
      \b(?:AKIA|ASIA|AGPA|AIDA|AROA)[A-Z0-9]{16}\b            # AWS key ids
    | \bgh[pousr]_[A-Za-z0-9]{20,}                            # GitHub tokens
    | \bgithub_pat_[A-Za-z0-9_]{20,}
    | \bglpat-[A-Za-z0-9_-]{16,}                              # GitLab
    | \bxox[abeoprs]-[A-Za-z0-9-]{10,}                        # Slack
    | \bhooks\.slack\.com/services/[A-Za-z0-9/]+
    | \b(?:sk|pk|rk)[_-](?:live|test|ant|proj)[_-][A-Za-z0-9_-]{10,}  # Stripe, Anthropic, OpenAI
    | \bsk-[A-Za-z0-9_-]{20,}
    | \bwhsec_[A-Za-z0-9+/=]{16,}
    | \bAIza[A-Za-z0-9_-]{30,}                                # Google
    | \bya29\.[A-Za-z0-9_-]{20,}
    | \bnpm_[A-Za-z0-9]{30,}
    | \bpypi-[A-Za-z0-9_-]{30,}
    | \bhf_[A-Za-z0-9]{20,}
    | \bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}            # SendGrid
    | \bdop_v1_[a-f0-9]{40,}
    | \beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?  # JWTs
    """
)
# user:password@ in any connection string. The host after it may stay.
_URL_LOGIN = re.compile(r"(?<=://)[^\s/@'\"]*:[^\s/@'\"]+(?=@)")
_AUTH_HEADER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9+/=_.~-]{8,}")
_NAMED = re.compile(
    r"""(?ix)
    (?P<name>[\w.-]*(?:passw(?:or)?d|passphrase|pwd|secret|token|api[_-]?key|access[_-]?key
        |private[_-]?key|credential|client[_-]?key|encryption[_-]?key|signing[_-]?key
        |connection[_-]?string)[\w.-]*
        ["']?\s*(?::=|=>|[:=])\s*)
    (?: (?P<quote>["'`])(?P<quoted>[^\n]*?)(?P=quote) | (?P<bare>[^\s"'`,;(){}\[\]]+) )
    """
)
# A bare value that is clearly code: an attribute, a call or lookup, or a type or keyword.
_CODE_VALUE = re.compile(
    r"[A-Za-z_$][\w$]*(?:\??\.[A-Za-z_$][\w$]*)+[?!]?"
    r"|(?i:none|null|undefined|true|false|str|string|bytes|bool|boolean|int|number|any|optional)"
)
_LONG = re.compile(r"[A-Za-z0-9+/_=-]{24,}")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Files that hold credentials by design. Their contents are never kept.
_SECRET_FILE = re.compile(
    r"(?i)(^|/)(\.env(\.[^/]*)?|\.netrc|\.npmrc|\.pypirc|\.pgpass|\.htpasswd|id_(rsa|dsa|ecdsa|ed25519)"
    r"|credentials(\.[^/]*)?|secrets?\.[^/]+|[^/]*\.(pem|key|p12|pfx|jks|keystore|tfvars|tfstate|kdbx))$"
)


def is_secret_file(path: str) -> bool:
    """Tell whether a file is one people keep credentials in."""
    return bool(_SECRET_FILE.search(path))


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def _long(match: re.Match[str]) -> str:
    """Drop a long string that looks generated. Words, paths and identifiers stay."""
    text = match[0]
    if re.fullmatch(r"[0-9a-fA-F-]{24,}", text):
        # Hex of any kind, unless it is a ruler of dashes or one repeated digit.
        return SECRET if len(set(text)) > 6 else text
    digits = any(c.isdigit() for c in text)
    mixed = any(c.islower() for c in text) and any(c.isupper() for c in text)
    # A path or a kebab name splits into words; a key does not.
    longest = max(len(part) for part in re.split(r"[/_=+-]", text))
    if digits and longest >= 16 and _entropy(text) >= (3.6 if mixed else 3.8):
        return SECRET
    if mixed and longest >= 32 and _entropy(text) >= 4.5:
        return SECRET
    return text


def _named(match: re.Match[str]) -> str:
    quote = match["quote"] or ""
    value = match["quoted"] if quote else match["bare"]
    called = match.string[match.end() : match.end() + 1] in ("(", "[")
    if not value or (not quote and (called or _CODE_VALUE.fullmatch(value))):
        return match[0]
    return f"{match['name']}{quote}{SECRET}{quote}"


def _pem(match: re.Match[str]) -> str:
    # Keep the line count: a diff's hunks still line up.
    return SECRET + "\n" * match[0].count("\n")


def scrub(text: str) -> str:
    """Return ``text`` without credentials or email addresses."""
    text = _PEM.sub(_pem, text)
    text = _KNOWN.sub(SECRET, text)
    text = _URL_LOGIN.sub(SECRET, text)
    text = _AUTH_HEADER.sub(lambda m: f"{m[1]} {SECRET}", text)
    text = _NAMED.sub(_named, text)
    text = _LONG.sub(_long, text)
    return _EMAIL.sub(EMAIL, text)


def scrub_value(value: Any) -> Any:  # noqa: ANN401 - any JSON value
    """Scrub every string in a JSON value, keys left alone."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, list):
        return [scrub_value(item) for item in value]
    if isinstance(value, dict):
        return {key: scrub_value(item) for key, item in value.items()}
    return value
