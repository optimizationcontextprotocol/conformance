"""The vendor data check: a server that ignores vendor data it does not declare passes, one whose answers change
with it fails, and a definition without slots is not applicable."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from ocp_conformance import capability, package
from ocp_conformance.binding import Reply

ROOT = Path(__file__).resolve().parents[1]
SLOTTED = package.load(ROOT / "problems" / "routing.vehicles" / "0.2.0")
UNSLOTTED = package.load(ROOT / "problems" / "routing.vehicles" / "0.1.1")


class FakeRunner:
    """A server that answers validate and evaluate with the package's reference evaluator; `reads` makes it answer
    differently when the input holds vendor data."""

    def __init__(
        self, pkg: package.Package, reads: bool | str = False, declared: list[dict] | None = None, checks: bool = False
    ) -> None:
        self.package = pkg
        self.reads = reads
        self.checks_keys = checks  # refuses a declared key's value its schema refuses, whatever is selected
        self.capability = {"vendorData": declared or []}
        self.checks: dict[str, tuple[str, str]] = {}
        self.definition_ref = pkg.reference

    def problem_request(self, kind: str, input_: dict, selection: dict, **extra) -> dict:
        return {"kind": kind, "input": copy.deepcopy(input_), **selection, **extra}

    def call(self, operation: str, message: dict) -> Reply:
        # Back to the applied form the evaluator takes: what absence means, written out.
        objectives = [{"parameters": {}} | o for o in message["objectives"]]
        constraints = [{"instanceId": c["id"], "parameters": {}, "weight": None} | c for c in message["constraints"]]
        request = {"input": message["input"], "objectives": objectives, "constraints": constraints}
        if operation == "evaluate":
            request["solution"] = message["solution"]
        answer = self.package.evaluate(request)
        if (
            self.reads
            and "vendorData" in json.dumps(message["input"])
            and (self.reads is True or self.reads in json.dumps(message["input"]))
        ):
            answer["valid"] = not answer["valid"]
        if (
            self.checks_keys
            and '"minutes": 0' not in json.dumps(message["input"])
            and "breaks" in json.dumps(message["input"])
        ):
            answer["valid"] = False
        return Reply(operation, message, {"kind": "Result"} | answer)

    def verdict(self, check_id, layer, rule, problems, passed, definition=None) -> bool:
        self.checks[check_id] = ("FAIL" if problems else "PASS", "; ".join(problems) or passed)
        return not problems

    def not_tested(self, check_id, layer, rule, reason, definition=None) -> None:
        self.checks[check_id] = ("NOT_TESTED", reason)

    def not_applicable(self, check_id, layer, rule, reason, definition=None) -> None:
        self.checks[check_id] = ("NOT_APPLICABLE", reason)


def test_a_server_that_ignores_vendor_data_passes() -> None:
    runner = FakeRunner(SLOTTED)
    capability.check_vendor_data(runner)
    assert runner.checks["vendor-data-ignored"][0] == "PASS", runner.checks


def test_a_server_whose_answers_change_with_vendor_data_fails() -> None:
    runner = FakeRunner(SLOTTED, reads=True)
    capability.check_vendor_data(runner)
    assert runner.checks["vendor-data-ignored"][0] == "FAIL"


def test_a_definition_without_slots_is_not_applicable() -> None:
    runner = FakeRunner(UNSLOTTED)
    capability.check_vendor_data(runner)
    assert runner.checks["vendor-data-ignored"][0] == "NOT_APPLICABLE"


DECLARED = {
    "key": "com.example/breaks",
    "at": "/vehicles/-",
    "definition": "Breaks a driver takes",
    "schema": {"type": "object", "properties": {"minutes": {"type": "integer", "minimum": 0}}, "required": ["minutes"]},
    "readBy": ["com.example/break_rules"],
    "requiredWhenRead": True,
}


def test_a_declared_key_with_its_readers_unselected_changes_nothing() -> None:
    runner = FakeRunner(SLOTTED, declared=[DECLARED])
    capability.check_vendor_data(runner)
    assert runner.checks["vendor-data-unselected"][0] == "PASS", runner.checks


def test_a_server_that_reads_a_declared_key_unselected_fails() -> None:
    runner = FakeRunner(SLOTTED, reads="com.example/breaks", declared=[DECLARED])
    capability.check_vendor_data(runner)
    assert runner.checks["vendor-data-unselected"][0] == "FAIL", runner.checks
    assert runner.checks["vendor-data-ignored"][0] == "PASS", runner.checks


def test_no_declared_keys_is_not_applicable() -> None:
    runner = FakeRunner(SLOTTED)
    capability.check_vendor_data(runner)
    assert runner.checks["vendor-data-unselected"][0] == "NOT_APPLICABLE"


def test_a_server_that_checks_a_declared_key_unselected_fails() -> None:
    """A key's schema applies only when one of its readers is selected: a value its schema refuses, sent in a request
    that selects none of them, changes nothing (capability, Vendor data; conformance, Capability)."""
    runner = FakeRunner(SLOTTED, declared=[DECLARED], checks=True)
    capability.check_vendor_data(runner)
    assert runner.checks["vendor-data-unselected"][0] == "FAIL", runner.checks
    assert "a value its schema refuses" in runner.checks["vendor-data-unselected"][1]
