"""What the runner checks in a solve result beyond its numbers: its fingerprints (solve, Provenance), the shape of a
conflict set certificate, and a conflict set the definition's own case plans refute (solve, Statuses and proofs); and
a rank and a resolution applied as sent (basic/selection)."""

from __future__ import annotations

import copy
import dataclasses

from conftest import ROOT

from ocp_conformance import canonical, definition, package, protocol
from ocp_conformance.binding import Reply
from ocp_conformance.http_binding import HttpBinding
from ocp_conformance.package import as_request_selection
from ocp_conformance.runner import Runner

INPUT = {"visits": [{"id": "b"}, {"id": "a"}], "depot": "hub", "speed": 1.0}
APPLIED = {
    "objectives": [
        {"id": "minimize_total_duration", "weight": 1, "parameters": {"scale": 1}},
        {"id": "minimize_total_distance", "weight": 2, "parameters": {"scale": 1}},
    ],
    "constraints": [
        {"id": "time_windows", "instanceId": "time_windows", "hardness": "hard", "weight": None, "parameters": {}},
        {"id": "shifts", "instanceId": "late", "hardness": "soft", "weight": 1, "parameters": {}},
    ],
}
DIGEST = {"sha256": "6cbd4f9340d5292891482ab17fafc053e3e4d7c347e04de930556d18c7f2a387"}


def _result(**fingerprints: object) -> dict:
    ordered = {
        "objectives": sorted(APPLIED["objectives"], key=lambda o: o["id"]),
        "constraints": sorted(APPLIED["constraints"], key=lambda c: c["instanceId"]),
    }
    given = {
        "input": {"sha256": canonical.sha256(INPUT)},
        "selection": {"sha256": canonical.sha256(ordered)},
    } | fingerprints
    return {
        "kind": "SolveResult",
        "problemDefinition": {"id": "routing.vehicles", "version": "0.3.0", "digest": DIGEST},
        "appliedSelection": copy.deepcopy(APPLIED),
        "provenance": {"fingerprints": given},
    }


def test_fingerprints_of_the_input_and_the_ordered_applied_selection_pass() -> None:
    """The definition's fingerprint is the result's problemDefinition.digest; `fingerprints` has none (solve,
    Provenance)."""
    assert protocol.fingerprint_problems({"input": INPUT}, _result(), "solve") == []


def test_a_fingerprint_of_other_bytes_or_order_fails() -> None:
    of_bytes = {"sha256": "0" * 64}
    unsorted = {"sha256": canonical.sha256(APPLIED)}
    for wrong in ({"input": of_bytes}, {"selection": unsorted}):
        problems = protocol.fingerprint_problems({"input": INPUT}, _result(**wrong), "solve")
        assert len(problems) == 1, (wrong, problems)
        assert f"fingerprints.{next(iter(wrong))}" in problems[0]


def test_no_applied_selection_has_a_null_selection_fingerprint() -> None:
    result = _result(selection=None) | {"appliedSelection": None}
    assert protocol.fingerprint_problems({"input": INPUT}, result, "solve") == []
    result = _result() | {"appliedSelection": None}
    assert protocol.fingerprint_problems({"input": INPUT}, result, "solve") != []


def test_an_input_sent_by_reference_is_left_to_the_reference_checks() -> None:
    reference = {
        "uri": "https://example.com/i.json",
        "digest": {"sha256": "0" * 64},
        "size": 2,
        "mediaType": "application/json",
    }
    entry = {"version": "0.1.0", "required": True, "value": {"byReference": ["input"]}}
    request = {"input": reference, "extensions": {"io.optimizationcontextprotocol/document-references": entry}}
    assert protocol.fingerprint_problems(request, _result(), "solve") == []


def test_a_conflict_set_names_hard_instances_of_the_applied_selection_once() -> None:
    """Every member is a hard instance of the applied selection; a soft member or an unknown ID makes the certificate
    invalid (conformance, Certificates)."""
    proof = {
        "claim": "infeasible",
        "kind": "conflict_set",
        "checker": {"id": "com.example/checker", "version": "1.0.0", "digest": {"sha256": "0" * 64}},
        "data": {"instances": ["time_windows"], "minimal": True},
    }
    result = {"appliedSelection": APPLIED, "proof": proof}
    assert protocol.conflict_set_shape(result) == []
    proof["data"]["instances"] = ["time_windows", "time_windows", "no_such_instance"]
    problems = protocol.conflict_set_shape(result)
    assert any("'no_such_instance'" in p for p in problems) and any("twice" in p for p in problems)
    proof["data"]["instances"] = ["late"]
    soft = protocol.conflict_set_shape(result)
    assert soft == ["the conflict set names 'late', which is soft in the applied selection, not hard"]
    assert protocol.conflict_set_shape({"appliedSelection": APPLIED, "proof": {"kind": "solver_reported"}}) == []


