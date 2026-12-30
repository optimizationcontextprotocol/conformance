"""The Core schema, strict JSON, and JSON Schema helpers.

The Core schema is a copy of the specification's `schema/draft/core.schema.json`, made by `scripts/sync_spec.py`.
"""

from __future__ import annotations

import json
import math
import re
from datetime import UTC, datetime, timedelta
from functools import cache
from importlib.resources import files
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError
from referencing import Registry, Resource

MAX_SAFE_INTEGER = 2**53 - 1


FORMATS = FormatChecker()
_DATE_TIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(\.\d+)?([Zz]|[+-](\d{2}):(\d{2}))", re.ASCII
)


@FORMATS.checks("date-time")
def is_date_time(value: object) -> bool:
    """`format` is asserted, and a `date-time` is an RFC 3339 date-time, leap seconds included (specification:
    basic, JSON Schema usage). A leap second is `:60` in the last minute of a UTC day (RFC 3339, section 5.7)."""
    if not isinstance(value, str):
        return True
    match = _DATE_TIME.fullmatch(value)
    if not match:
        return False
    year, month, day, hour, minute, second = (int(match[i]) for i in range(1, 7))
    offset = timedelta(0)
    if match[8] not in ("Z", "z"):
        if int(match[9]) > 23 or int(match[10]) > 59:
            return False
        offset = timedelta(hours=int(match[9]), minutes=int(match[10])) * (1 if match[8][0] == "+" else -1)
    try:
        moment = datetime(year, month, day, hour, minute, min(second, 59), tzinfo=UTC)
    except ValueError:
        return False
    utc = moment - offset
    return second < 60 or (utc.hour == 23 and utc.minute == 59)


@cache
def core() -> dict:
    return json.loads(files("ocp_conformance").joinpath("schemas", "draft", "core.schema.json").read_text())


PROTOCOL_VERSION: str = core()["$defs"]["ProtocolVersion"]["const"]
"""The protocol version of the Core schema this suite checks against."""


@cache
def _core_registry() -> Registry:
    """The Core schema under its `$id`. A definition's schemas reference Core types by that `$id`, which names the
    schema and is never fetched (specification: basic, JSON Schema usage)."""
    root = core()
    return Registry().with_resource(root["$id"], Resource.from_contents(root))


@cache
def _core_validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(
        {"$ref": f"{core()['$id']}#/$defs/{name}"},
        registry=_core_registry(),
        format_checker=FORMATS,
    )


def core_errors(name: str, instance: object) -> list[str]:
    """Errors of instance against the Core type `name`, one readable line each; empty when valid."""
    return _lines(_core_validator(name).iter_errors(instance))


def schema_errors(json_schema: object, instance: object) -> list[str]:
    """Errors of instance against a schema a server or a definition publishes (JSON Schema 2020-12)."""
    return [f"{e['path'] or '/'}: {e['message']}" for e in schema_error_places(json_schema, instance)]


def schema_error_places(json_schema: object, instance: object) -> list[dict[str, Any]]:
    """Each place instance breaks json_schema, as {path, keyword, message}. A missing property is placed at the
    property itself, as the specification's definition check places it. `format` is asserted. A schema that is not
    valid is one error."""
    try:
        Draft202012Validator.check_schema(json_schema)  # type: ignore[arg-type]
    except SchemaError as exc:
        return [{"path": "", "keyword": "schema", "message": f"the schema is not valid: {exc.message}"}]
    places = []
    validator = Draft202012Validator(json_schema, registry=_core_registry(), format_checker=FORMATS)  # type: ignore[arg-type]
    for error in validator.iter_errors(instance):
        path = "".join(f"/{_escape(step)}" for step in error.absolute_path)
        if error.validator == "required":
            missing = [p for p in error.validator_value if isinstance(error.instance, dict) and p not in error.instance]
            places += [
                {"path": f"{path}/{_escape(p)}", "keyword": "required", "message": error.message} for p in missing
            ]
        else:
            places.append({"path": path, "keyword": error.validator, "message": error.message})
    return places


def is_valid_schema(json_schema: object) -> str | None:
    """Why json_schema is not a valid JSON Schema 2020-12, or None."""
    if isinstance(json_schema, bool):
        return None
    try:
        Draft202012Validator.check_schema(json_schema)  # type: ignore[arg-type]
    except SchemaError as exc:
        return exc.message
    return None


def external_refs(json_schema: object) -> list[str]:
    """Every `$ref` or `$dynamicRef` that is not an internal fragment (`#...`)."""
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("$ref", "$dynamicRef") and isinstance(value, str) and not value.startswith("#"):
                    found.append(value)
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(json_schema)
    return found


class NotStrictJson(ValueError):
    """The bytes are not JSON as OCP allows it (basic#message-format)."""


def noncharacter(code_point: int) -> bool:
    """A Unicode noncharacter: U+FDD0 to U+FDEF, and the last two code points of every plane (RFC 7493, section 2.1)."""
    return 0xFDD0 <= code_point <= 0xFDEF or code_point & 0xFFFE == 0xFFFE


def loads_strict(text: str | bytes) -> Any:
    """Parse JSON, rejecting what OCP's message format forbids (specification: basic, Message format): text that is
    not UTF-8; a string or member name with a surrogate code point or a noncharacter (RFC 7493, section 2.1); a
    repeated member name; a number whose nearest double is infinite, such as `1e400`; an integer, written without a
    fraction or an exponent, beyond 2^53-1; NaN and Infinity. Every other number is read as the nearest double, so
    `1e300` and `9007199254740993.0` are accepted."""

    def unicode(text: str) -> str:
        for c in text:
            if 0xD800 <= ord(c) <= 0xDFFF:
                raise NotStrictJson(
                    f"the string {text[:40]!r} holds a surrogate code point, which I-JSON does not allow"
                )
            if noncharacter(ord(c)):
                raise NotStrictJson(f"the string {text[:40]!r} holds the noncharacter U+{ord(c):04X}")
        return text

    def pairs(items: list[tuple[str, Any]]) -> dict:
        found: dict = {}
        for key, value in items:
            if key in found:
                raise NotStrictJson(f"duplicate key {key!r}")
            found[key] = value
        return found

    def constant(name: str) -> Any:
        raise NotStrictJson(f"{name} is not JSON")

    def integer(literal: str) -> int:
        value = int(literal)
        if abs(value) > MAX_SAFE_INTEGER:
            raise NotStrictJson(f"integer {literal} is beyond 2^53-1")
        return value

    def number(literal: str) -> float:
        value = float(literal)
        if math.isinf(value):
            raise NotStrictJson(f"the number {literal}'s nearest double is infinite")
        return value

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            unicode(value)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                unicode(key)
                walk(item)
        return value

    if isinstance(text, bytes | bytearray):
        try:
            text = bytes(text).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise NotStrictJson(f"not UTF-8: {exc}") from exc
    try:
        return walk(
            json.loads(text, object_pairs_hook=pairs, parse_constant=constant, parse_int=integer, parse_float=number)
        )
    except json.JSONDecodeError as exc:
        raise NotStrictJson(f"not JSON: {exc}") from exc


def _escape(step: object) -> str:
    return str(step).replace("~", "~0").replace("/", "~1")


def _lines(errors: Any) -> list[str]:
    found = sorted(errors, key=lambda e: list(map(str, e.absolute_path)))
    return [f"{'/' + '/'.join(map(str, e.absolute_path)) if e.absolute_path else '/'}: {e.message}" for e in found]
