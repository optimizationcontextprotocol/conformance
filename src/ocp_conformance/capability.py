"""Capability layer: the capability tells the truth. Declared features work, undeclared ones are refused, time
limits outside the budget are refused, and the served definition is the package's."""

from __future__ import annotations

import copy
import json
import uuid
from typing import TYPE_CHECKING

from . import canonical, schema
from .binding import Reply
from .common import (
    CAPABILITY,
    EVALUATION,
    LEXICOGRAPHIC,
    NEEDS_INPUT,
    VENDOR_ID,
    WEIGHTED_SUM,
    describe_answer,
    is_ranked,
    parameter_defaults,
    ranked,
)
from .package import as_request_selection

if TYPE_CHECKING:
    from .runner import Runner


def check_served_definition(r: Runner) -> None:
    rule = "server/capability#served-definition"
    served = r.capability["problemDefinition"]
    # A capability check about a served definition names it (conformance, Layers).
    ref = r.definition_ref
    if r.package is None:
        r.not_tested(
            "served-definition",
            CAPABILITY,
            rule,
            f"no package for {served['id']} {served['version']} (--definition)",
            ref,
        )
        return
    definition = r.package.definition
    problems = []
    if served["digest"]["sha256"] != r.package.digest:
        what = "its lock's RFC 8785 SHA-256" if r.package.lock else "the SHA-256 of its definition.json"
        problems.append(
            f"the served digest {served['digest']['sha256']} is not the definition's, {what}: {r.package.digest}"
        )
    for name in ("inputSchema", "solutionSchema"):
        if served[name] != definition[name]:
            problems.append(f"the served {name} differs from the definition's")
    r.verdict("served-definition", CAPABILITY, rule, problems, "the served schemas and digest are the package's", ref)


def _listed_lock_problems(capability: dict, served: dict) -> list[str]:
    """The described version's entry in `problemDefinitions` carries the same lock as `problemDefinition.lock`
    (capability, Served definition: "with `lock` as `problemDefinition.lock` gives it")."""
    entry = next(
        (
            e
            for e in capability.get("problemDefinitions") or []
            if isinstance(e, dict) and (e.get("id"), e.get("version")) == (served["id"], served["version"])
        ),
        None,
    )
    if entry is None or "lock" not in entry:
        return []  # served-versions and core-messages report a missing entry or field
    if entry["lock"] != served.get("lock"):
        return ["the problemDefinitions entry for the described version has another lock than problemDefinition"]
    return []


def check_combined_objective_forms(r: Runner) -> None:
    """The capability's `combinedObjectiveForms` are forms the definition offers: `weighted_sum` and `lexicographic`
    for one assembled from a lock, and any form a required extension of its lock adds; for one written whole, the
    form its `combinedObjective` names (capability, Combined objective forms)."""
    check_id, rule, ref = "combined-objective-forms", "server/capability#combined-objective-forms", r.definition_ref
    listed = r.combined_forms
    if r.package is None:
        r.not_tested(
            check_id, CAPABILITY, rule, f"needs the package for {ref['id']} {ref['version']} (--definition)", ref
        )
        return
    offered = r.package.combined_forms
    problems = [
        f"lists {form}, which the definition does not offer ({', '.join(offered)})"
        for form in listed
        if form not in offered
    ]
    if len(set(listed)) != len(listed):
        problems.append("lists a form twice")
    r.verdict(check_id, CAPABILITY, rule, problems, f"the forms listed, {', '.join(listed)}, are the definition's", ref)