def test_a_conflict_set_a_case_plan_keeps_is_refuted(routing_vehicles) -> None:
    """visit-outside-window's plan breaks the time window but keeps every rule: it refutes an empty conflict set (the
    rules alone cannot hold), not one that names the time window instance."""
    runner = Runner(HttpBinding("http://127.0.0.1:9", timeout=1), "nowhere", [routing_vehicles])
    runner.package = routing_vehicles
    case = next(c for c in routing_vehicles.cases if c.name == "visit-outside-window")
    applied = {"objectives": [], "constraints": case.request["constraints"]}
    empty = {"kind": "conflict_set", "data": {"instances": [], "minimal": True}}
    refuted = definition.conflict_set_refutations(runner, case.request["input"], applied, empty)
    assert refuted and "visit-outside-window" in refuted[0]
    named = {"kind": "conflict_set", "data": {"instances": ["time_windows"], "minimal": True}}
    assert definition.conflict_set_refutations(runner, case.request["input"], applied, named) == []


def test_a_rank_and_a_resolution_are_applied_as_sent() -> None:
    sent = {"id": "a", "weight": 1, "rank": 1, "resolution": 0}
    assert protocol._choice_problems(sent, dict(sent), protocol.RANKS_OF_OBJECTIVE) == []
    assert protocol._choice_problems(sent, {"id": "a", "weight": 1}, protocol.RANKS_OF_OBJECTIVE) != []
    assert protocol._choice_problems({"id": "a", "weight": 1}, sent, protocol.RANKS_OF_OBJECTIVE) != []


def test_a_certificate_is_of_a_kind_the_capability_lists() -> None:
    """A result's certificate is of a kind `certificateKinds` lists; `solver_reported` is not a certificate and is
    always allowed (server/capability, Certificate kinds)."""
    solved = [
        ({}, {"proof": {"claim": "infeasible", "kind": "com.example/farkas"}}, "solve"),
        ({}, {"proof": {"claim": "infeasible", "kind": "conflict_set"}}, "solve"),
        ({}, {"proof": {"claim": "infeasible", "kind": "solver_reported"}}, "solve"),
        ({}, {"proof": None}, "solve"),
    ]
    problems = protocol.unlisted_certificates({"certificateKinds": ["conflict_set"]}, solved)
    assert len(problems) == 1 and "com.example/farkas" in problems[0]
    assert len(protocol.unlisted_certificates({"certificateKinds": []}, solved)) == 2


def test_a_listed_vendor_kind_needs_an_extension_to_carry_it() -> None:
    """A vendor kind the capability lists fails when it declares only extensions the runner knows, none of which
    carries a kind; with an extension the runner does not know, the runner cannot tell (conformance, Certificates)."""
    kinds = {"certificateKinds": ["conflict_set", "com.example/farkas"]}
    known = kinds | {"extensions": {"io.optimizationcontextprotocol/solve-progress": {}}}
    assert protocol.uncarried_kinds(known) == (["com.example/farkas"], [])
    vendor = kinds | {"extensions": {"com.example/farkas-certificates": {}}}
    assert protocol.uncarried_kinds(vendor) == ([], ["com.example/farkas"])
    assert protocol.uncarried_kinds({"certificateKinds": ["conflict_set"]}) == ([], [])


def test_each_field_is_judged_under_the_name_that_defines_it(routing_vehicles) -> None:
    """A part's case is judged under the part on its validity, issues, its instances and the metrics it defines; the
    base's metrics under the base, by their `definedBy`, the one an objective part optimizes included; the combined
    objective and the rest under the lock; a combination case whole under the lock (conformance, By base and part)."""
    runner = Runner(HttpBinding("http://127.0.0.1:9", timeout=1), "nowhere", [routing_vehicles])
    runner.package = routing_vehicles
    cases = {case.name: case for case in routing_vehicles.cases}
    base, lock = routing_vehicles.base_reference, routing_vehicles.lock_reference
    windows = cases["visit-outside-window"]
    selection = windows.request
    instance = (selection["constraints"][0].get("instanceId") or selection["constraints"][0]["id"],)
    assert definition.owner(runner, windows, ("valid",), selection) == windows.package
    assert definition.owner(runner, windows, ("constraint", *instance), selection) == windows.package
    assert definition.owner(runner, windows, ("metric", "total_distance"), selection) == base
    assert definition.owner(runner, windows, ("combinedObjective",), selection) == lock
    distance = cases["objectives-with-scales"]
    assert definition.owner(runner, distance, ("metric", "total_distance"), distance.request) == base
    assert definition.owner(runner, distance, ("metric", "total_duration"), distance.request) == base
    whole = cases["page-example"]
    assert definition.owner(runner, whole, ("metric", "total_distance"), whole.request) == lock


