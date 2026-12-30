"""Comparing a server's numbers and issues with a problem definition's expected ones.

Specification, conformance, How checks are judged: "every field of the expected response, `combinedObjective`
included; numbers within the agreement tolerances; issues by code, path and rule in any order, a message worded
freely; locations in any order", an issue's path compared exactly, but for the errors a JSON Schema validator reports.
"""

from __future__ import annotations

import itertools
import json
import math
import re
from fractions import Fraction
from typing import Any

from .package import Package


def within(expected: Any, actual: Any, tolerance: dict) -> bool:
    """Numbers within `absolute`, or within `relative` of the larger of the two (problem-definitions, Tolerances);
    lists item by item (an ordered-list combined objective); anything else equal."""
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    if isinstance(expected, int | float) and isinstance(actual, int | float):
        allowed = max(tolerance["absolute"], tolerance["relative"] * max(abs(expected), abs(actual)))
        return abs(expected - actual) <= allowed
    if isinstance(expected, list) and isinstance(actual, list):
        return len(expected) == len(actual) and all(
            within(e, a, tolerance) for e, a in zip(expected, actual, strict=True)
        )
    return expected == actual


def beats(a: object, b: object, tolerance: dict) -> bool:
    """Whether a is lower than b (the combined objective is minimized) by more than the tolerance: numbers
    directly, an ordered list item by item, the first item outside the tolerance deciding."""
    if isinstance(a, bool) or isinstance(b, bool):
        return False
    if isinstance(a, int | float) and isinstance(b, int | float):
        return a < b and not within(a, b, tolerance)
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for x, y in zip(a, b, strict=True):
            if not isinstance(x, int | float) or not isinstance(y, int | float):
                return False
            if not within(x, y, tolerance):
                return x < y
    return False


def bound_refuted(plan: object, bound: object, result: object, tolerance: dict) -> bool:
    """Whether a plan's combined objective shows a bound false: a number lower than the bound by more than the
    tolerance; under `lexicographic`, a list `plan` equal to the result's list `result` on every item before some
    item i the bound has, and lower than the bound's item i there (solve, Ranked objectives: "Item i of
    `objectiveBound` bounds the i-th rank among the plans that equal the result's list on every earlier item"), item i
    being the i-th distinct rank used, in increasing order. A bound may stop early; with no result list (no plan
    returned), only the first item is bounded among every plan."""
    if isinstance(plan, list) and isinstance(bound, list):
        earlier = result if isinstance(result, list) else []
        for r, limit in enumerate(bound):
            if r >= len(plan) or not _numbers(plan[r], limit):
                return False
            if plan[r] < limit and not within(plan[r], limit, tolerance):
                return True
            if r >= len(earlier) or not _numbers(earlier[r]) or not within(plan[r], earlier[r], tolerance):
                return False
        return False
    return beats(plan, bound, tolerance)


def optimality_report_problems(proof: dict, combined: object, tolerance: dict) -> list[str]:
    """What a solver's optimality report gets wrong against itself (solve, Statuses and proofs): `bound` above
    `objective`, or a gap, `objective - bound`, above both `absoluteGapTolerance` and `relativeGapTolerance` x
    |`objective`|. Each comparison allows the combined objective's agreement tolerance `tolerance`. Under
    `lexicographic` each holds item by item, item i of `bound` against item i of `objective`, the i-th distinct rank
    used; a rank without a bound item has no known gap, and `optimal` needs every rank bounded (solve, Ranked
    objectives, Bound, gap and `optimal`). `combined`, the result's combined objective, tells a ranked report from one
    of a number."""
    objective, bound = proof.get("objective"), proof.get("bound")
    relative, absolute = proof.get("relativeGapTolerance"), proof.get("absoluteGapTolerance")
    if not _numbers(relative, absolute):
        return []  # the Core schema's, which core-messages checks
    if isinstance(objective, list) and isinstance(bound, list) and isinstance(combined, list):
        if len(bound) < len(objective):
            return [
                f"the optimality proof's bound {bound} has no item {len(bound) + 1} of its objective {objective}, so "
                "that rank's gap is not known, and optimal needs every rank bounded"
            ]
        if len(bound) > len(objective):
            return [f"the optimality proof's bound {bound} has more items than its objective {objective}"]
        pairs = [(f" at item {i + 1}", o, b) for i, (o, b) in enumerate(zip(objective, bound, strict=True))]
    elif _numbers(objective, bound) and not isinstance(combined, list):
        pairs = [("", objective, bound)]
    else:
        return [
            f"the optimality proof's objective {objective} and bound {bound} are not of the combined objective's form"
        ]
    problems = []
    for where, o, b in pairs:
        if not _numbers(o, b):
            return [f"the optimality proof's objective {objective} and bound {bound} are not numbers"]
        if beats(o, b, tolerance):
            problems.append(f"the optimality proof's bound {b}{where} is above its objective {o}")
        elif beats(b, o - max(absolute, relative * abs(o)), tolerance):
            problems.append(
                f"the optimality proof's gap{where}, {o} - {b}, is above both its absoluteGapTolerance {absolute} and "
                f"its relativeGapTolerance {relative} x |{o}|"
            )
    return problems