def check_served_lock(r: Runner) -> None:
    """The served lock is the definition's lock as published, and its RFC 8785 SHA-256 is the served digest; a
    definition published without a lock is served with a null lock (capability, Served definition; conformance,
    Capability)."""
    check_id, rule = "served-lock", "server/capability#served-definition"
    served, ref = r.capability["problemDefinition"], r.definition_ref
    lock = served.get("lock")
    if lock is None:
        if r.package is None:
            r.not_tested(
                check_id,
                CAPABILITY,
                rule,
                "the lock is null, which only a definition published without a lock has; without the package "
                f"for {ref['id']} {ref['version']} (--definition), the runner cannot tell",
                ref,
            )
            return
        problems = [] if r.package.lock is None else ["the lock is null, yet the definition is assembled from a lock"]
        r.verdict(check_id, CAPABILITY, rule, problems, "the definition has no lock, and none is served", ref)
        return
    problems = []
    try:
        found = canonical.sha256(lock)
    except canonical.NotCanonical as exc:
        found = None
        problems.append(f"the served lock has no RFC 8785 form: {exc}")
    if found is not None and found != served["digest"]["sha256"]:
        problems.append(f"the served lock's RFC 8785 SHA-256 is {found}, not the served digest")
    if (lock.get("id"), lock.get("version")) != (served["id"], served["version"]):
        problems.append(f"the served lock is the lock of {lock.get('id')} {lock.get('version')}")
    if r.package is not None:
        if r.package.lock is None:
            problems.append("a lock is served, yet the definition is published without one")
        elif lock != r.package.lock:
            problems.append("the served lock is not the definition's lock.json")
    problems += _listed_lock_problems(r.capability, served)
    r.verdict(
        check_id,
        CAPABILITY,
        rule,
        problems,
        "the served lock's RFC 8785 SHA-256 is the served digest"
        + (", and the lock is the definition's" if r.package else " (without the package, its pins were not compared)"),
        ref,
    )


def check_capability_schemas(r: Runner) -> None:
    cap = r.capability
    problems = []
    for name in ("selectionSchema", "solveParametersSchema"):
        if why := schema.is_valid_schema(cap[name]):
            problems.append(f"{name} is not a valid JSON Schema: {why}")
        elif refs := schema.external_refs(cap[name]):
            problems.append(f"{name} is not standalone: it refers to {', '.join(refs)}")
    if not problems:
        problems += [
            f"suggestedSelection: {e}" for e in schema.schema_errors(cap["selectionSchema"], cap["suggestedSelection"])
        ]
        problems += [
            f"solveParametersSchema rejects {{}}: {e}" for e in schema.schema_errors(cap["solveParametersSchema"], {})
        ]
    for kind in ("objectives", "constraints"):
        for d in cap[kind]:
            if why := schema.is_valid_schema(d["parametersSchema"]):
                problems.append(f"{kind} {d['id']}: parametersSchema is not a valid JSON Schema: {why}")
            elif refs := schema.external_refs(d["parametersSchema"]):
                problems.append(f"{kind} {d['id']}: parametersSchema refers to {', '.join(refs)}")
    r.verdict(
        "capability-schemas",
        CAPABILITY,
        "server/capability#selection-schema",
        problems,
        "the selection and solve parameter schemas are standalone, the suggested selection satisfies its schema, "
        "and {} satisfies the solve parameters schema",
    )


def check_declarations(r: Runner) -> None:
    cap = r.capability
    definition = r.package.definition if r.package else None
    problems = []
    for kind in ("objectives", "constraints"):
        for d in cap[kind]:
            own = definition and next((x for x in definition[kind] if x["id"] == d["id"]), None)
            if own:
                if "definition" in d:
                    problems.append(f"{kind} {d['id']} is the definition's, yet carries its own definition")
                if kind == "objectives" and d["direction"] != own["direction"]:
                    problems.append(
                        f"objective {d['id']}: direction {d['direction']}, the definition's is {own['direction']}"
                    )
                for name, value in parameter_defaults(d["parametersSchema"]).items():
                    wanted = parameter_defaults(own["parametersSchema"]).get(name)
                    if wanted != value:
                        problems.append(
                            f"{kind} {d['id']}: parameter {name} defaults to {json.dumps(value)}, "
                            f"the definition's default is {json.dumps(wanted)}"
                        )
            elif VENDOR_ID.match(d["id"]):
                if not d.get("definition"):
                    problems.append(f"{kind} {d['id']} is the server's own but has no definition")
            elif definition is not None:
                problems.append(f"{kind} {d['id']} is neither the definition's nor vendor-prefixed")
            elif "definition" in d:
                problems.append(f"{kind} {d['id']} carries a definition but is not vendor-prefixed")
    for m in cap["metrics"]:
        if not VENDOR_ID.match(m["id"]):
            problems.append(f"metric {m['id']} is not vendor-prefixed; the definition's metrics are not listed")
    known = {e["field"]: {v["value"] for v in e["knownValues"]} for e in (definition or {}).get("openEnums", [])}
    for enum in cap["openEnums"]:
        for value in enum["values"]:
            if definition is not None and value["value"] in known.get(enum["field"], set()):
                continue
            if not VENDOR_ID.match(value["value"]) or not value.get("definition"):
                problems.append(
                    f"open enum {enum['field']}: {value['value']} is not the definition's, "
                    "so it needs a vendor prefix and a definition"
                )
    r.verdict(
        "declarations",
        CAPABILITY,
        "server/capability#objectives-and-constraints-the-definition-does-not-define",
        problems,
        "every declared objective, constraint, metric and open enum value is the definition's or the server's "
        "own, vendor-prefixed and defined" + ("" if definition else " (without the package, by their IDs only)"),
    )


