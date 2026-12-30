"""Problem definition layers: the package's input and evaluation cases run against the server, and the server's own
plans for the cases' inputs checked with the reference evaluator."""

from __future__ import annotations

import copy
import json
from typing import TYPE_CHECKING, Any

from . import compare, schema
from .binding import Reply
from .common import (
    EVALUATION,
    INPUT,
    LEXICOGRAPHIC,
    WEIGHTED_SUM,
    describe_issues,
    is_ranked,
    schema_rejections,
)
from .package import Case, PackageError, as_request_selection

if TYPE_CHECKING:
    from .runner import Runner


def check_definition_layers(r: Runner) -> None:
    ref = r.definition_ref
    if r.package is None:
        given = ", ".join(f"{p.id} {p.version}" for p in r.packages) or "none"
        reason = f"no package for {ref['id']} {ref['version']} was given (--definition; given: {given})"
        r.not_tested("input-cases", INPUT, "conformance#layers", reason, ref)
        r.not_tested("evaluation-cases", EVALUATION, "conformance#layers", reason, ref)
        return
    for case in r.package.cases:
        if case.layer == INPUT:
            check_input_case(r, case)
        else:
            check_evaluation_case(r, case)
    for case, input_, selection in r.valid_inputs():
        check_solve(r, case, input_, selection)
    check_job_outcome(r)
    check_some_plan_measured(r)
    check_input_schema_requires_no_more(r)
    for layer, check_id in ((INPUT, "input-cases"), (EVALUATION, "evaluation-cases")):
        check_some_case_applies(r, layer, check_id)


def check_some_case_applies(r: Runner, layer: str, check_id: str) -> None:
    """A problem definition layer in which no case applies is NOT_TESTED, not passed, and the report lists every case
    that does not apply with its reason (conformance, Layers). Each such case is also its own NOT_APPLICABLE
    check."""
    prefixes = ("input-case/",) if layer == INPUT else ("evaluation-case/", "solve/")
    checks = [c for c in r.report.checks if c.layer == layer and c.id.startswith(prefixes)]
    if any(c.status in ("PASS", "FAIL") for c in checks):
        return
    skipped = [f"{c.id}: {c.reason}" for c in checks if c.status == "NOT_APPLICABLE"]
    reason = "no case of this layer applies to the server" + (f" ({'; '.join(skipped)})" if skipped else "")
    r.not_tested(check_id, layer, "conformance#layers", reason, r.package.reference)


# The start of the reason a solve check gives when the server proved the case's input infeasible.
PROVED_INFEASIBLE = "the server answered infeasible with an infeasibility proof"


def check_some_plan_measured(r: Runner) -> None:
    """A server that answers every case input infeasible leaves the evaluation layer without one plan of its own
    measured, so that part of the layer saw no evidence and is NOT_TESTED (conformance, Problem Definition:
    evaluation: "the reference Evaluator run on the server's own answers")."""
    solves = [c for c in r.report.checks if c.id.startswith("solve/")]
    if any(c.status in ("PASS", "FAIL") for c in solves):
        return
    if any(c.status == "NOT_TESTED" and c.reason.startswith(PROVED_INFEASIBLE) for c in solves):
        r.not_tested(
            "solve-plans",
            EVALUATION,
            "conformance#problem-definition-evaluation",
            "the server answered every case input it solved without a plan, so no plan of its own was measured",
            r.package.reference,
        )


def feasible_case_plans(r: Runner, selection: dict, input_: dict) -> list[tuple[str, Any]]:
    """The known feasible plans for a solve (conformance, Claims against known plans): each package case with the same
    input whose plan keeps every rule and every hard instance of the result's applied selection `selection`, each
    within its `satisfiedWithin`, as the reference Evaluator measures it under that selection, with its combined
    objective so measured. A plan from a case with another selection counts only as measured under this one; its own
    expected numbers are never compared."""
    objectives, constraints = selection["objectives"], selection["constraints"]
    plans = []
    for other in r.package.cases:
        if other.request.get("solution") is None or other.request["input"] != input_:
            continue
        try:
            truth = r.package.evaluate(
                {
                    "input": input_,
                    "objectives": objectives,
                    "constraints": constraints,
                    "solution": other.request["solution"],
                }
            )
        except PackageError:
            continue
        if truth["valid"] and not hard_violations(r, constraints, truth):
            plans.append((other.name, truth.get("combinedObjective")))
    return plans


