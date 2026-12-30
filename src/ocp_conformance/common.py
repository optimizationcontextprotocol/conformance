"""Shared by the check modules: the layers, and how a case's request breaks a definition's schemas."""

from __future__ import annotations

import json
import re

from . import schema
from .binding import Reply
from .package import Package

PROTOCOL, INPUT, EVALUATION, CAPABILITY = (
    "protocol",
    "problem_definition_input",
    "problem_definition_evaluation",
    "capability",
)
VENDOR_ID = re.compile(
    r"^[a-z]([a-z0-9-]*[a-z0-9])?(\.[a-z]([a-z0-9-]*[a-z0-9])?)+/[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$"
)
NEEDS_INPUT = "needs a valid input: give the served definition's package with --definition"
LEXICOGRAPHIC = "lexicographic"
WEIGHTED_SUM = "weighted_sum"


def is_ranked(selection: dict) -> bool:
    """Whether a selection is ranked, and so combined `lexicographic`: it gives an objective or a soft instance a
    `rank` (basic/selection, Selected objectives and constraints)."""
    return any("rank" in o for o in selection.get("objectives") or []) or any(
        "rank" in c for c in selection.get("constraints") or [] if c.get("hardness") == "soft"
    )


def ranked(item: dict, kind: str, ranks: bool) -> dict:
    """An objective (kind `objectives`) or constraint instance as the runner selects it: without ranks, as it is;
    with ranks (a server that computes only `lexicographic`), every objective with a rank and a resolution and every
    soft instance with a rank, all in rank 1 with resolution 0 unless the item states its own (basic/selection,
    Selected objectives and constraints)."""
    if not ranks:
        return item
    if kind == "objectives":
        return {"rank": 1, "resolution": 0} | item
    return {"rank": 1} | item if item.get("hardness") == "soft" else item


def extension_entry(message: dict | None, extension_id: str) -> dict | None:
    """A message's entry for an extension: `extensions` is an object keyed by extension identifier, and a server lists
    one "under the same identifier with the same `version`" (basic/extensions, Extension objects). None when the
    message does not list it."""
    extensions = (message or {}).get("extensions")
    entry = extensions.get(extension_id) if isinstance(extensions, dict) else None
    return entry if isinstance(entry, dict) else None


def schema_rejections(package: Package, request: dict) -> list[dict]:
    """Where a case's request breaks the definition's schemas, as {code, path}: INVALID_DATA where the input schema
    rejects the input, UNSUPPORTED_SELECTION at an objective or constraint the definition does not have or at
    parameters their schema rejects (problem-definitions, The definition check)."""
    found = [
        {"code": "INVALID_DATA", "path": f"/input{p['path']}"}
        for p in schema.schema_error_places(package.definition["inputSchema"], request["input"])
    ]
    for kind in ("objectives", "constraints"):
        for i, item in enumerate(request.get(kind, [])):
            declared = package.declaration(kind, item["id"])
            if declared is None:
                found.append({"code": "UNSUPPORTED_SELECTION", "path": f"/{kind}/{i}/id"})
                continue
            for p in schema.schema_error_places(declared["parametersSchema"], item.get("parameters") or {}):
                found.append({"code": "UNSUPPORTED_SELECTION", "path": f"/{kind}/{i}/parameters{p['path']}"})
    return found


def parameter_defaults(parameters_schema: object) -> dict:
    if not isinstance(parameters_schema, dict):
        return {}
    properties = parameters_schema.get("properties") or {}
    return {k: v["default"] for k, v in properties.items() if isinstance(v, dict) and "default" in v}


def describe_answer(reply: Reply) -> str:
    if reply.kind in ("GetInputSchemaResult", "ValidateResult"):
        valid = reply.message.get("valid")
        return f"valid {json.dumps(valid)}" + (
            f" ({describe_issues(reply.message)})" if reply.message.get("issues") else ""
        )
    return reply.describe()


def describe_issues(message: dict) -> str:
    return "; ".join(f"{i.get('code')} at {i.get('path')}" for i in message.get("issues", [])) or "no issues"