def check_selections(r: Runner) -> None:
    cap = r.capability
    reply = r.input_schema_for(cap["suggestedSelection"])
    accepted = reply.kind == "GetInputSchemaResult" and reply.message.get("valid") is True
    r.verdict(
        "suggested-selection-accepted",
        CAPABILITY,
        "server/capability#using-a-capability",
        [] if accepted else [f"get input schema for the suggested selection answered {describe_answer(reply)}"],
        "the server accepts its own suggested selection",
    )

    rule = "server/input-schema#error-handling"
    found = r.any_valid_input()
    ranks = r.ranks_needed
    undeclared = {
        "rejects-undeclared-objective": _with(
            cap["suggestedSelection"],
            "objectives",
            ranked({"id": "org.example/undeclared", "weight": 1}, "objectives", ranks),
        ),
        "rejects-undeclared-constraint": _with(
            cap["suggestedSelection"], "constraints", {"id": "org.example/undeclared", "hardness": "hard"}
        ),
    }
    for check_id, selection in undeclared.items():
        # An ID the server does not offer has one issue path: UNSUPPORTED_SELECTION at the ID,
        # /{objectives|constraints}/{i}/id (input-schema, Error handling; problem-definitions, Responses that are
        # not valid).
        kind = "objectives" if check_id.endswith("objective") else "constraints"
        at = f"/{kind}/{len(selection[kind]) - 1}/id"
        r.verdict(
            check_id,
            CAPABILITY,
            rule,
            unsupported(r, selection, found, at),
            f"the selection was refused with UNSUPPORTED_SELECTION at {at}",
        )

    wrong = []
    for d in cap["constraints"]:
        missing = {"hard", "soft"} - set(d["supportedHardness"])
        parameters = _sendable_parameters(d, cap["suggestedSelection"]["constraints"])
        for hardness in missing:
            # Parameters the schema accepts, so the hardness is the one reason to refuse; without them the
            # instance is still sent: any refusal is then an UNSUPPORTED_SELECTION too.
            instance = _instance(d["id"], hardness, parameters or {}, ranks)
            wrong.append(_alone(cap["suggestedSelection"], instance))
    if not wrong:
        r.not_applicable("rejects-unsupported-hardness", CAPABILITY, rule, "every constraint supports hard and soft")
    else:
        problems = [p for selection in wrong for p in unsupported(r, selection, None)]
        r.verdict(
            "rejects-unsupported-hardness",
            CAPABILITY,
            rule,
            problems,
            f"{len(wrong)} selections with an undeclared hardness were refused",
        )

    # Each variant must be one a client could send: an instance carries parameters its parametersSchema accepts,
    # taken from the suggested selection's instance of the same objective or constraint, or else built from the
    # schema's defaults. A variant with no such parameters cannot be sent and is left out.
    candidates = []
    unbuildable = []
    suggested = cap["suggestedSelection"]
    for d in cap["objectives"]:
        if not any(o["id"] == d["id"] for o in suggested["objectives"]):
            parameters = _sendable_parameters(d, suggested["objectives"])
            if parameters is None:
                unbuildable.append(d["id"])
                continue
            item = {"id": d["id"], "weight": 1} | ({"parameters": parameters} if parameters else {})
            candidates.append(_with(suggested, "objectives", ranked(item, "objectives", ranks)))
    for d in cap["constraints"]:
        parameters = _sendable_parameters(d, suggested["constraints"])
        if parameters is None:
            unbuildable.append(d["id"])
            continue
        for hardness in d["supportedHardness"]:
            candidates.append(_alone(suggested, _instance(d["id"], hardness, parameters, ranks)))
    candidates = [c for c in candidates if not schema.schema_errors(cap["selectionSchema"], c)]
    if not candidates:
        reason = "the selection schema accepts no selection besides the suggested one"
        if unbuildable:
            reason += (
                f"; no parameters could be built for {', '.join(unbuildable)} (required, with no default and not in "
                "the suggested selection)"
            )
        r.not_applicable("declared-selections-accepted", CAPABILITY, "server/capability#using-a-capability", reason)
    else:
        problems = []
        for selection in candidates:
            reply = r.input_schema_for(selection)
            if not (reply.kind == "GetInputSchemaResult" and reply.message.get("valid") is True):
                problems.append(f"{json.dumps(selection)}: {describe_answer(reply)}")
        r.verdict(
            "declared-selections-accepted",
            CAPABILITY,
            "server/capability#using-a-capability",
            problems,
            f"{len(candidates)} selections of declared objectives and constraints within the selection schema "
            "were accepted"
            + (f" ({', '.join(unbuildable)} left out: no parameters could be built)" if unbuildable else ""),
        )