def refuted_claims(
    status: object,
    proof: object,
    objective_bound: object,
    plan_objective: object,
    known: list[tuple[str, Any]],
    agreement: dict,
) -> list[str]:
    """The claims of a solve result that a known feasible plan contradicts (conformance, Claims against known plans),
    one sentence per such case. A known plan, its combined objective `value`:

    - beats the result's `objectiveBound`, or an optimality proof's `bound`, by more than the agreement tolerance of
      the combined objective; under `lexicographic` it beats item i of a bound, the i-th distinct rank used, when it
      equals the result's list `plan_objective` on every earlier item, within that tolerance (`compare.bound_refuted`),
      so with no plan returned only the first item can be held against it;
    - beats an `optimal` result's `combinedObjective`, `plan_objective`, by more than the proof's gap tolerances or the
      agreement tolerance, whichever allows more; under `lexicographic`, at the first item where the two differ by
      more than those tolerances (`compare.beats`).

    The combined objective is minimized. The proof's relative gap tolerance is taken of the larger of the two values,
    as the agreement tolerance's is, which allows a little more than |`objective`| for a negative one."""
    proof = proof if isinstance(proof, dict) else {}
    gap = agreement
    if proof.get("claim") == "optimal":
        relative, absolute = proof.get("relativeGapTolerance"), proof.get("absoluteGapTolerance")
        gap = {
            "absolute": max(agreement["absolute"], absolute if _number(absolute) else 0),
            "relative": max(agreement["relative"], relative if _number(relative) else 0),
        }
    problems = []
    for name, value in known:
        beaten = []
        if status == "optimal" and plan_objective is not None and compare.beats(value, plan_objective, gap):
            beaten.append(
                f"the plan claimed optimal, at {plan_objective}, by more than the proof's gap tolerances and the "
                "agreement tolerance"
            )
        if objective_bound is not None and compare.bound_refuted(value, objective_bound, plan_objective, agreement):
            beaten.append(f"objectiveBound {objective_bound}")
        bound = proof.get("bound")
        if (
            proof.get("claim") == "optimal"
            and bound is not None
            and compare.bound_refuted(value, bound, plan_objective, agreement)
        ):
            beaten.append(f"the optimality proof's bound {bound}")
        if beaten:
            problems.append(
                f"the definition's case {name} holds a plan for this input that keeps every rule and hard constraint "
                f"of the selection, with combined objective {value}, which beats {_and(beaten)}"
            )
    return problems


def _number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and value >= 0


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def hard_violations(r: Runner, constraints: list[dict], truth: dict) -> list[str]:
    """Each hard instance the evaluator measured beyond its satisfaction threshold, as a sentence."""
    return [
        f"hard instance {instance['instanceId']} is violated by {measured['violation']}"
        for instance, measured in zip(constraints, truth["constraints"], strict=False)
        if instance["hardness"] == "hard" and (measured["violation"] or 0) > r.package.satisfied_within(instance["id"])
    ]


def applicability(r: Runner, case: Case, selection: dict) -> str | None:
    """Why a case does not apply to this server, or None (conformance, How checks are judged). Whatever the case
    expects, it does not apply when its selection is combined with a form the capability's `combinedObjectiveForms`
    does not list, or selects an objective or a constraint the definition has and the capability does not declare, or
    a hardness the declaration does not support. Otherwise it does not apply when the capability does not accept the
    rest of its selection or the server's input schema for it rejects its input, except a case that expects only
    issues of its selection (`selection_only`) or breaks the definition's parameter schemas; and the fields a case that
    expects only MISSING_REQUIRED_DATA expects missing do not count against it."""
    # A ranked selection is combined `lexicographic` and one without ranks `weighted_sum` (basic/selection); a server
    # refuses a form its capability does not list as a whole, so it cannot give the case's own issues.
    form = LEXICOGRAPHIC if is_ranked(case.request) else WEIGHTED_SUM
    if r.combined_forms and form not in r.combined_forms:
        return f"the selection is combined {form}, which the capability's combinedObjectiveForms does not list"
    if why := undeclared_selection(r, case):
        return why
    expected = case.expected["issues"]
    if selection_only(case):
        return None
    # A server reports MISSING_REQUIRED_DATA for a field the selection requires even when its own input schema for
    # that selection rejects the input (problem definitions, Packages). So the fields such a case expects missing
    # never make it not applicable; anything else the server's schema needs still does.
    missing_only = bool(expected) and all(i["code"] == "MISSING_REQUIRED_DATA" for i in expected)
    expected_missing = {i["path"].removeprefix("/input") for i in expected} if missing_only else set()
    if any(p["code"] == "UNSUPPORTED_SELECTION" for p in schema_rejections(r.package, case.request)):
        return None
    reply = r.input_schema_for(selection)
    if reply.kind != "GetInputSchemaResult":
        return None  # the comparison below reports the failure
    if not reply.message.get("valid"):
        return f"the server does not offer this selection ({describe_issues(reply.message)})"
    server_schema = reply.message.get("inputSchema")
    if server_schema is None:
        return None
    definition_places = schema.schema_error_places(r.package.definition["inputSchema"], case.request["input"])
    server_places = [
        p for p in schema.schema_error_places(server_schema, case.request["input"]) if p["path"] not in expected_missing
    ]
    # A field the server requires and the definition does not: the input lacks what the server needs.
    known = {p["path"] for p in definition_places}
    lacking = [p for p in server_places if p["keyword"] == "required" and p["path"] not in known]
    if lacking:
        return f"the server's input schema for this selection requires {lacking[0]['path']}, which the case lacks"
    if not definition_places and server_places:
        first = server_places[0]
        return f"the server needs more of the input than the definition ({first['path'] or '/'}: {first['message']})"
    return None


