"""Comparing a server's answer with a case's expected one (conformance: numbers within tolerances, issues by code,
path and rule, locations in any order, schema-breaking paths matching when one contains the other)."""

from __future__ import annotations

from conftest import ROUTING_VEHICLES

from ocp_conformance import compare, definition, package, schema
from ocp_conformance.http_binding import HttpBinding
from ocp_conformance.package import as_request_selection
from ocp_conformance.runner import Runner


def test_numbers_within_absolute_or_relative_tolerance() -> None:
    assert compare.within(100, 100.5, {"absolute": 1, "relative": 0})
    assert compare.within(100, 101, {"absolute": 0, "relative": 0.01})
    assert not compare.within(100, 102, {"absolute": 1, "relative": 0.01})
    assert compare.within([1, 2], [1, 2.0], {"absolute": 0, "relative": 0})
    assert not compare.within(True, 1, {"absolute": 0, "relative": 0})


def test_issues_by_code_path_and_rule_in_any_order() -> None:
    expected = [{"code": "A", "path": "/x", "message": "one"}, {"code": "B", "path": "/y", "message": "two"}]
    actual = [{"code": "B", "path": "/y", "message": "other words"}, {"code": "A", "path": "/x", "message": "?"}]
    assert compare.issue_differences(expected, actual) == []
    assert compare.issue_differences(expected, actual[:1]) == ["expected issue A at /x is not reported"]
    ruled = [{"code": "RULE_BROKEN", "path": "/x", "message": "", "rule": "r"}]
    assert compare.issue_differences(ruled, [{"code": "RULE_BROKEN", "path": "/x", "message": ""}])


def test_schema_error_paths_match_when_one_contains_the_other() -> None:
    """INVALID_DATA in the input and UNSUPPORTED_SELECTION inside parameters, the errors a JSON Schema validator
    places at an object or inside it, match by containment (conformance, How checks are judged)."""
    expected = [{"code": "INVALID_DATA", "path": "/input/visits/0", "message": ""}]
    deeper = [{"code": "INVALID_DATA", "path": "/input/visits/0/demand", "message": ""}]
    assert compare.issue_differences(expected, deeper) == []
    elsewhere = [{"code": "INVALID_DATA", "path": "/input/vehicles/0", "message": ""}]
    assert len(compare.issue_differences(expected, elsewhere)) == 2
    parameters = [{"code": "UNSUPPORTED_SELECTION", "path": "/constraints/1/parameters", "message": ""}]
    inside = [{"code": "UNSUPPORTED_SELECTION", "path": "/constraints/1/parameters/minutes", "message": ""}]
    assert compare.issue_differences(parameters, inside) == []


def test_every_other_path_is_matched_exactly() -> None:
    """An unknown ID is at `/constraints/{i}/id`, not `/constraints/{i}`; a rank mistake and DUPLICATE_ID have one
    path each; INVALID_DATA outside the input is exact too (conformance, How checks are judged)."""
    for code, path, near in (
        ("UNSUPPORTED_SELECTION", "/constraints/5/id", "/constraints/5"),
        ("UNSUPPORTED_SELECTION", "/objectives/0/resolution", "/objectives/0"),
        ("DUPLICATE_ID", "/constraints/3", "/constraints/3/instanceId"),
        ("INVALID_DATA", "/solution/routes/0", "/solution/routes/0/stops"),
    ):
        expected = [{"code": code, "path": path, "message": ""}]
        assert compare.issue_differences(expected, [{"code": code, "path": path, "message": ""}]) == []
        assert len(compare.issue_differences(expected, [{"code": code, "path": near, "message": ""}])) == 2


def test_locations_in_any_order() -> None:
    expected = {"locations": [{"path": "/a", "amount": 1}, {"path": "/b", "amount": 2}]}
    actual = {"locations": [{"path": "/b", "amount": 2}, {"path": "/a", "amount": 1}]}
    assert compare.location_differences(expected, actual, {"absolute": 0, "relative": 0}) == []


def test_an_applied_selection_becomes_the_shortest_request_with_its_meaning() -> None:
    selection = as_request_selection(
        [{"id": "o", "weight": 1, "parameters": {}}],
        [
            {"id": "c", "instanceId": "c", "hardness": "hard", "weight": None, "parameters": {}},
            {"id": "c", "instanceId": "c2", "hardness": "soft", "weight": 2, "parameters": {"limit": 3}},
        ],
    )
    assert selection == {
        "objectives": [{"id": "o", "weight": 1}],
        "constraints": [
            {"id": "c", "hardness": "hard"},
            {"id": "c", "hardness": "soft", "instanceId": "c2", "weight": 2, "parameters": {"limit": 3}},
        ],
    }
    for item in selection["constraints"]:
        assert schema.core_errors("ConstraintSelection", item) == []


