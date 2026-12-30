"""The capability layer's selection checks send only selections a client could send, and the definition schemas'
references to Core types resolve."""

from __future__ import annotations

from ocp_conformance import capability, schema
from ocp_conformance.binding import Reply

LIMIT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["minutes"],
    "properties": {"minutes": {"type": "integer", "minimum": 0}, "who": {"type": "array", "default": []}},
}
CAPABILITY = {
    "objectives": [
        {"id": "minimize_cost", "parametersSchema": {"type": "object"}},
        {"id": "minimize_spread", "parametersSchema": LIMIT},  # required, no default, not suggested
    ],
    "constraints": [
        {"id": "coverage", "supportedHardness": ["hard"], "parametersSchema": {"type": "object", "maxProperties": 0}},
        {"id": "min_rest", "supportedHardness": ["hard", "soft"], "parametersSchema": LIMIT},
        {"id": "max_days", "supportedHardness": ["hard"], "parametersSchema": LIMIT},  # not suggested
    ],
    "suggestedSelection": {
        "objectives": [{"id": "minimize_cost", "weight": 1}],
        "constraints": [
            {"id": "coverage", "hardness": "hard", "parameters": {}},
            {"id": "min_rest", "hardness": "hard", "parameters": {"minutes": 660}},
        ],
    },
    "selectionSchema": {"type": "object"},
}


class FakeRunner:
    """Answers get input schema as a server that holds every instance to its parametersSchema."""

    def __init__(self, cap: dict, ranks_needed: bool = False) -> None:
        self.capability = cap
        self.ranks_needed = ranks_needed
        self.sent: list[dict] = []
        self.checks: dict[str, tuple[str, str]] = {}

    def input_schema_for(self, selection: dict) -> Reply:
        self.sent.append(selection)
        issues = []
        for kind in ("objectives", "constraints"):
            for i, item in enumerate(selection[kind]):
                declared = next((d for d in self.capability[kind] if d["id"] == item["id"]), None)
                if declared is None:
                    issues.append({"code": "UNSUPPORTED_SELECTION", "path": f"/{kind}/{i}/id"})
                    continue
                for e in schema.schema_error_places(declared["parametersSchema"], item.get("parameters") or {}):
                    issues.append({"code": "UNSUPPORTED_SELECTION", "path": f"/{kind}/{i}/parameters{e['path']}"})
        return Reply("get_input_schema", {}, {"kind": "GetInputSchemaResult", "valid": not issues, "issues": issues})

    def any_valid_input(self) -> None:
        return None

    def not_tested(self, check_id: str, layer: str, rule: str, reason: str) -> None:
        self.checks[check_id] = ("NOT_TESTED", reason)

    def verdict(self, check_id: str, layer: str, rule: str, problems: list[str], passed: str) -> bool:
        self.checks[check_id] = ("FAIL" if problems else "PASS", "; ".join(problems) or passed)
        return not problems

    def not_applicable(self, check_id: str, layer: str, rule: str, reason: str) -> None:
        self.checks[check_id] = ("NOT_APPLICABLE", reason)


def test_declared_selections_carry_sendable_parameters() -> None:
    r = FakeRunner(CAPABILITY)
    capability.check_selections(r)  # type: ignore[arg-type]
    status, reason = r.checks["declared-selections-accepted"]
    assert status == "PASS", reason
    assert "minimize_spread, max_days left out" in reason
    sent_rest = [c for s in r.sent for c in s["constraints"] if c["id"] == "min_rest"]
    assert {c["hardness"] for c in sent_rest} == {"hard", "soft"}
    assert all(c["parameters"] == {"minutes": 660} for c in sent_rest)
    # max_days is sent only soft, to be refused (rejects-unsupported-hardness), never as a declared variant
    assert {c["hardness"] for s in r.sent for c in s["constraints"] if c["id"] == "max_days"} == {"soft"}


def test_declared_selections_not_applicable_when_none_can_be_built() -> None:
    cap = {
        **CAPABILITY,
        "objectives": CAPABILITY["objectives"][:1],
        "constraints": [CAPABILITY["constraints"][2]],
        "suggestedSelection": {"objectives": [{"id": "minimize_cost", "weight": 1}], "constraints": []},
    }
    r = FakeRunner(cap)
    capability.check_selections(r)  # type: ignore[arg-type]
    status, reason = r.checks["declared-selections-accepted"]
    assert status == "NOT_APPLICABLE"
    assert "max_days" in reason


def test_sendable_parameters_fall_back_to_schema_defaults() -> None:
    declared = {"id": "c", "parametersSchema": {**LIMIT, "properties": {"minutes": {"type": "integer", "default": 5}}}}
    assert capability._sendable_parameters(declared, []) == {"minutes": 5}
    assert capability._sendable_parameters({"id": "c", "parametersSchema": LIMIT}, []) is None


def test_definition_schemas_resolve_core_references() -> None:
    core_id = schema.core()["$id"]
    window = {"$ref": f"{core_id}#/$defs/TimeWindow"}
    assert schema.schema_errors(window, {"start": "2026-01-01T08:00:00Z", "end": "2026-01-01T12:00:00Z"}) == []
    assert schema.schema_errors(window, {"start": 3}) != []