def _numbers(*values: object) -> bool:
    return all(isinstance(v, int | float) and not isinstance(v, bool) for v in values)


EDGE = Fraction(1, 10**9)
"""Core's numeric tolerance at a bucket edge, relative (solve, Ranked objectives, Bucket)."""


def bucket(value: float, resolution: float) -> int:
    """floor(v / step), computed exactly on the two doubles, the resolution read as every number is, as the nearest
    double; a value within 10^-9 (relative) of an edge counts as on it (solve, Ranked objectives, Bucket)."""
    step, v = Fraction(resolution), Fraction(value)
    nearest = math.floor(v / step + Fraction(1, 2))
    edge = nearest * step
    return nearest if abs(v - edge) <= EDGE * max(abs(edge), step) else math.floor(v / step)


def combined_agrees(expected: dict, value: object, package: Package, selection: dict) -> bool:
    """Whether a combined objective agrees with the Evaluator's response `expected`: within the agreement tolerance;
    for a ranked list, also when it is the list the bucket rule gives from raw values that each agree with the
    Evaluator's value of that metric within the metric's agreement tolerance (solve, Ranked objectives, Agreement). An
    objective's raw value is its metric's value, measured with the objective's parameters, which the Evaluator's
    response reports; the server's own metrics are compared with it as every metric is."""
    truth = expected.get("combinedObjective")
    tolerance = package.tolerance_of_combined(truth)
    if within(truth, value, tolerance):
        return True
    if not isinstance(truth, list) or not isinstance(value, list):
        return False
    return any(
        within(alternative, value, tolerance) for alternative in _ranked_alternatives(expected, package, selection)
    )


def _ranked_alternatives(expected: dict, package: Package, selection: dict) -> list[list[float]]:
    metric_values = {m.get("id"): m.get("value") for m in expected.get("metrics") or []}
    choices: list[list[tuple[int, float]]] = []
    for objective in selection.get("objectives") or []:
        declared = package.declaration("objectives", objective.get("id")) or {}
        raw = metric_values.get(declared.get("metric"))
        if not _numbers(raw) or not isinstance(objective.get("rank"), int):
            return []
        sign = -1 if declared.get("direction") == "maximize" else 1
        scale = (objective.get("parameters") or {}).get("scale") or 1
        resolution = objective.get("resolution") or 0
        if resolution:
            tolerance = package.tolerance_of_metric(declared["metric"])
            allowed = max(tolerance["absolute"], tolerance["relative"] * abs(raw))
            own = bucket(raw, resolution)
            steps = [own, *sorted({bucket(raw + d, resolution) for d in (-allowed, allowed)} - {own})]
            values = [float(k * Fraction(resolution)) for k in steps]
        else:
            values = [raw]
        choices.append([(objective["rank"], objective.get("weight", 1) * sign * v / scale) for v in values])
    penalties = {c.get("instanceId"): c.get("penalty") for c in expected.get("constraints") or []}
    for instance in selection.get("constraints") or []:
        if instance.get("hardness") == "soft" and isinstance(instance.get("rank"), int):
            penalty = penalties.get(instance.get("instanceId", instance.get("id")))
            if not _numbers(penalty):
                return []
            choices.append([(instance["rank"], instance.get("weight", 1) * penalty)])
    alternatives = []
    for terms in itertools.islice(itertools.product(*choices), 256):
        levels: dict[int, list[float]] = {}
        for rank, term in terms:
            levels.setdefault(rank, []).append(term)
        alternatives.append([math.fsum(levels[r]) for r in sorted(levels)])
    return alternatives