def test_strict_json() -> None:
    """What a receiver rejects (basic, Message format): a repeated member name, NaN, an integer literal beyond 2^53-1,
    a number whose nearest double is infinite, a surrogate code point or a noncharacter in a string or member name,
    and text that is not UTF-8. Every other number is read as the nearest double."""
    import pytest

    for text in (
        '{"a": 1, "a": 2}',
        '{"a": NaN}',
        '{"a": 9007199254740993}',
        '{"a": -9007199254740993}',
        '{"a": 1e400}',
        '{"a": -1e400}',
        "{",
        '{"a": ["\\ud800"]}',
        '{"\\udfff": 1}',
        '{"a": "\\ufdd0"}',
        '{"a": "\\uffff"}',
        '{"a": "\\ud83f\\udffe"}',
    ):
        with pytest.raises(schema.NotStrictJson):
            schema.loads_strict(text)
    with pytest.raises(schema.NotStrictJson):
        schema.loads_strict(b'{"a": "\xff"}')
    assert schema.loads_strict('{"a": 9007199254740991}') == {"a": 9007199254740991}
    accepted = schema.loads_strict(
        b'{"a": [0.1, 1e300, 9007199254740993.0, 3.141592653589793238462643383279, 1e-400, "\\ud83d\\ude00"]}'
    )
    assert accepted == {"a": [0.1, 1e300, 9007199254740992.0, 3.141592653589793, 0.0, "\U0001f600"]}


def test_format_is_asserted_with_leap_seconds() -> None:
    date_time = {"type": "string", "format": "date-time"}
    assert schema.schema_errors(date_time, "2016-12-31T23:59:60Z") == []
    assert schema.schema_errors(date_time, "2016-12-31T15:59:60-08:00") == []
    assert schema.schema_errors(date_time, "2016-12-31T23:58:60Z") != []
    assert schema.schema_errors(date_time, "2016-02-30T00:00:00Z") != []


def test_a_value_beats_another_only_beyond_the_tolerance() -> None:
    """A bound no solution beats: a plan beats it only by more than the agreement tolerance; an ordered list item by
    item, the first item outside the tolerance deciding (server/solve, Statuses and proofs)."""
    tolerance = {"absolute": 1e-6, "relative": 1e-9}
    assert compare.beats(10, 11, tolerance)
    assert not compare.beats(10, 10 + 1e-7, tolerance)
    assert not compare.beats(11, 10, tolerance)
    assert compare.beats([1, 5], [1 + 1e-9, 6], tolerance)
    assert not compare.beats([1, 7], [1 + 1e-9, 6], tolerance)
    assert not compare.beats([2, 0], [1, 9], tolerance)
    assert not compare.beats(True, 2, tolerance)


def test_a_ranked_bound_bounds_each_rank_among_plans_equal_before_it() -> None:
    """Item r of a bound bounds rank r among the plans equal to the result's list on every earlier rank, and the bound
    may stop early (solve, Ranked objectives)."""
    tolerance = {"absolute": 1e-6, "relative": 1e-9}
    assert compare.bound_refuted(9, 10, None, tolerance)
    assert not compare.bound_refuted(10, 10, None, tolerance)
    result, bound = [2, 16000], [2, 15000]
    assert compare.bound_refuted([2, 14000], bound, result, tolerance)
    assert compare.bound_refuted([1, 99999], bound, result, tolerance)
    assert not compare.bound_refuted([3, 0], bound, result, tolerance)  # worse at rank 1: rank 2 does not bound it
    assert not compare.bound_refuted([2, 0], [2], result, tolerance)  # the bound stops at rank 1
    assert not compare.bound_refuted([2, 0], bound, None, tolerance)  # no result: only rank 1 is bounded
    assert compare.bound_refuted([1, 0], bound, None, tolerance)