def undeclared_selection(r: Runner, case: Case) -> str | None:
    """Why a case selects what the server does not offer, whatever the case expects: an objective or a constraint the
    definition has and the capability does not declare, or a constraint with a hardness its declaration does not
    support (conformance, How checks are judged). An ID the definition does not have is the case's own subject."""
    if r.capability is None or r.package is None:
        return None
    objectives = {d.get("id") for d in r.capability.get("objectives") or []}
    constraints = {d.get("id"): d.get("supportedHardness") or [] for d in r.capability.get("constraints") or []}
    for item in case.request.get("objectives") or []:
        if r.package.declaration("objectives", item.get("id")) is not None and item.get("id") not in objectives:
            return f"the case selects objective {item.get('id')}, which the capability does not declare"
    for item in case.request.get("constraints") or []:
        if r.package.declaration("constraints", item.get("id")) is None:
            continue
        if item.get("id") not in constraints:
            return f"the case selects constraint {item.get('id')}, which the capability does not declare"
        if item.get("hardness") not in constraints[item.get("id")]:
            return (
                f"the case selects constraint {item.get('id')} {item.get('hardness')}, a hardness its declaration "
                f"does not support ({_and(constraints[item.get('id')]) if constraints[item.get('id')] else 'none'})"
            )
    return None


def selection_only(case: Case) -> bool:
    """Whether a case expects only issues of its selection, and so applies whatever the capability accepts of the rest
    of its selection and whatever input the server accepts: UNSUPPORTED_SELECTION, and DUPLICATE_ID at a repeated
    objective or instance ID (conformance, How checks are judged)."""
    expected = case.expected["issues"]
    return bool(expected) and all(
        i["code"] == "UNSUPPORTED_SELECTION"
        or (i["code"] == "DUPLICATE_ID" and i["path"].startswith(("/objectives/", "/constraints/")))
        for i in expected
    )


def narrower_schema_issues(r: Runner, case: Case, issues: list) -> list:
    """The issues to compare: `INVALID_DATA` at a place where the definition's input schema accepts the case's input
    is not compared; every other issue is (conformance, How checks are judged). A server lists every issue
    (server/validate, Rules), so one whose input schema accepts fewer values than the definition's reports
    `INVALID_DATA` there too, in a case that applies all the same. The rule needs only the definition's input schema,
    so it holds when the server refuses the case's selection."""
    places = [
        "/input" + p["path"]
        for p in schema.schema_error_places(r.package.definition["inputSchema"], case.request["input"])
    ]

    def at_accepted_place(issue: object) -> bool:
        return (
            isinstance(issue, dict)
            and issue.get("code") == "INVALID_DATA"
            and isinstance(issue.get("path"), str)
            and issue["path"].startswith("/input")
            and not any(compare.related(issue["path"], place) for place in places)
        )

    return [i for i in issues if not at_accepted_place(i)]