def check_forms_accepted(r: Runner) -> None:
    """The capability's `combinedObjectiveForms` are the forms the server computes, `weighted_sum` for a selection
    without ranks and `lexicographic` for one with ranks (capability, Combined objective forms), and a server MUST
    solve a request whose input and selection have no issues (server/solve, Protocol messages). So one selection the
    server takes, with a case's input, is solved under each form listed. Without this, a server that refuses a form it
    lists only makes the definition's cases of that form not apply."""
    check_id, rule = "combined-objective-forms-accepted", "server/solve#protocol-messages"
    forms = [f for f in r.combined_forms if f in (WEIGHTED_SUM, LEXICOGRAPHIC)]
    # A selection with an objective, which is what most clients rank: the first case's may have none.
    choices = [(i, s) for _, i, own in r.valid_inputs() for s in (own, r.capability["suggestedSelection"])]
    found = next((c for c in choices if c[1]["objectives"] and r.fits(*c)), None) or r.any_fitting_input()
    if found is None:
        why = NEEDS_INPUT if r.any_valid_input() is None else "needs a case input the server's input schema accepts"
        r.not_tested(check_id, CAPABILITY, rule, why)
        return
    input_, selection = found
    problems, tried = [], []
    for form in forms:
        asked = _in_form(selection, form)
        if (LEXICOGRAPHIC if is_ranked(asked) else WEIGHTED_SUM) != form:
            continue  # nothing in the selection takes a rank
        tried.append(form)
        reply, _ = r.solve(r.problem_request("SolveRequest", input_, asked))
        if reply.kind != "SolveResult" or reply.message.get("termination") == "invalid_request":
            problems.append(f"{form} is listed, yet solving {json.dumps(asked)} answered {describe_answer(reply)}")
    r.verdict(
        check_id,
        CAPABILITY,
        rule,
        problems,
        f"a selection combined {' and one combined '.join(tried)} was solved",
        unobserved=None if tried else "no form listed is one the runner can ask for with this selection",
    )


def _in_form(selection: dict, form: str) -> dict:
    """The selection combined with `form`: with a rank on each objective and soft instance, or with none."""
    plain = {
        kind: [{k: v for k, v in item.items() if k not in ("rank", "resolution")} for item in selection[kind]]
        for kind in ("objectives", "constraints")
    }
    return {kind: [ranked(item, kind, form == LEXICOGRAPHIC) for item in items] for kind, items in plain.items()}


