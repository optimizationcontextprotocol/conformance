"""The solve progress report's order rules (extensions/solve-progress 0.3.0, The report): incumbents never rise,
bounds never fall and stay at or below the plan returned's, ranked lists compared in lexicographic order."""

from __future__ import annotations

from ocp_conformance import progress

TOLERANCE = {"absolute": 1e-6, "relative": 1e-9}


def problems(combined: object, incumbents: list, bounds: list) -> list[str]:
    request = {
        "budget": {"timeLimitMs": 1000},
        "extensions": {progress.EXTENSION: {"version": "0.3.0", "required": False, "value": {"plans": False}}},
    }
    report = {
        "timeBasis": "server_reported",
        "plans": False,
        "searchMs": 10,
        "incumbents": [{"elapsedMs": 1, "combinedObjective": c, "solution": None} for c in incumbents],
        "bounds": [{"elapsedMs": 2, "objectiveBound": b} for b in bounds],
    }
    result = {
        "status": "feasible",
        "combinedObjective": combined,
        "objectiveBound": bounds[-1] if bounds else None,
        "extensions": {progress.EXTENSION: {"version": "0.3.0", "required": False, "value": report}},
    }
    return progress.rule_problems(request, result, TOLERANCE)


def test_numbers_fall_and_bounds_rise_below_the_plan() -> None:
    assert problems(9, [10, 9], [5, 7]) == []
    assert problems(9, [10, 9], [5, 5 - 1e-7]) == []  # within the agreement tolerance
    assert any("above 9" in p for p in problems(10, [9, 10], []))
    assert any("below the one before" in p for p in problems(9, [9], [7, 5]))
    assert any("above the plan returned" in p for p in problems(9, [9], [10]))


def test_ranked_lists_compare_in_lexicographic_order() -> None:
    assert problems([2, 16000], [[3, 0], [2, 16000]], [[1], [2], [2, 15000]]) == []
    assert any("above" in p for p in problems([2, 16000], [[2, 15000], [2, 16000]], []))
    assert any("below the one before" in p for p in problems([2, 16000], [[2, 16000]], [[2, 15000], [2, 14000]]))
    assert any("below the one before" in p for p in problems([2, 16000], [[2, 16000]], [[2], [1, 99999]]))
    assert any("above the plan returned" in p for p in problems([2, 16000], [[2, 16000]], [[2, 17000]]))
    assert problems([2, 16000], [[2, 16000]], [[2, 15000 + 1e-7 / 2]]) == []
