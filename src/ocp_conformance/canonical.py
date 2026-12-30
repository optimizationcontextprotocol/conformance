"""RFC 8785 (JSON Canonicalization Scheme) and the SHA-256 digests OCP computes over it.

Specification: problem-definitions, Digest (a lock's digest is the SHA-256 of its RFC 8785 form) and solve,
Provenance (fingerprints). Written for this runner from RFC 8785 itself; no code is shared with an OCP SDK or with
the specification's own tools.

- Objects: members sorted by name, compared as UTF-16 code units (RFC 8785, section 3.2.3); no whitespace.
- Strings: `"` and `\\` escaped, the control characters U+0000 to U+001F as JSON requires (the short forms where
  JSON has one, else `\\u00xx` in lowercase), everything else as itself, in UTF-8 (section 3.2.2.2).
- Numbers: the IEEE 754 double a number denotes, written as ECMAScript's `Number.prototype.toString` writes it
  (section 3.2.2.3), so `1`, `1.0` and `10e-1` are all `1`. An integer a double does not hold exactly, NaN and the
  infinities have no canonical form.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any


class NotCanonical(ValueError):
    """The value has no RFC 8785 form."""


_SHORT = {0x08: "\\b", 0x09: "\\t", 0x0A: "\\n", 0x0C: "\\f", 0x0D: "\\r", 0x22: '\\"', 0x5C: "\\\\"}


def _string(text: str) -> str:
    out = []
    for ch in text:
        code = ord(ch)
        if code in _SHORT:
            out.append(_SHORT[code])
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        elif 0xD800 <= code <= 0xDFFF:
            raise NotCanonical("a lone surrogate has no UTF-8 form")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def number_text(value: int | float) -> str:
    if isinstance(value, int):
        try:
            exact = float(value)
        except OverflowError:
            exact = math.inf
        if exact != value:
            raise NotCanonical(f"the integer {value} is not exactly an IEEE 754 double")
        value = exact
    if math.isnan(value) or math.isinf(value):
        raise NotCanonical("NaN and the infinities have no JSON form")
    if value == 0:
        return "0"  # -0 too
    sign = "-" if value < 0 else ""
    # `repr` gives the shortest decimal digits that read back as the same double, as ECMAScript requires, in the
    # form whole[.fraction][e±exponent]. ECMAScript's s, k and n: s, without leading or trailing zeros, has k digits,
    # and the value is s × 10^(n - k).
    mantissa, _, exponent = repr(abs(value)).partition("e")
    whole, _, fraction = mantissa.partition(".")
    significant = (whole + fraction).lstrip("0")
    n = len(significant) + int(exponent or 0) - len(fraction)
    digits = significant.rstrip("0")
    k = len(digits)
    if k <= n <= 21:
        text = digits + "0" * (n - k)
    elif 0 < n <= 21:
        text = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        text = "0." + "0" * -n + digits
    else:
        shown = digits[0] + ("." + digits[1:] if k > 1 else "")
        text = f"{shown}e{'+' if n - 1 >= 0 else '-'}{abs(n - 1)}"
    return sign + text


def canonical(value: Any) -> str:
    """The RFC 8785 text of a JSON value (as `json.loads` gives it)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int | float):
        return number_text(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list | tuple):
        return "[" + ",".join(canonical(item) for item in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(name, str) for name in value):
            raise NotCanonical("an object's member names are strings")
        names = sorted(value, key=lambda name: name.encode("utf-16-be"))
        return "{" + ",".join(f"{_string(name)}:{canonical(value[name])}" for name in names) + "}"
    raise NotCanonical(f"{type(value).__name__} is not a JSON value")


def sha256(value: Any) -> str:
    """The SHA-256 of a JSON value's RFC 8785 form, as lowercase hexadecimal: a Core `Digest`'s `sha256`."""
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()