def unsupported(r: Runner, selection: dict, found: tuple[dict, dict] | None, at: str | None = None) -> list[str]:
    """Problems unless get input schema, and validate when an input is at hand, refuse the selection with an
    UNSUPPORTED_SELECTION issue (at the path `at`, when given)."""
    problems = []
    where = f" at {at}" if at else ""
    reply = r.input_schema_for(selection)
    if not _refused(reply, at):
        problems.append(
            f"get input schema for {json.dumps(selection)} answered {describe_answer(reply)}, "
            f"expected UNSUPPORTED_SELECTION{where}"
        )
    if found:
        reply = r.call("validate", r.problem_request("ValidateRequest", found[0], selection))
        if not _refused(reply, at):
            problems.append(
                f"validate with {json.dumps(selection)} answered {describe_answer(reply)}, "
                f"expected UNSUPPORTED_SELECTION{where}"
            )
    return problems


def check_budget(r: Runner) -> None:
    rule = "server/capability#budget"
    budget = r.capability["budget"]
    limits = []
    if "maxTimeLimitMs" in budget and budget["maxTimeLimitMs"] < 2147483647:
        limits.append(budget["maxTimeLimitMs"] + 1)
    if budget.get("minTimeLimitMs", 1) > 1:
        limits.append(budget["minTimeLimitMs"] - 1)
    if not limits:
        r.not_applicable("budget-enforced", CAPABILITY, rule, "the server accepts every time limit")
        return
    found = r.any_valid_input()
    if found is None:
        r.not_tested("budget-enforced", CAPABILITY, rule, NEEDS_INPUT)
        return
    operation = "start_solve_job" if r.job_support == "required" else "solve"
    problems = []
    for limit in limits:
        # A time limit outside the budget is an issue in the result, UNSUPPORTED_SELECTION at /budget/timeLimitMs;
        # validate reports it in the same way (capability, Budget).
        for kind, op in (("SolveRequest", operation), ("ValidateRequest", "validate")):
            reply = r.call(op, r.problem_request(kind, *found, budget={"timeLimitMs": limit}))
            answer = reply.message or {}
            if op == "start_solve_job" and answer.get("kind") == "SolveJob":
                done, _ = r.wait(answer)
                answer = ((done.message if done else None) or {}).get("outcome") or {}
            if not any(
                i.get("code") == "UNSUPPORTED_SELECTION" and i.get("path") == "/budget/timeLimitMs"
                for i in answer.get("issues") or []
            ):
                problems.append(
                    f"{op} with a time limit of {limit} ms answered {reply.describe()}, "
                    "expected a result with the issue UNSUPPORTED_SELECTION at /budget/timeLimitMs"
                )
    r.verdict(
        "budget-enforced",
        CAPABILITY,
        rule,
        problems,
        f"time limits of {', '.join(map(str, limits))} ms were reported as issues",
    )


def check_job_support(r: Runner) -> None:
    rule = "server/capability#job-support"
    support = r.job_support
    offered = {
        "forbidden": {"solve": True, "start_solve_job": False, "get_solve_job": False, "cancel_solve_job": False},
        "optional": {"solve": True, "start_solve_job": True, "get_solve_job": True, "cancel_solve_job": True},
        "required": {"solve": False, "start_solve_job": True, "get_solve_job": True, "cancel_solve_job": True},
    }[support]
    found = r.any_valid_input() or ({}, r.capability["suggestedSelection"])
    problems = []
    unseen = []
    for operation, should in offered.items():
        listed = r.binding.offers(operation)
        if listed is not None:
            if listed != should:
                problems.append(f"{operation} is {'not ' if not listed else ''}offered, but jobSupport is {support}")
            continue
        # Over HTTP there is no listing: an operation is offered when an earlier call to it was answered with
        # something other than NOT_FOUND (for the job lookups, a job: an unknown job is NOT_FOUND either way).
        if should:
            if not any(_shows_offered(x, operation) for x in r.binding.replies):
                if operation in ("get_solve_job", "cancel_solve_job"):
                    unseen.append(operation)
                    continue
                message = r.problem_request("SolveRequest", *found)
                reply = r.call(operation, message)
                if reply.failure_code == "NOT_FOUND" or reply.message is None:
                    problems.append(f"{operation}, which jobSupport {support} offers, answered {reply.describe()}")
            continue
        if operation == "solve" or operation == "start_solve_job":
            message = r.problem_request("SolveRequest", *found)
        else:
            kind = "GetJobRequest" if operation == "get_solve_job" else "CancelJobRequest"
            message = {"protocolVersion": schema.PROTOCOL_VERSION, "kind": kind, "jobId": str(uuid.uuid4())}
        reply = r.call(operation, message)
        if reply.failure_code != "NOT_FOUND":
            problems.append(
                f"{operation}, which jobSupport {support} does not offer, answered {reply.describe()}, "
                "expected a Failure NOT_FOUND"
            )
    r.verdict(
        "job-support",
        CAPABILITY,
        rule,
        problems,
        f"the operations offered fit jobSupport {support}",
        unobserved=(
            f"{' and '.join(unseen)} never returned a job, so the runner did not see that jobSupport {support} "
            "offers them (no job was created; see job-lifecycle)"
            if unseen
            else None
        ),
    )