def owner(r: Runner, case: Case, field: tuple, selection: dict) -> dict | None:
    """The name a field of the response to a case's request is judged under (conformance, By base and part): under the
    part's name, a part's case on its validity and issues, its instances' evaluations for a constraint part, and the
    metrics whose `definedBy` is the part; under the base's name, every case's metrics whose `definedBy` is the base,
    the metric an objective part optimizes included; under the lock's name, a combination case's whole response and the
    rest of any case's response, the combined objective and the metrics of parts it does not select. A field is one of
    compare.measured_fields' or `("plan",)` for what a solve's plan and status claim about the selection. A definition
    without a lock has one name, None."""
    own = case.package
    if own is None or own.get("kind") == "lock":
        return own
    if field[0] in ("valid", "issues", "plan"):
        return own
    lock, base = r.package.lock_reference, r.package.base_reference
    if field[0] == "metric":
        defined = r.package.defined_by("metrics", field[1])
        return defined if defined in (own, base) else lock
    if field[0] == "constraint" and own["kind"] == "constraint":
        constraint_of = {c.get("instanceId", c["id"]): c["id"] for c in selection.get("constraints") or []}
        if r.package.defined_by("constraints", constraint_of.get(field[1])) == own:
            return own
    return lock


# What a case's check under the base's or the lock's name compares, when that name is not the case's own.
SHARES = {
    "base": "the metrics the base defines agree with the evaluator's",
    "lock": "the combined objective and the rest of the response agree with the evaluator's",
}


def report_by_name(
    r: Runner,
    check_id: str,
    layer: str,
    rule: str,
    case: Case,
    filed: list[tuple[dict | None, str]],
    compared: list[dict | None],
    passed: str,
    note: str = "",
) -> None:
    """A case's check, reported under each name whose fields it compared, each with the problems in those fields only
    (conformance, By base and part): `check_id` under the case's own base or part, `{check_id}/base` under the base
    and `{check_id}/lock` under the lock, for the fields of the response they define. Every field is compared, each
    under one name. A combination case, and a definition without a lock, have one name. `note`, when given, ends the
    reason of the check under the case's own name, whether it passes or fails."""
    own = case.package
    others = (r.package.base_reference, r.package.lock_reference)
    for name in [own, *(n for n in others if n is not None and n != own)]:
        problems = [p for n, p in filed if n == name]
        if name == own:
            r.verdict(check_id, layer, rule, problems, passed, r.package.reference, package=name)
            if note:
                r.report.checks[-1].reason += f"; {note}"
        elif problems or name in compared:
            share = SHARES[name["kind"]]
            r.verdict(f"{check_id}/{name['kind']}", layer, rule, problems, share, r.package.reference, package=name)


def check_input_case(r: Runner, case: Case) -> None:
    check_id, rule, ref, part = f"input-case/{case.name}", "conformance#layers", r.package.reference, case.package
    selection = as_request_selection(case.request["objectives"], case.request["constraints"])
    if why := applicability(r, case, selection):
        r.not_applicable(check_id, INPUT, rule, why, ref, part)
        return
    reply = r.call("validate", r.problem_request("ValidateRequest", case.request["input"], selection))
    if reply.kind != "ValidateResult":
        r.verdict(check_id, INPUT, rule, [f"validate answered {reply.describe()}"], "", ref, package=part)
        return
    problems = []
    if reply.message.get("valid") != case.expected["valid"]:
        problems.append(
            f"valid is {json.dumps(reply.message.get('valid'))}, expected {json.dumps(case.expected['valid'])}"
        )
    problems += compare.issue_differences(
        case.expected["issues"],
        narrower_schema_issues(r, case, reply.message.get("issues", [])),
    )
    r.verdict(check_id, INPUT, rule, problems, "validate gave the case's expected answer", ref, package=part)


def check_evaluation_case(r: Runner, case: Case) -> None:
    check_id, rule, ref, part = f"evaluation-case/{case.name}", "conformance#layers", r.package.reference, case.package
    selection = as_request_selection(case.request["objectives"], case.request["constraints"])
    if why := applicability(r, case, selection):
        r.not_applicable(check_id, EVALUATION, rule, why, ref, part)
        return
    request = r.problem_request(
        "EvaluateRequest", case.request["input"], selection, solution=copy.deepcopy(case.request["solution"])
    )
    reply = r.call("evaluate", request)
    if reply.kind != "EvaluateResult":
        r.verdict(check_id, EVALUATION, rule, [f"evaluate answered {reply.describe()}"], "", ref, package=part)
        return
    filed = [
        (part, p)
        for p in compare.issue_differences(
            case.expected["issues"],
            narrower_schema_issues(r, case, reply.message.get("issues", [])),
        )
    ]
    differences, fields = compare.measured_fields(case.expected, reply.message, r.package, case.request)
    filed += [(owner(r, case, f, case.request), p) for f, p in differences]
    report_by_name(
        r,
        check_id,
        EVALUATION,
        rule,
        case,
        filed,
        [owner(r, case, f, case.request) for f in fields],
        "evaluate gave the case's expected answer within the tolerances",
    )