def _with_units(pkg, truth: dict, constraints: list[dict]) -> dict:
    """The Evaluator's metrics and constraint entries as a result has them, each with the unit the definition declares
    (solve, Metrics and constraint evaluations)."""
    of = {c["instanceId"]: c["id"] for c in constraints}
    return truth | {
        "metrics": [m | {"unit": pkg.declaration("metrics", m["id"])["unit"]} for m in truth["metrics"]],
        "constraints": [
            c | {"unit": pkg.declaration("constraints", of[c["instanceId"]])["unit"]} for c in truth["constraints"]
        ],
    }


def _solve_with(monkeypatch, pkg, case, answer) -> Runner:
    """Run the solve check of a case's input against a stand-in server whose solve gives `answer(request)` and whose
    evaluate gives the reference evaluator's numbers."""
    runner = Runner(HttpBinding("http://127.0.0.1:9", timeout=1), "nowhere", [pkg])
    runner.package = pkg
    monkeypatch.setattr(definition, "applicability", lambda *_: None)
    monkeypatch.setattr(runner, "solve", lambda request: (Reply("solve", request, message=answer(request)), None))

    def call(operation, request, **_):
        truth = pkg.evaluate({k: request[k] for k in ("input", "objectives", "constraints", "solution")})
        result = _with_units(pkg, truth, request["constraints"])
        return Reply(operation, request, message={"kind": "EvaluateResult", **result})

    monkeypatch.setattr(runner, "call", call)
    selection = as_request_selection(case.request["objectives"], case.request["constraints"])
    definition.check_solve(runner, case, case.request["input"], selection)
    return runner


def test_a_case_that_admits_no_plan_confirms_an_infeasible_answer(monkeypatch) -> None:
    """A case that states its input and selection admit no plan confirms an infeasible answer without a plan: the
    solve check passes (conformance, A case that admits no plan)."""
    shifts = package.load(ROOT / "problems" / "scheduling.shifts" / "0.3.0")
    case = next(c for c in shifts.cases if c.name == "infeasible-two-employees-three-days")
    selection = as_request_selection(case.request["objectives"], case.request["constraints"])
    nowhere = Runner(HttpBinding("http://127.0.0.1:9", timeout=1), "nowhere", [shifts])
    nowhere.package = shifts
    assert definition.infeasible_cases(nowhere, case.request["input"], selection) == [case.name]
    assert definition.infeasible_cases(nowhere, {}, selection) == []

    def infeasible(request):
        return {
            "kind": "SolveResult",
            "status": "infeasible",
            "proof": {"claim": "infeasible", "kind": "solver_reported"},
            "solution": None,
            "appliedSelection": {k: case.request[k] for k in ("objectives", "constraints")},
        }

    runner = _solve_with(monkeypatch, shifts, case, infeasible)
    check = next(c for c in runner.report.checks if c.id == f"solve/{case.name}")
    assert (check.status, case.name in check.reason) == ("PASS", True), check.reason


def test_a_plan_that_keeps_every_hard_instance_refutes_the_case(monkeypatch, routing_vehicles) -> None:
    """A server's plan that keeps the rules and every hard instance refutes a case's statement that the input admits no
    plan: the server passes when its numbers agree, and the reason names the case as refuted, a defect of the
    definition (conformance, A case that admits no plan)."""
    pkg = copy.copy(routing_vehicles)
    plan = next(c for c in pkg.cases if c.name == "feasible-plan")
    stated = dataclasses.replace(
        plan, name="stated-infeasible", expected=plan.expected | {"infeasible": {"conflictSet": None, "reason": "x"}}
    )
    pkg.cases = [*pkg.cases, stated]

    def feasible(request):
        applied = {k: plan.request[k] for k in ("objectives", "constraints")}
        truth = pkg.evaluate({"input": plan.request["input"], **applied, "solution": plan.request["solution"]})
        truth = _with_units(pkg, truth, applied["constraints"])
        numbers = {k: truth[k] for k in ("combinedObjective", "metrics", "constraints")}
        return {"kind": "SolveResult", "status": "feasible", "solution": plan.request["solution"], **numbers} | {
            "appliedSelection": applied
        }

    runner = _solve_with(monkeypatch, pkg, plan, feasible)
    check = next(c for c in runner.report.checks if c.id == "solve/feasible-plan")
    assert check.status == "PASS", check.reason
    assert "refutes the definition's case stated-infeasible" in check.reason