def _shows_offered(reply: Reply, operation: str) -> bool:
    """Whether an answer shows the operation is offered over HTTP: a job for the job lookups, else any message but a
    NOT_FOUND."""
    if reply.operation != operation or reply.message is None or reply.probe:
        return False
    if operation in ("get_solve_job", "cancel_solve_job"):
        return reply.kind == "SolveJob"
    return reply.failure_code != "NOT_FOUND"


def _with(selection: dict, kind: str, item: dict) -> dict:
    result = copy.deepcopy(selection)
    result[kind].append(item)
    return result


def _instance(constraint_id: str, hardness: str, parameters: dict, ranks: bool) -> dict:
    instance: dict = {"id": constraint_id, "hardness": hardness}
    if hardness == "soft":
        instance["weight"] = 1
    if parameters:
        instance["parameters"] = parameters
    return ranked(instance, "constraints", ranks)


def _sendable_parameters(declared: dict, suggested_items: list[dict]) -> dict | None:
    """Parameters for an instance of the declared objective or constraint that its parametersSchema accepts: those
    of the suggested selection's first instance of it, else the schema's defaults (for required parameters too,
    since a default does not satisfy `required`). None when neither is accepted: no sendable instance is known."""
    parameters_schema = declared.get("parametersSchema", {})
    tries = [item.get("parameters") or {} for item in suggested_items if item.get("id") == declared["id"]][:1]
    tries.append(parameter_defaults(parameters_schema))
    for parameters in tries:
        if not schema.schema_errors(parameters_schema, parameters):
            return copy.deepcopy(parameters)
    return None


def _alone(selection: dict, instance: dict) -> dict:
    """The selection with this instance in place of any instance of the same constraint."""
    result = copy.deepcopy(selection)
    result["constraints"] = [c for c in result["constraints"] if c["id"] != instance["id"]] + [instance]
    return result


def _refused(reply: Reply, at: str | None = None) -> bool:
    message = reply.message or {}
    return (
        reply.kind in ("GetInputSchemaResult", "ValidateResult")
        and message.get("valid") is False
        and any(
            i.get("code") == "UNSUPPORTED_SELECTION" and (at is None or i.get("path") == at)
            for i in message.get("issues", [])
        )
    )


VENDOR_KEY = "org.example.conformance/noise"
"""A vendor data key no server declares: data under it changes no answer (problem-definitions, Vendor data)."""
VENDOR_DATA_REF = "https://optimizationcontextprotocol.io/schemas/draft/core.json#/$defs/VendorData"


def _has_slots(input_schema: object) -> bool:
    return VENDOR_DATA_REF in json.dumps(input_schema)


def _with_vendor_data(value: object, accepts) -> object:
    """The input with vendor data on every object its schema still accepts it on."""
    copied = copy.deepcopy(value)
    objects: list[dict] = []

    def walk(v: object) -> None:
        if isinstance(v, dict):
            objects.append(v)
            for item in v.values():
                walk(item)
        elif isinstance(v, list):
            for item in v:
                walk(item)

    walk(copied)
    for obj in objects:
        if "vendorData" in obj:
            continue
        obj["vendorData"] = {VENDOR_KEY: {"note": "ignored by every server", "items": [1, "two", None]}}
        if not accepts(copied):
            del obj["vendorData"]
    return copied