def issue_key(issue: dict) -> tuple:
    return (issue.get("code"), issue.get("path"), issue.get("rule"))


def related(a: str, b: str) -> bool:
    """One JSON Pointer contains the other."""
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


SCHEMA_ZONES = {
    "INVALID_DATA": re.compile(r"^/input(/|$)"),
    "UNSUPPORTED_SELECTION": re.compile(r"^/(objectives|constraints)/[0-9]+/parameters(/|$)"),
}
"""Where an issue comes from a JSON Schema validator, whose paths are matched by containment: INVALID_DATA in the
input, and UNSUPPORTED_SELECTION inside an objective's or a constraint's `parameters`."""


def issue_differences(expected: list[dict], actual: list[dict]) -> list[str]:
    """Issues compared by code, path and rule, in any order: no expected issue missing, none unexpected. A path is
    compared exactly, each issue once, but for an error a JSON Schema validator reports, INVALID_DATA in the input and
    UNSUPPORTED_SELECTION inside an objective's or a constraint's `parameters`: there a path also matches when one
    contains the other, both in that place, and a validator may report one place as several errors inside it
    (conformance, How checks are judged)."""

    def schema_error(issue: dict) -> bool:
        zone = SCHEMA_ZONES.get(issue.get("code"))
        return bool(zone and zone.match(str(issue.get("path"))))

    def contains(e: dict, a: dict) -> bool:
        return (e.get("code"), e.get("rule")) == (a.get("code"), a.get("rule")) and related(e["path"], a["path"])

    problems = []
    loose_expected = [e for e in expected if schema_error(e)]
    loose_actual = [a for a in actual if schema_error(a)]
    problems += [
        f"expected issue {_show(e)} is not reported"
        for e in loose_expected
        if not any(contains(e, a) for a in loose_actual)
    ]
    problems += [
        f"issue {_show(a)} is not expected" for a in loose_actual if not any(contains(e, a) for e in loose_expected)
    ]
    left = [issue_key(a) for a in actual if not schema_error(a)]
    for e in expected:
        if schema_error(e):
            continue
        if issue_key(e) in left:
            left.remove(issue_key(e))
        else:
            problems.append(f"expected issue {_show(e)} is not reported")
    problems += [f"issue {_show(dict(zip(('code', 'path', 'rule'), k, strict=True)))} is not expected" for k in left]
    return problems


def measurement_differences(expected: dict, actual: dict, package: Package, selection: dict) -> list[str]:
    """The differences of measured_fields, as sentences."""
    return [problem for _, problem in measured_fields(expected, actual, package, selection)[0]]