def test_a_ranked_combined_objective_is_judged_by_its_raw_values() -> None:
    """A value within its agreement tolerance of a bucket edge may fall on either side of it, so a list that differs
    from the Evaluator's only there agrees (solve, Ranked objectives, Agreement); within 10^-9 of the edge, the bucket
    rule itself puts both on the edge."""
    pkg = package.load(ROUTING_VEHICLES)
    selection = {
        "objectives": [
            {"id": "minimize_vehicles_used", "weight": 1, "parameters": {"scale": 1}, "rank": 1, "resolution": 0},
            {"id": "minimize_total_distance", "weight": 1, "parameters": {"scale": 1}, "rank": 2, "resolution": 1000},
            {"id": "minimize_total_duration", "weight": 1, "parameters": {"scale": 1}, "rank": 3, "resolution": 1},
        ],
        "constraints": [],
    }
    expected = {
        "combinedObjective": [2.0, 16000.0, 1.0],
        "metrics": [
            {"id": "vehicles_used", "value": 2},
            {"id": "total_distance", "value": 16000},
            {"id": "total_duration", "value": 1},
        ],
        "constraints": [],
    }
    assert compare.combined_agrees(expected, [2.0, 16000.0, 1.0], pkg, selection)
    assert compare.combined_agrees(expected, [2.0, 16000.0, 0.0], pkg, selection)  # 1 - 1e-6 is in bucket 0
    assert not compare.combined_agrees(expected, [2.0, 15000.0, 1.0], pkg, selection)  # 16000 - 1.6e-5 is on the edge
    assert not compare.combined_agrees(expected, [2.0, 16000.0, 2.0], pkg, selection)
    assert (
        compare.bucket(0.3, 0.1) == 3 and compare.bucket(0.35, 0.1) == 3 and compare.bucket(0.9999999999999999, 1) == 1
    )


def test_a_ranked_list_has_one_item_per_rank_used() -> None:
    """Item i of a ranked list is the i-th distinct rank used, in increasing order: ranks 10 and 20 give a two-item list
    (solve, Ranked objectives). A resolution is read as the nearest double, and the bucket's value, k x step, is
    computed exactly and rounded once."""
    pkg = package.load(ROUTING_VEHICLES)
    selection = {
        "objectives": [
            {"id": "minimize_total_distance", "weight": 1, "parameters": {"scale": 1}, "rank": 20, "resolution": 0.1},
            {"id": "minimize_vehicles_used", "weight": 1, "parameters": {"scale": 1}, "rank": 10, "resolution": 0},
        ],
        "constraints": [],
    }
    expected = {
        "combinedObjective": [2.0, 0.30000000000000004],
        "metrics": [{"id": "vehicles_used", "value": 2}, {"id": "total_distance", "value": 0.3}],
        "constraints": [],
    }
    assert compare.combined_agrees(expected, [2.0, 0.30000000000000004], pkg, selection)
    assert not compare.combined_agrees(expected, [0.30000000000000004, 2.0], pkg, selection)


OPTIMAL_PROOF = {
    "claim": "optimal",
    "kind": "solver_reported",
    "objective": 2023500,
    "bound": 2023500,
    "relativeGapTolerance": 0,
    "absoluteGapTolerance": 0,
}
AGREEMENT = {"absolute": 1e-6, "relative": 1e-9}


def test_an_optimality_report_s_bound_is_below_its_objective_within_a_gap_tolerance() -> None:
    """`bound` not above `objective`, and `objective - bound` at most absoluteGapTolerance or relativeGapTolerance x
    |objective|, each comparison allowing the agreement tolerance; under lexicographic rank by rank, every rank bounded
    (solve, Statuses and proofs; Ranked objectives, Bound, gap and optimal)."""

    def problems(objective: object, bound: object, relative: float = 1e-4, absolute: float = 1e-10) -> list[str]:
        proof = OPTIMAL_PROOF | {
            "objective": objective,
            "bound": bound,
            "relativeGapTolerance": relative,
            "absoluteGapTolerance": absolute,
        }
        return compare.optimality_report_problems(proof, objective, AGREEMENT)

    assert problems(1000000, 1000000) == []
    assert problems(1000000, 999900) == []  # a gap of 10^-4 of the objective
    assert problems(1000000, 1000000 + 1e-7) == []  # above by less than the agreement tolerance
    assert problems(10, 10 - 1e-7, relative=0, absolute=0) == []  # a float's last digits: the agreement tolerance
    assert "above its objective" in problems(1000000, 1000001)[0]
    assert "gap" in problems(1000000, 999000)[0]
    assert problems(10, 9.5, relative=0, absolute=0.5) == []
    assert "gap" in problems(10, 9.4, relative=0, absolute=0.5)[0]
    assert problems(-1000000, -1000100) == []  # |objective| for a maximized objective entered negated
    assert problems([2, 16000], [2, 15999]) == []
    assert "at item 2" in problems([2, 16000], [2, 15000])[0]
    assert "at item 1" in problems([2, 16000], [3, 16000])[0]
    assert "no item 2" in problems([2, 16000], [2])[0]
    assert problems(10, [10]) != []