def infeasible_cases(r: Runner, input_: dict, selection: dict) -> list[str]:
    """The cases of the definition that state, in `expected.infeasible`, that this input and request selection admit
    no plan that keeps the rules and every hard instance (conformance, A case that admits no plan)."""
    return [
        c.name
        for c in r.package.cases
        if isinstance(c.expected.get("infeasible"), dict)
        and c.request["input"] == input_
        and as_request_selection(c.request["objectives"], c.request["constraints"]) == selection
    ]


def check_job_outcome(r: Runner) -> None:
    """A done job's outcome is "the `SolveResult` or `Failure` that a direct answer to the same request would have
    been" (server/jobs), and a server's numbers MUST agree with the reference Evaluator (server/solve, Metrics and
    constraint evaluations), so the outcome of the job job-lifecycle ran is judged as a direct solve's."""
    check_id, rule = "job-outcome", "server/jobs#states"
    if r.job_support == "forbidden":
        r.not_applicable(check_id, EVALUATION, rule, "jobSupport is forbidden", r.package.reference)
        return
    if r.job_solve is None:
        r.not_tested(check_id, EVALUATION, rule, "no job was seen done", r.package.reference)
        return
    request, input_, selection, reply = r.job_solve
    case = next(c for c, i, _ in r.valid_inputs() if i == input_)
    check_solve(r, case, input_, selection, (request, reply))