def measured_fields(
    expected: dict, actual: dict, package: Package, selection: dict
) -> tuple[list[tuple[tuple, str]], list[tuple]]:
    """Differences between an expected EvaluatorResponse and a server's result (EvaluateResult or SolveResult) in
    `valid` (when both have it), the combined objective, the definition's metrics and the constraint evaluations, each
    with the field it is about, and every field compared. A field is `("valid",)`, `("combinedObjective",)`,
    `("metric", id)` or `("constraint", instance ID)`, so a check can file it under the base, part or lock that defines
    it (conformance, By base and part). The Evaluator reports no units: each metric's and evaluation's `unit` is
    compared with the one the definition declares, as it is written there (solve, Metrics and constraint evaluations).

    Only the metrics the definition defines are compared; a server's own, vendor-prefixed metrics are not
    (solve, Metrics the definition does not define). selection is the applied selection, `{objectives,
    constraints}`: its constraints give each instance's constraint and so its tolerance, and its ranks and
    resolutions the lists a ranked combined objective may agree with (combined_agrees)."""
    problems: list[tuple[tuple, str]] = []
    compared: list[tuple] = []
    if "valid" in actual and "valid" in expected:
        compared.append(("valid",))
        if actual["valid"] != expected["valid"]:
            problems.append(
                (("valid",), f"valid is {json.dumps(actual['valid'])}, expected {json.dumps(expected['valid'])}")
            )
    e_obj, a_obj = expected.get("combinedObjective"), actual.get("combinedObjective")
    if e_obj is not None or a_obj is not None:
        compared.append(("combinedObjective",))
    if (e_obj is None) != (a_obj is None) or (
        e_obj is not None and not combined_agrees(expected, a_obj, package, selection)
    ):
        problems.append(
            (
                ("combinedObjective",),
                f"combinedObjective is {json.dumps(a_obj)}, the evaluator's is {json.dumps(e_obj)}",
            )
        )

    defined = {m["id"] for m in package.definition["metrics"]}
    reported = [m for m in actual.get("metrics", []) if m.get("id") in defined]
    for e in expected.get("metrics", []):
        metric = ("metric", e["id"])
        compared.append(metric)
        same = [
            a for a in reported if a["id"] == e["id"] and (a.get("parameters") or {}) == (e.get("parameters") or {})
        ]
        if not same:
            problems.append((metric, f"metric {e['id']} is not reported"))
            continue
        a = same[0]
        reported.remove(a)
        if (e["value"] is None) != (a.get("value") is None) or (
            e["value"] is not None and not within(e["value"], a["value"], package.tolerance_of_metric(e["id"]))
        ):
            problems.append(
                (metric, f"metric {e['id']} is {json.dumps(a.get('value'))}, the evaluator's is {e['value']}")
            )
        if problem := unit_difference(package, "metrics", e["id"], a):
            problems.append((metric, f"metric {e['id']}: {problem}"))
    for a in reported:
        compared.append(("metric", a["id"]))
        problems.append((("metric", a["id"]), f"metric {a['id']} is not expected"))

    constraint_of = {c.get("instanceId", c["id"]): c["id"] for c in selection.get("constraints") or []}
    evaluations = {c.get("instanceId"): c for c in actual.get("constraints", [])}
    for e in expected.get("constraints", []):
        instance = ("constraint", e["instanceId"])
        compared.append(instance)
        a = evaluations.pop(e["instanceId"], None)
        if a is None:
            problems.append((instance, f"constraint instance {e['instanceId']} is not evaluated"))
            continue
        tolerance = package.tolerance_of_constraint(constraint_of.get(e["instanceId"]))
        for name in ("violation", "penalty"):
            ev, av = e.get(name), a.get(name)
            if (ev is None) != (av is None) or (ev is not None and not within(ev, av, tolerance)):
                problems.append(
                    (instance, f"{e['instanceId']}: {name} is {json.dumps(av)}, the evaluator's is {json.dumps(ev)}")
                )
        problems += [(instance, f"{e['instanceId']}: {p}") for p in location_differences(e, a, tolerance)]
        if problem := unit_difference(package, "constraints", constraint_of.get(e["instanceId"], ""), a):
            problems.append((instance, f"{e['instanceId']}: {problem}"))
    for i in evaluations:
        compared.append(("constraint", i))
        problems.append((("constraint", i), f"constraint instance {i} is not expected"))
    return problems, compared


def unit_difference(package: Package, kind: str, item_id: str, entry: dict) -> str | None:
    """Where the `unit` of a result's metric or constraint evaluation is not the one the definition declares for that
    metric or constraint (kind: metrics, constraints), a constraint's being its violation's, not its penalty's."""
    declared = package.declaration(kind, item_id)
    if declared is None or entry.get("unit") == declared["unit"]:
        return None
    return f"unit is {json.dumps(entry.get('unit'))}, the definition's is {json.dumps(declared['unit'])}"


def location_differences(expected: dict, actual: dict, tolerance: dict) -> list[str]:
    """Locations in any order, each by path, amount (within tolerance) and detail."""
    left = list(actual.get("locations") or [])
    problems = []
    for e in expected.get("locations") or []:
        match = next(
            (
                a
                for a in left
                if a.get("path") == e["path"]
                and a.get("detail") == e.get("detail")
                and within(e["amount"], a.get("amount"), tolerance)
            ),
            None,
        )
        if match is None:
            problems.append(f"location {e['path']} ({e['amount']}) is not reported")
        else:
            left.remove(match)
    problems += [f"location {a.get('path')} ({a.get('amount')}) is not expected" for a in left]
    return problems


def _show(issue: dict) -> str:
    rule = f", rule {issue['rule']}" if issue.get("rule") else ""
    return f"{issue.get('code')} at {issue.get('path')}{rule}"
