"""RFC 8785 (JSON Canonicalization Scheme), which a lock's digest and a result's fingerprints are computed over
(problem-definitions, Digest; solve, Provenance)."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from ocp_conformance import canonical

ROOT = Path(__file__).resolve().parents[1]

# RFC 8785, Appendix B: IEEE 754 doubles, by their bits, and how ECMAScript writes them.
NUMBERS = [
    ("0000000000000000", "0"),
    ("8000000000000000", "0"),
    ("0000000000000001", "5e-324"),
    ("8000000000000001", "-5e-324"),
    ("7fefffffffffffff", "1.7976931348623157e+308"),
    ("ffefffffffffffff", "-1.7976931348623157e+308"),
    ("4340000000000000", "9007199254740992"),
    ("c340000000000000", "-9007199254740992"),
    ("4430000000000000", "295147905179352830000"),
    ("44b52d02c7e14af5", "9.999999999999997e+22"),
    ("44b52d02c7e14af6", "1e+23"),
    ("44b52d02c7e14af7", "1.0000000000000001e+23"),
    ("444b1ae4d6e2ef4e", "999999999999999700000"),
    ("444b1ae4d6e2ef4f", "999999999999999900000"),
    ("444b1ae4d6e2ef50", "1e+21"),
    ("3eb0c6f7a0b5ed8c", "9.999999999999997e-7"),
    ("3eb0c6f7a0b5ed8d", "0.000001"),
    ("41b3de4355555553", "333333333.3333332"),
    ("41b3de4355555554", "333333333.33333325"),
    ("41b3de4355555555", "333333333.3333333"),
    ("41b3de4355555556", "333333333.3333334"),
    ("41b3de4355555557", "333333333.33333343"),
    ("becbf647612f3696", "-0.0000033333333333333333"),
    ("43143ff3c1cb0959", "1424953923781206.2"),
]


@pytest.mark.parametrize(("bits", "text"), NUMBERS)
def test_numbers_are_written_as_ecmascript_writes_them(bits: str, text: str) -> None:
    (value,) = struct.unpack(">d", bytes.fromhex(bits))
    assert canonical.canonical(value) == text


def test_integers_and_their_float_forms_are_one_number() -> None:
    assert canonical.canonical([1, 1.0, 10e-1, 1e21, 100, 0.5, -0.0]) == "[1,1,1,1e+21,100,0.5,0]"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 2**53 + 1, 10**400, "\ud800"])
def test_a_value_without_a_canonical_form_is_refused(value: object) -> None:
    with pytest.raises(canonical.NotCanonical):
        canonical.canonical(value)


def test_members_are_sorted_by_utf16_code_units_and_strings_escaped_as_json_requires() -> None:
    # RFC 8785, section 3.2.3: U+FB2E sorts after U+1F600 by UTF-16 code units (0xFB2E > 0xD83D), before it by code
    # point.
    value = {"\u20ac": 1, "\U0001f600": 2, "b": [1, 2, 'x\x01\n"\u00e9'], "a": None, "\ufb2e": 3}
    expected = '{"a":null,"b":[1,2,"x\\u0001\\n\\"\u00e9"],"\u20ac":1,"\U0001f600":2,"\ufb2e":3}'
    assert canonical.canonical(value) == expected


@pytest.mark.parametrize("definition", ["routing.vehicles", "scheduling.shifts", "inventory.replenishment"])
def test_each_published_lock_has_the_digest_its_definition_names(definition: str) -> None:
    folder = ROOT / "problems" / definition / "0.3.0"
    entry = json.loads((folder / "definition.json").read_text())["lock"]
    lock = json.loads((folder / entry["path"]).read_text())
    assert canonical.sha256(lock) == entry["digest"]["sha256"]