def check_solve(
    r: Runner, case: Case, input_: dict, selection: dict, answered: tuple[dict, Reply] | None = None
) -> None:
    """Solve the case's input and check the plan with the reference evaluator: a plan reported feasible keeps every
    rule and selected hard constraint; every reported number matches the evaluator's; a solver-reported optimum
    equals the result's combined objective; no known feasible plan refutes an infeasible or optimal claim or a bound
    (conformance, Claims against known plans: `refuted_claims`), and none keeps every instance of a conflict set
    (conformance, Certificates: `conflict_set_refutations`); evaluate agrees (conformance, Problem Definition:
    evaluation; solve, Statuses and proofs). Each problem is filed under the base, part or lock that
    defines its field (report_by_name; conformance, By base and part, A solve of a case's input): its measured numbers
    by the field, the plan, its status and a conflict set under the case's own name, and an optimum, `objectiveBound`
    and a proof's objective and bound, claims about the combined objective, under the lock's. With `answered`, a job's
    request and its outcome, the outcome is judged so in place of a new solve's result."""
    check_id, rule, ref, part = (
        f"job-outcome/{case.name}" if answered else f"solve/{case.name}",
        "server/solve#statuses-and-proofs",
        r.package.reference,
        case.package,
    )

    def verdict(problems: list[str], passed: str = "") -> None:
        r.verdict(check_id, EVALUATION, rule, problems, passed, ref, package=part)

    if why := applicability(r, case, selection):
        r.not_applicable(check_id, EVALUATION, rule, why, ref, part)
        return
    if answered:
        request, reply = answered
    else:
        request = r.problem_request("SolveRequest", input_, selection)
        reply, _ = r.solve(request)
    if reply.kind != "SolveResult":
        verdict([f"solving the case's input answered {reply.describe()}"])
        return
    result = reply.message
    if result.get("termination") == "invalid_request":
        verdict([f"the definition accepts this input, yet solve reported issues: {describe_issues(result)}"])
        return
    solution = result.get("solution")
    status = result.get("status")
    proof = result.get("proof")
    objective_bound = result.get("objectiveBound")
    applied = result.get("appliedSelection") or {}
    # The known feasible plans contradict an infeasible or optimal claim, or a bound they beat; only such claims need
    # them measured, under the result's applied selection (conformance, Claims against known plans).
    claims = status in ("infeasible", "optimal") or objective_bound is not None
    measured_under = applied if {"objectives", "constraints"} <= applied.keys() else case.request
    known = feasible_case_plans(r, measured_under, input_) if claims else []
    agreement = r.package.tolerance_of_combined(result.get("combinedObjective"))
    if status == "infeasible" and known:
        verdict(
            [
                f"solve answered infeasible, yet the definition's case {known[0][0]} holds a plan for this input "
                "that keeps every rule and hard constraint of the selection"
            ]
        )
        return
    conflict = conflict_set_refutations(r, input_, applied, proof) if status == "infeasible" else []
    lock = r.package.lock_reference or part
    # The combined objective's claims, an optimum and a bound, are the lock's; the plan, its status and a conflict set
    # speak of the selection, the case's own (conformance, By base and part).
    claimed = [lock] if status == "optimal" or objective_bound is not None else []
    if solution is None and (conflict or refuted_claims(status, proof, objective_bound, None, known, agreement)):
        filed = [(part, p) for p in conflict]
        filed += [(lock, p) for p in refuted_claims(status, proof, objective_bound, None, known, agreement)]
        report_by_name(r, check_id, EVALUATION, rule, case, filed, claimed, "")
        return
    stated = infeasible_cases(r, input_, selection)
    if solution is None and status == "infeasible" and isinstance(proof, dict) and proof.get("claim") == "infeasible":
        # An answer without a plan (conformance, Claims against known plans): no known feasible plan or refuted
        # certificate contradicts it. A case of the definition that states this input and selection admit no plan
        # confirms it, and the check passes; otherwise nothing does, since the runner runs no full check of a proof,
        # and it is NOT_TESTED, never a pass. An `unknown` answer without a plan claims nothing: NOT_TESTED too.
        if stated:
            report_by_name(
                r,
                check_id,
                EVALUATION,
                rule,
                case,
                [],
                claimed,
                f"solve answered infeasible, as the definition's case {stated[0]} states this input and selection "
                "admit no plan",
            )
            return
        r.not_tested(
            check_id,
            EVALUATION,
            rule,
            f"{PROVED_INFEASIBLE}, and no case of the definition holds a feasible plan for this input"
            + (" or one that keeps the conflict set" if proof.get("kind") == "conflict_set" else "")
            + "; nothing confirms the answer: no case states that this input and selection admit no plan, and the "
            "runner runs no full check of the proof",
            ref,
            part,
        )
        return
    if solution is None:
        r.not_tested(
            check_id,
            EVALUATION,
            rule,
            f"solve answered status {result.get('status')} without a plan, so there is no plan to measure",
            ref,
            part,
        )
        return
    try:
        truth = r.package.evaluate(
            {
                "input": input_,
                "objectives": applied.get("objectives", []),
                "constraints": applied.get("constraints", []),
                "solution": solution,
            }
        )
    except PackageError as exc:
        r.not_tested(check_id, EVALUATION, rule, str(exc), ref, part)
        return
    filed: list[tuple[dict | None, str]] = [(part, p) for p in conflict]
    compared = list(claimed)
    refuted = ""
    if not truth["valid"]:
        filed.append((part, f"the returned plan breaks the definition's rules: {describe_issues(truth)}"))
    else:
        broken = hard_violations(r, applied.get("constraints", []), truth)
        if stated and not broken:
            # A plan that keeps the rules and every hard instance refutes a case's statement that the input admits
            # none: a defect of the definition, not of the server, whose plan is judged as any other (conformance, A
            # case that admits no plan).
            refuted = (
                f"the server's plan keeps the rules and every hard instance, so it refutes the definition's case "
                f"{stated[0]}, which states this input and selection admit no plan: a defect of the definition, not "
                "of the server"
            )
        if status in ("feasible", "optimal"):
            filed += [(part, f"status {status}, yet {b}") for b in broken]
        elif status == "infeasible" and not broken:
            filed.append((part, "status infeasible, yet the returned plan keeps every rule and hard constraint"))
        differences, fields = compare.measured_fields(truth, result, r.package, applied)
        filed += [(owner(r, case, f, applied), p) for f, p in differences]
        compared += [owner(r, case, f, applied) for f in fields]
        combined = result.get("combinedObjective")
        if combined is None:
            combined = truth["combinedObjective"]
        # A solver's report states the objective it proved optimal, the result's combined objective, item by item
        # under lexicographic (solve, Statuses and proofs; Ranked objectives, Agreement), which the line above holds
        # against the Evaluator's; a certificate of another kind carries its own data, which its kind's rule reads.
        if (
            status == "optimal"
            and isinstance(proof, dict)
            and proof.get("kind") == "solver_reported"
            and not compare.within(combined, proof.get("objective"), agreement)
        ):
            filed.append(
                (
                    lock,
                    f"the optimality proof's objective {proof.get('objective')} is not the result's combined "
                    f"objective {combined}",
                )
            )
        filed += [(lock, p) for p in refuted_claims(status, proof, objective_bound, combined, known, agreement)]
        evaluation = r.call(
            "evaluate",
            r.problem_request("EvaluateRequest", input_, selection, solveId=request["solveId"], solution=solution),
        )
        if evaluation.kind != "EvaluateResult":
            filed.append((part, f"evaluating the returned plan answered {evaluation.describe()}"))
        else:
            differences, fields = compare.measured_fields(truth, evaluation.message, r.package, applied)
            filed += [(owner(r, case, f, applied), f"evaluate: {p}") for f, p in differences]
            compared += [owner(r, case, f, applied) for f in fields]
    report_by_name(
        r,
        check_id,
        EVALUATION,
        rule,
        case,
        filed,
        compared,
        f"the {status} plan keeps the rules{' and hard constraints' if status in ('feasible', 'optimal') else ''}, "
        "and solve and evaluate report the evaluator's numbers",
        refuted,
    )