def _sample(json_schema: object) -> object:
    """A simple value for a declared key's schema: its const, first enum value, default or example, or the
    smallest value of its type. The caller checks it against the schema and skips the key when it fails."""
    if not isinstance(json_schema, dict):
        return {}
    for word in ("const", "default"):
        if word in json_schema:
            return copy.deepcopy(json_schema[word])
    if json_schema.get("enum"):
        return copy.deepcopy(json_schema["enum"][0])
    if json_schema.get("examples"):
        return copy.deepcopy(json_schema["examples"][0])
    kind = json_schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), kind[0] if kind else None)
    if kind == "object" or "properties" in json_schema:
        props = json_schema.get("properties", {})
        return {name: _sample(props.get(name, {})) for name in json_schema.get("required", [])}
    if kind == "array":
        return [_sample(json_schema.get("items", {})) for _ in range(json_schema.get("minItems", 0))]
    if kind == "string":
        return "x" * max(1, json_schema.get("minLength", 1))
    if kind in ("integer", "number"):
        return json_schema.get("minimum", json_schema.get("exclusiveMinimum", -1) + 1)
    if kind == "boolean":
        return False
    if kind == "null":
        return None
    return {}


def _objects_at(value: object, pointer: str) -> list[dict]:
    """The objects a declaration's `at` names: a JSON Pointer with `-` for every array item."""
    found = [value]
    for token in [t.replace("~1", "/").replace("~0", "~") for t in pointer.split("/")[1:]] if pointer else []:
        nxt: list = []
        for v in found:
            if token == "-" and isinstance(v, list):
                nxt.extend(v)
            elif isinstance(v, dict) and token in v:
                nxt.append(v[token])
            elif isinstance(v, list) and token.isdigit() and int(token) < len(v):
                nxt.append(v[int(token)])
        found = nxt
    return [v for v in found if isinstance(v, dict)]


_NONE = object()


def _refused_sample(json_schema: object) -> object:
    """A value a declared key's schema refuses: the first of a few plain values of different types that it does not
    accept; _NONE when it accepts them all."""
    for candidate in (None, "not-a-value", -1.5, [], {}, True):
        if schema.schema_errors(json_schema if isinstance(json_schema, dict | bool) else {}, candidate):
            return candidate
    return _NONE


def _with_declared_key(value: object, declaration: dict, sample: object) -> object:
    """The input with a declared key's value at every object its `at` names."""
    copied = copy.deepcopy(value)
    for obj in _objects_at(copied, declaration.get("at", "")):
        obj["vendorData"] = dict(obj.get("vendorData") or {}, **{declaration["key"]: copy.deepcopy(sample)})
    return copied


def _comparable(message: dict | None) -> object:
    """An answer without what differs from call to call."""
    if not isinstance(message, dict):
        return message
    return {k: v for k, v in message.items() if k not in ("solveId",)}


def check_vendor_data(r: Runner) -> None:
    """Vendor data under a key the server does not declare changes nothing: the same request with it gets the same
    answer from validate and evaluate (conformance, Capability)."""
    rule = "problem-definitions#vendor-data"
    ref = r.definition_ref
    if r.package is None:
        r.not_tested("vendor-data-ignored", CAPABILITY, rule, "needs the definition's package (--definition)", ref)
        r.not_tested("vendor-data-unselected", CAPABILITY, rule, "needs the definition's package (--definition)", ref)
        return
    if not _has_slots(r.package.definition["inputSchema"]):
        for check in ("vendor-data-ignored", "vendor-data-unselected"):
            r.not_applicable(check, CAPABILITY, rule, f"{ref['id']} {ref['version']} has no vendor data slots", ref)
        return
    input_schema = r.package.definition["inputSchema"]

    def accepts(candidate: object) -> bool:
        return not schema.schema_errors(input_schema, candidate)

    cases = [c for c in r.package.cases if c.layer == EVALUATION and c.request.get("solution") is not None][:3]
    problems = []
    compared = 0
    for case in cases:
        selection = as_request_selection(case.request["objectives"], case.request["constraints"])
        noisy = _with_vendor_data(case.request["input"], accepts)
        if noisy == case.request["input"]:
            continue
        for kind, operation in (("ValidateRequest", "validate"), ("EvaluateRequest", "evaluate")):
            extra = {"solution": case.request["solution"]} if kind == "EvaluateRequest" else {}
            plain = r.call(operation, r.problem_request(kind, case.request["input"], selection, **extra))
            marked = r.call(operation, r.problem_request(kind, noisy, selection, **extra))
            if plain.message is None or marked.message is None:
                problems.append(f"{case.name}: {operation} answered {plain.describe()} and {marked.describe()}")
            elif _comparable(plain.message) != _comparable(marked.message):
                problems.append(
                    f"{case.name}: {operation} answered differently with vendor data the server does not read"
                )
            else:
                compared += 1
    if not compared and not problems:
        r.not_tested("vendor-data-ignored", CAPABILITY, rule, "no evaluation case with a solution to send again", ref)
    else:
        r.verdict(
            "vendor-data-ignored",
            CAPABILITY,
            rule,
            problems,
            f"{compared} validate and evaluate answers were the same with vendor data under {VENDOR_KEY}",
            ref,
        )
    _check_declared_keys_unselected(r, cases, accepts)


