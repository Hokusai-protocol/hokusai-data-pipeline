r"""Pieces for porting JavaScript regular expressions and strings exactly.

The SDK's feature code is TypeScript. Its regexes run without the ``u`` flag,
so ``\\w``, ``\\b`` and ``\\d`` are ASCII and case-insensitive matching folds
ASCII only, while ``\\s``, ``.``, ``^`` and ``$`` know Unicode whitespace and
line terminators. Python patterns here are compiled with ``regex.ASCII`` and
spell out the Unicode parts with these constants. ``$`` without the ``m`` flag
is ``\\Z`` in Python, because Python's ``$`` also matches before a final
newline.
"""

from __future__ import annotations

import hashlib
from decimal import ROUND_HALF_UP, Decimal

# What JavaScript's \s and String.prototype.trim treat as whitespace.
# fmt: off
WS_CHARS = (
    "\t\n\v\f\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
    "\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
WS = f"[{WS_CHARS}]"
# JavaScript line terminators: what `.` refuses and what `^`/`$` see under `m`.
LINE_TERMINATORS = "\n\r\u2028\u2029"
# fmt: on
DOT = f"[^{LINE_TERMINATORS}]"
BOL = f"(?:(?<=[{LINE_TERMINATORS}])|\\A)"
EOL = f"(?=[{LINE_TERMINATORS}]|\\Z)"


def trim(text: str) -> str:
    """``String.prototype.trim``."""
    return text.strip(WS_CHARS)


def trim_start(text: str) -> str:
    """``String.prototype.trimStart``."""
    return text.lstrip(WS_CHARS)


def js_length(text: str) -> int:
    """``String.prototype.length``: UTF-16 code units, not code points."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def sha256_text(text: str) -> str:
    """Hash text as JavaScript's ``update(text)`` does: its UTF-8 bytes."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def to_fixed(value: float, digits: int) -> float:
    """``Number(value.toFixed(digits))``: the exact binary value, ties rounded up."""
    quantum = Decimal(1).scaleb(-digits)
    return float(Decimal(value).quantize(quantum, rounding=ROUND_HALF_UP))