def test_a_false_optimal_claim_is_refuted_by_a_better_case_plan() -> None:
    """A plan claimed optimal, with objectiveBound and the proof's bound at its own objective, while a case of the
    definition holds a feasible plan for the same input and selection that costs less (server/solve, Statuses and
    proofs: no other solution beats an optimal one; no solution beats a bound). One sentence names the case, its
    combined objective and every claim it beats."""
    problems = definition.refuted_claims(
        "optimal", OPTIMAL_PROOF, 2023500, 2023500, [("report-plan", 1941500)], AGREEMENT
    )
    assert len(problems) == 1
    for part in (
        "report-plan",
        "1941500",
        "plan claimed optimal, at 2023500",
        "objectiveBound 2023500",
        "bound 2023500",
    ):
        assert part in problems[0]
    # A bound alone, on a feasible answer with no claim of optimality, is refuted the same way.
    assert (
        "objectiveBound 2023500"
        in definition.refuted_claims("feasible", None, 2023500, 2023500, [("report-plan", 1941500)], AGREEMENT)[0]
    )
    # So is a bound on an answer without a plan.
    assert definition.refuted_claims("unknown", None, 2023500, None, [("report-plan", 1941500)], AGREEMENT)


def test_a_true_optimal_claim_is_not_refuted() -> None:
    """Case plans that are no better, or worse, leave a true claim standing."""
    proof = OPTIMAL_PROOF | {"objective": 1941500, "bound": 1941500}
    known = [("report-plan", 1941500), ("usual-supplier-plan", 2023500)]
    assert definition.refuted_claims("optimal", proof, 1941500, 1941500, known, AGREEMENT) == []


def test_a_case_plan_better_only_within_the_tolerances_does_not_refute() -> None:
    """The proof is the solver's word within its gap tolerances (schema, OptimalityProof), and numbers agree within the
    agreement tolerance (problem definitions, Tolerances): a plan better by less than either refutes nothing."""
    gapped = OPTIMAL_PROOF | {"objective": 1000000, "bound": 999900, "relativeGapTolerance": 1e-4}
    assert definition.refuted_claims("optimal", gapped, 999900, 1000000, [("close", 999950)], AGREEMENT) == []
    assert definition.refuted_claims("optimal", gapped, 999900, 1000000, [("far", 999800)], AGREEMENT) != []
    exact = OPTIMAL_PROOF | {"objective": 10, "bound": 10}
    assert definition.refuted_claims("optimal", exact, 10, 10, [("float", 10 - 1e-7)], AGREEMENT) == []
    # An ordered-list combined objective, item by item.
    assert definition.refuted_claims(
        "optimal", exact | {"objective": [1, 5], "bound": [1, 5]}, None, [1, 5], [("ranked", [1, 4])], AGREEMENT
    )


def test_a_case_plan_for_another_selection_is_measured_under_this_one() -> None:
    """A case plan counts as it measures under the result's applied selection, never by its own expected numbers
    (conformance, Claims against known plans): the plan of
    unassigned-visit-soft costs 14050 under its soft selection, but leaves a visit unassigned, so under the hard
    selection of unassigned-visit-hard it is not feasible and does not refute an optimal claim at 16500. (Version
    0.1.1, whose cases select an objective with the constraint; 0.3.0's select the part alone.)"""
    routing_vehicles = package.load(ROUTING_VEHICLES.parent / "0.1.1")
    cases = {case.name: case for case in routing_vehicles.cases}
    soft, hard = cases["unassigned-visit-soft"], cases["unassigned-visit-hard"]
    assert soft.request["input"] == hard.request["input"] and soft.expected["combinedObjective"] < 16500
    runner = Runner(HttpBinding("http://127.0.0.1:9", timeout=1), "nowhere", [routing_vehicles])
    runner.package = routing_vehicles
    known = definition.feasible_case_plans(runner, hard.request, hard.request["input"])
    assert "unassigned-visit-soft" not in {name for name, _ in known}
    proof = OPTIMAL_PROOF | {"objective": 16500, "bound": 16500}
    assert known  # other cases' plans for this input do count, measured under this selection
    assert definition.refuted_claims("optimal", proof, 16500, 16500, known, AGREEMENT) == []