def _check_declared_keys_unselected(r: Runner, cases: list, accepts) -> None:
    """Each declared key, the server's own (capability `vendorData`) or a pinned vendor part's (the definition's
    `vendorData`), sent with a value its schema accepts and with one it refuses in a request that selects none of its
    readers, changes nothing: a key's schema applies only when a reader is selected (capability, Vendor data;
    conformance, Capability)."""
    rule = "server/capability#vendor-data"
    ref = r.definition_ref
    declared = [
        d
        for d in [*r.capability.get("vendorData", []), *r.package.definition.get("vendorData", [])]
        if isinstance(d, dict) and "key" in d
    ]
    if not declared:
        r.not_applicable(
            "vendor-data-unselected", CAPABILITY, rule, "neither the server nor the definition declares a key", ref
        )
        return
    problems: list[str] = []
    compared = 0
    skipped: list[str] = []
    for declaration in declared:
        key_schema = declaration.get("schema", {})
        values = {"accepts": _sample(key_schema), "refuses": _refused_sample(key_schema)}
        if schema.schema_errors(key_schema, values["accepts"]):
            skipped.append(f"{declaration['key']}: no value its schema accepts could be made")
            del values["accepts"]
        if values["refuses"] is _NONE:
            skipped.append(f"{declaration['key']}: no value its schema refuses could be made")
            del values["refuses"]
        readers = set(declaration.get("readBy", []))
        for which, value in values.items():
            for case in cases:
                chosen = {o["id"] for o in case.request["objectives"]} | {c["id"] for c in case.request["constraints"]}
                if chosen & readers:
                    continue
                marked_input = _with_declared_key(case.request["input"], declaration, value)
                if marked_input == case.request["input"] or not accepts(marked_input):
                    continue
                selection = as_request_selection(case.request["objectives"], case.request["constraints"])
                extra = {"solution": case.request["solution"]}
                plain = r.call(
                    "evaluate", r.problem_request("EvaluateRequest", case.request["input"], selection, **extra)
                )
                marked = r.call("evaluate", r.problem_request("EvaluateRequest", marked_input, selection, **extra))
                if plain.message is None or marked.message is None:
                    problems.append(f"{case.name}: evaluate answered {plain.describe()} and {marked.describe()}")
                elif _comparable(plain.message) != _comparable(marked.message):
                    problems.append(
                        f"{case.name}: evaluate changed with {declaration['key']} set to a value its schema "
                        f"{which}, none of its readers selected"
                    )
                else:
                    compared += 1
                break
    if not compared and not problems:
        reason = "; ".join(skipped) or "no evaluation case selects none of a declared key's readers"
        r.not_tested("vendor-data-unselected", CAPABILITY, rule, reason, ref)
        return
    r.verdict(
        "vendor-data-unselected",
        CAPABILITY,
        rule,
        problems,
        f"{compared} evaluate answers were the same with a declared key whose readers were not selected"
        + (f"; not tested: {'; '.join(skipped)}" if skipped else ""),
        ref,
    )