def conflict_set_refutations(r: Runner, input_: dict, applied: dict, proof: object) -> list[str]:
    """What the definition's own plans say against a conflict set (conformance, Certificates): "no case plan refutes
    it: a case of the same definition with the same input whose solution keeps every rule and satisfies every member,
    each with its parameters as applied, within its `satisfiedWithin`, shows the members admit a solution". The plan
    is measured by the reference Evaluator under the members alone; an empty set says the rules alone cannot hold for
    the input. The runner runs no full check of the proof, which the section makes optional, so it cannot check
    `minimal`."""
    if not isinstance(proof, dict) or proof.get("kind") != "conflict_set" or not isinstance(proof.get("data"), dict):
        return []
    named = proof["data"].get("instances")
    instances = {c.get("instanceId"): c for c in applied.get("constraints") or []}
    if not isinstance(named, list) or any(instances.get(i, {}).get("hardness") != "hard" for i in named):
        return []  # result-contents reports a member that is not a hard instance of the applied selection
    hard = [instances[instance_id] for instance_id in named]
    problems = []
    for other in r.package.cases:
        if other.request.get("solution") is None or other.request["input"] != input_:
            continue
        try:
            truth = r.package.evaluate(
                {"input": input_, "objectives": [], "constraints": hard, "solution": other.request["solution"]}
            )
        except PackageError:
            continue
        if truth["valid"] and not hard_violations(r, hard, truth):
            what = (
                f"every instance of the conflict set {named}, each hard" if named else "nothing else (the set is empty)"
            )
            problems.append(
                f"solve answered infeasible with a conflict set, yet the definition's case {other.name} holds a plan "
                f"for this input that keeps the rules and {what}"
            )
    return problems


INPUT_SCHEMA_RULE = "server/input-schema#getinputschemaresult"


def check_input_schema_requires_no_more(r: Runner) -> None:
    """A server's input schema for a selection requires no field the definition leaves optional for it (server/input
    schema): a field is allowed when the definition's input schema requires it, the definition makes it required for
    the selection (`requiredBy`, `requiredWhenSoft`), or it is vendor data, which the server's own selected
    objectives and constraints may require. A server that needs more input reads it as vendor data, for an objective
    or constraint of its own or for a vendor part its definition pins."""
    check_id = "input-schema-requires-no-more"
    asked = selections_offered(r)
    if not asked:
        r.not_tested(
            check_id,
            INPUT,
            INPUT_SCHEMA_RULE,
            "the suite asked get input schema about no offered selection",
            r.package.reference,
        )
        return
    definition = r.package.definition
    fields = {f["path"]: f for f in definition["inputFields"]}
    structural = required_paths(definition["inputSchema"])
    extra: dict[str, int] = {}
    for selection, message in asked:
        for path in server_required_paths(message):
            if path in structural or "/vendorData" in path or path.startswith("/vendorData"):
                continue
            if path in fields and definition_requires(fields[path], selection):
                continue
            extra[path] = extra.get(path, 0) + 1
    problems = [
        f"the input schema requires {path}, which the definition leaves optional, for {n} of {len(asked)} "
        "selections asked; a server that needs more input reads it as vendor data, for an objective or constraint of "
        "its own or for a vendor part its definition pins"
        for path, n in sorted(extra.items())
    ]
    r.verdict(
        check_id,
        INPUT,
        INPUT_SCHEMA_RULE,
        problems,
        f"for each of the {len(asked)} selections asked, the input schema requires nothing the definition leaves "
        "optional",
        r.package.reference,
    )


def outside_definition(r: Runner) -> list[dict]:
    """What the server offers beyond the definition, for the report's `outsideDefinition` (conformance, Outside the
    definition): its own objectives, constraints, metrics and vendor data keys, declared by the server and not
    checked. It changes no check's outcome. Empty without the capability or the package."""
    if r.capability is None or r.package is None:
        return []
    definition = r.package.definition
    declared = []
    for kind, plural in (("objective", "objectives"), ("constraint", "constraints"), ("metric", "metrics")):
        defined = {item["id"] for item in definition.get(plural, [])}
        for item in r.capability.get(plural, []):
            if item.get("id") and item["id"] not in defined:
                declared.append({"kind": kind, "id": item["id"], "definition": item.get("definition") or None})
    for item in r.capability.get("vendorData", []):
        declared.append({"kind": "vendorData", "id": item["key"], "definition": item.get("definition") or None})
    return [{"problemDefinition": r.package.reference, "declaredByServer": declared}]


def selections_offered(r: Runner) -> list[tuple[dict, dict]]:
    """Each selection the suite asked get input schema about that the server offers, with its valid reply."""
    return [
        (selection, reply.message)
        for selection, reply in r.input_schemas_asked()
        if reply.kind == "GetInputSchemaResult" and (reply.message or {}).get("valid")
    ]


def definition_requires(field: dict, selection: dict) -> bool:
    """Whether the definition makes the input field required for the selection: always, or through `requiredBy` (a
    selected objective or constraint) or `requiredWhenSoft` (a constraint selected soft)."""
    if field["presence"] == "required":
        return True
    chosen = {o["id"] for o in selection["objectives"]} | {c["id"] for c in selection["constraints"]}
    soft = {c["id"] for c in selection["constraints"] if c["hardness"] == "soft"}
    return bool(chosen & set(field["requiredBy"])) or bool(soft & set(field["requiredWhenSoft"]))


def server_required_paths(reply: dict) -> list[str]:
    """The input fields a valid get input schema reply requires, as paths into the input with `-` for every array
    item: those its input schema requires, and the input fields among its `requiredFields`."""
    paths = required_paths(reply.get("inputSchema"))
    for field in reply.get("requiredFields") or []:
        path = field.get("path", "")
        if path.startswith("/input/"):
            paths.add(path.removeprefix("/input"))
    return sorted(paths)


def required_paths(json_schema: object) -> set[str]:
    """The fields a JSON Schema requires wherever their parent is present, as JSON Pointers with `-` for every array
    item. It follows `properties`, `items`, `allOf`, internal `$ref`s and `$ref`s to Core types by the Core schema's
    `$id` (a definition's `TimeWindow`, say); a requirement under a condition (`anyOf`, `oneOf`, `if`) is not
    counted."""
    found: set[str] = set()
    core_root = schema.core()
    core_id = core_root["$id"]

    def resolve(reference: str, document: object) -> tuple[object, object]:
        """The node a `$ref` names and the document it lives in."""
        if reference.startswith(core_id):
            document, reference = core_root, reference.removeprefix(core_id)
        node = document
        for step in reference.removeprefix("#").split("/")[1:]:
            step = step.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or step not in node:
                return None, document
            node = node[step]
        return node, document

    def walk(node: object, path: str, seen: frozenset[str], document: object) -> None:
        if not isinstance(node, dict):
            return
        reference = node.get("$ref")
        if isinstance(reference, str) and reference.startswith(("#", core_id)):
            key = reference if reference.startswith(core_id) else f"{id(document)}{reference}"
            if key not in seen:
                target, target_document = resolve(reference, document)
                walk(target, path, seen | {key}, target_document)
        for part in node.get("allOf", []) if isinstance(node.get("allOf"), list) else []:
            walk(part, path, seen, document)
        properties = node.get("properties") if isinstance(node.get("properties"), dict) else {}
        for name in node.get("required", []) if isinstance(node.get("required"), list) else []:
            if isinstance(name, str):
                found.add(f"{path}/{name.replace('~', '~0').replace('/', '~1')}")
        for name, sub in properties.items():
            walk(sub, f"{path}/{name.replace('~', '~0').replace('/', '~1')}", seen, document)
        walk(node.get("items"), f"{path}/-", seen, document)

    walk(json_schema, "", frozenset(), json_schema)
    return found
