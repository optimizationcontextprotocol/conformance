"""Capability layer: the solve progress extension (extensions/solve-progress), for a server that lists it.

A solve that asks for the report gets, in its result, the search time, each improving plan with when it was found,
and the bound over time, and, asked for them, the computing resources the search used. The runner solves one valid
input asking without plans and, when the server sends plans, once asking with them, once asking for resources, and
once not asking at all. It checks the report's rules, and measures every plan it includes with the reference
evaluator. The times and resources themselves are the server's claims: no check can see when a plan was found or what
the server ran on, so none is made beyond their order, the time limit and the CPU time the reported cores allow. For a
server that names a seed parameter, a solve that sets it must report that seed in its provenance.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from . import schema
from .common import CAPABILITY, NEEDS_INPUT, extension_entry
from .compare import bound_refuted, within
from .package import PackageError

if TYPE_CHECKING:
    from .runner import Runner

EXTENSION = "io.optimizationcontextprotocol/solve-progress"
EXTENSION_VERSION = "0.3.0"
PAGE = "/extensions/solve-progress"
ASKED_RULE = f"{PAGE}#the-report"
RULES_RULE = f"{PAGE}#the-report"
VERIFIED_RULE = f"{PAGE}#what-a-client-can-check"
DECLARED_RULE = f"{PAGE}#declaring-support"
RESOURCES_RULE = f"{PAGE}#resources"
SEED_RULE = f"{PAGE}#seeds"
CHECKS = (
    ("progress-asked", ASKED_RULE),
    ("progress-rules", RULES_RULE),
    ("progress-plans-verified", VERIFIED_RULE),
    ("progress-declared", DECLARED_RULE),
    ("progress-resources", RESOURCES_RULE),
    ("progress-parameters", SEED_RULE),
)
REPORT_FIELDS = {"timeBasis", "plans", "searchMs", "incumbents", "bounds"}
RESOURCE_FIELDS = {"basis", "cpuMs", "peakMemoryBytes", "hardware"}
SEARCH_STARTS = ("before_model_build", "after_model_build")


def entry_of(message: dict | None, extension_id: str = EXTENSION) -> dict | None:
    return extension_entry(message, extension_id)


def asking(plans: bool, resources: bool = False) -> dict:
    """A request's `extensions`, asking for a report."""
    value = {"plans": plans} | ({"resources": True} if resources else {})
    return {EXTENSION: {"version": EXTENSION_VERSION, "required": False, "value": value}}


def below(a: Any, b: Any, tolerance: dict) -> bool:
    """Whether combined objective or bound a is below b (extensions/solve-progress, The report, Ranked lists): numbers
    by more than the agreement tolerance; lists in lexicographic order, the one whose item is lower at the first item
    where the two differ by more than the tolerance. Two lists compare on the ranks both have: one that equals the other
    on every item both have is not below it, whichever is longer."""
    if _number(a) and _number(b):
        return a < b and not within(a, b, tolerance)
    if isinstance(a, list) and isinstance(b, list):
        for x, y in zip(a, b, strict=False):
            if not (_number(x) and _number(y)):
                return False
            if not within(x, y, tolerance):
                return x < y
    return False


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def rule_problems(request: dict, result: dict, tolerance: dict) -> list[str]:
    """The report's rules for a solved request that asked: its form, its times, its order, its last incumbent and its
    bounds (extensions/solve-progress, The report)."""
    entry = entry_of(result)
    if entry is None:
        return ["the result carries no report"]
    problems = []
    if entry.get("version") != EXTENSION_VERSION or entry.get("required") is not False:
        problems.append(f"the report's entry is not version {EXTENSION_VERSION} with required false")
    v = entry.get("value")
    resources_asked = bool(entry_of(request)["value"].get("resources"))
    fields = REPORT_FIELDS | ({"resources"} if resources_asked else set())
    if not isinstance(v, dict) or set(v) != fields:
        return [*problems, f"the report's fields are not {sorted(fields)}"]
    if v["timeBasis"] != "server_reported":
        problems.append(f"timeBasis is {v['timeBasis']!r}, not 'server_reported'")
    search, limit = v["searchMs"], request["budget"]["timeLimitMs"]
    if not whole(search):
        return [*problems, f"searchMs {search!r} is not whole milliseconds"]
    if search > limit:
        problems.append(f"searchMs {search} is over the time limit {limit} ms")
    if not isinstance(v["incumbents"], list) or not isinstance(v["bounds"], list):
        return [*problems, "incumbents and bounds are not lists"]
    asked = bool(entry_of(request)["value"].get("plans"))
    if not isinstance(v["plans"], bool) or (v["plans"] and not asked):
        problems.append(f"plans is {v['plans']!r}: it is a boolean, true only when the request asked for plans")
    plans = v["plans"] is True
    last_ms, last = 0, None
    for i, inc in enumerate(v["incumbents"]):
        if not isinstance(inc, dict) or set(inc) != {"elapsedMs", "combinedObjective", "solution"}:
            problems.append(f"incumbent {i} is not {{elapsedMs, combinedObjective, solution}}")
            continue
        if not whole(inc["elapsedMs"]) or inc["elapsedMs"] < last_ms or inc["elapsedMs"] > search:
            problems.append(f"incumbent {i} at {inc['elapsedMs']!r} ms is not between the one before and searchMs")
        else:
            last_ms = inc["elapsedMs"]
        if last is not None and below(last, inc["combinedObjective"], tolerance):
            problems.append(f"incumbent {i}'s combined objective {inc['combinedObjective']} is above {last}")
        last = inc["combinedObjective"]
        if (inc["solution"] is not None) != plans:
            problems.append(
                f"incumbent {i} {'lacks' if plans else 'carries'} its plan, and the report's plans is {plans}"
            )
    incumbents = [i for i in v["incumbents"] if isinstance(i, dict) and "combinedObjective" in i]
    if result.get("status") in ("feasible", "optimal"):
        if not incumbents:
            problems.append(f"a {result['status']} result reports no incumbent")
        else:
            final = incumbents[-1]
            if not within(result.get("combinedObjective"), final["combinedObjective"], tolerance):
                problems.append(
                    f"the last incumbent's combined objective {final['combinedObjective']} is not the result's "
                    f"{result.get('combinedObjective')}"
                )
            if (
                plans
                and final.get("solution") is not None
                and _same(final["solution"], result.get("solution")) is False
            ):
                problems.append("the last incumbent's plan is not the plan returned")
    elif incumbents:
        problems.append(f"a result with status {result.get('status')} reports incumbents")
    bound_ms, bound = 0, None
    for i, b in enumerate(v["bounds"]):
        if not isinstance(b, dict) or set(b) != {"elapsedMs", "objectiveBound"}:
            problems.append(f"bound {i} is not {{elapsedMs, objectiveBound}}")
            continue
        if not whole(b["elapsedMs"]) or b["elapsedMs"] < bound_ms or b["elapsedMs"] > search:
            problems.append(f"bound {i} at {b['elapsedMs']!r} ms is not between the one before and searchMs")
        else:
            bound_ms = b["elapsedMs"]
        if bound is not None and below(b["objectiveBound"], bound, tolerance):
            problems.append(f"bound {i}, {b['objectiveBound']}, is below the one before, {bound}")
        bound = b["objectiveBound"]
    returned = result.get("combinedObjective") if result.get("status") in ("feasible", "optimal") else None
    # A bound is a lower bound: not above the plan returned's, item by item under lexicographic, as Core's rule for
    # objectiveBound (server/solve, Ranked objectives, Bound, gap and optimal).
    if bound is not None and returned is not None and bound_refuted(returned, bound, returned, tolerance):
        problems.append(f"the bound {bound} is above the plan returned's combined objective, {returned}")
    final_bound = result.get("objectiveBound")
    if final_bound is None and v["bounds"]:
        problems.append("the report carries bounds and the result's objectiveBound is null")
    if final_bound is not None and bound is not None and not within(final_bound, bound, tolerance):
        problems.append(f"the last bound {bound} is not the result's objectiveBound {final_bound}")
    return problems


def resource_problems(resources: Any, search_ms: Any, wall_ms: float | None = None) -> list[str]:
    """The resources' form, and CPU time no more than the reported cores can spend in the search, and in the call's
    wall-clock time `wall_ms` as the runner measured it (extensions/solve-progress, Resources). Null is checked
    against the declaration by the caller."""
    if not isinstance(resources, dict) or set(resources) != RESOURCE_FIELDS:
        return [f"resources is not {{{', '.join(sorted(RESOURCE_FIELDS))}}}"]
    problems = []
    if resources["basis"] != "server_reported":
        problems.append(f"the resources' basis is {resources['basis']!r}, not 'server_reported'")
    for name, least in (("cpuMs", 0), ("peakMemoryBytes", 0)):
        value = resources[name]
        if value is not None and not (whole(value) and value >= least):
            problems.append(f"{name} {value!r} is not null or a whole number of at least {least}")
    hardware = resources["hardware"]
    if not isinstance(hardware, dict) or set(hardware) != {"cpuModel", "logicalCores"}:
        return [*problems, "hardware is not {cpuModel, logicalCores}"]
    cores, cpu = hardware["logicalCores"], resources["cpuMs"]
    if cores is not None and not (whole(cores) and cores >= 1):
        problems.append(f"logicalCores {cores!r} is not null or a whole number of at least 1")
    elif cores is not None and whole(cpu) and whole(search_ms) and cpu > (search_ms + 1) * cores:
        problems.append(f"cpuMs {cpu} is more than {cores} cores can spend in a {search_ms} ms search")
    elif cores is not None and whole(cpu) and wall_ms is not None and cpu > (wall_ms + 1) * cores:
        problems.append(f"cpuMs {cpu} is more than {cores} cores can spend in the {wall_ms:.0f} ms the call took")
    if hardware["cpuModel"] is not None and (not isinstance(hardware["cpuModel"], str) or not hardware["cpuModel"]):
        problems.append("cpuModel is not null or a name")
    return problems


def declaration_problems(support: Any) -> list[str]:
    """The capability's value: {plans, bounds, resources, seedParameter, threadsParameter[, searchStart]}
    (extensions/solve-progress, Declaring support)."""
    keys = {"plans", "bounds", "resources", "seedParameter", "threadsParameter"}
    if not isinstance(support, dict) or not keys <= set(support) or set(support) - keys - {"searchStart"}:
        return [
            "the capability's value is not {plans, bounds, resources, seedParameter, threadsParameter[, searchStart]}"
        ]
    problems = [f"{k} is not a boolean" for k in ("plans", "bounds", "resources") if not isinstance(support[k], bool)]
    for name in ("seedParameter", "threadsParameter"):
        pointer = support[name]
        if pointer is not None and not (isinstance(pointer, str) and pointer.startswith("/")):
            problems.append(f"{name} {pointer!r} is not null or a JSON Pointer")
    if "searchStart" in support and support["searchStart"] not in SEARCH_STARTS:
        problems.append(f"searchStart {support['searchStart']!r} is not one of {list(SEARCH_STARTS)}")
    return problems


def _tokens(pointer: str) -> list[str]:
    return [t.replace("~1", "/").replace("~0", "~") for t in pointer[1:].split("/")]


def parameter_schema(parameters_schema: Any, pointer: str) -> Any:
    """The schema solveParametersSchema gives the parameter at `pointer`, through `properties`; None without one."""
    found = parameters_schema
    for token in _tokens(pointer):
        if not isinstance(found, dict) or token not in (found.get("properties") or {}):
            return None
        found = found["properties"][token]
    return found


_MISSING = object()


def at_pointer(document: Any, pointer: str) -> Any:
    for token in _tokens(pointer):
        if not isinstance(document, dict) or token not in document:
            return _MISSING
        document = document[token]
    return document


def with_pointer(pointer: str, value: Any) -> dict:
    """solveParameters holding `value` at `pointer` and nothing else."""
    built: Any = value
    for token in reversed(_tokens(pointer)):
        built = {token: built}
    return built


def _same(a: Any, b: Any) -> bool:
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def check_progress(r: Runner) -> None:
    entry = entry_of(r.capability)
    if entry is None:
        for check_id, rule in CHECKS:
            r.not_applicable(check_id, CAPABILITY, rule, "the server does not list the solve progress extension")
        return
    support = entry.get("value") if isinstance(entry.get("value"), dict) else {}
    sends_plans = support.get("plans") is True
    _check_seed(r, entry, support)
    found = _input_with_a_plan(r, sends_plans)
    if found is None:
        for check_id, rule in CHECKS:
            if check_id != "progress-parameters":  # judged above, on its own input
                r.not_tested(check_id, CAPABILITY, rule, NEEDS_INPUT)
        return
    input_, selection = found

    # A solve not asking has no report; one asking has one.
    plain = r.problem_request("SolveRequest", input_, selection)
    plain_reply, _ = r.solve(plain)
    without = r.problem_request("SolveRequest", input_, selection, extensions=asking(False))
    without_reply, without_ms = timed(r, without)
    problems, unobserved = [], None
    if plain_reply.kind != "SolveResult" or without_reply.kind != "SolveResult":
        unobserved = f"a solve answered {plain_reply.describe()} and {without_reply.describe()}"
    else:
        if entry_of(plain_reply.message):
            problems.append("a solve that did not ask carries a solve progress report")
        if without_reply.message.get("termination") != "invalid_request" and not entry_of(without_reply.message):
            problems.append("a solve that asked carries no report")
    r.verdict(
        "progress-asked",
        CAPABILITY,
        ASKED_RULE,
        problems,
        "a solve carries a report exactly when it asks for one",
        unobserved=unobserved,
    )

    # The rules, on the report without plans and, from a server that sends them, with plans.
    runs = [(without, without_reply)]
    walls = [without_ms]
    if sends_plans:
        with_plans = r.problem_request("SolveRequest", input_, selection, extensions=asking(True))
        reply, wall = timed(r, with_plans)
        runs.append((with_plans, reply))
        walls.append(wall)
    tolerance = r.package.tolerance_of_combined() if r.package else {"absolute": 1e-9, "relative": 1e-9}
    problems, solved = [], 0
    for (request, reply), wall in zip(runs, walls, strict=True):
        if reply.kind != "SolveResult" or reply.message.get("termination") == "invalid_request":
            continue
        solved += 1
        asked = "with plans" if entry_of(request)["value"]["plans"] else "without plans"
        problems += [f"{asked}: {p}" for p in rule_problems(request, reply.message, tolerance)]
        search = ((entry_of(reply.message) or {}).get("value") or {}).get("searchMs")
        if whole(search) and search > wall + 1:
            problems.append(
                f"{asked}: searchMs {search} is more than the {wall:.0f} ms the call took, by the runner's clock"
            )
    r.verdict(
        "progress-rules",
        CAPABILITY,
        RULES_RULE,
        problems,
        f"{solved} report(s) keep the rules: times in order within searchMs, the time limit and the call's wall-clock "
        "time, incumbents never rising, the last one the plan returned, bounds never falling and not above it",
        unobserved=None if solved else "no solve asking for a report was solved",
    )

    # Every plan included, measured with the reference evaluator.
    if not sends_plans:
        r.not_applicable("progress-plans-verified", CAPABILITY, VERIFIED_RULE, "the server sends no plans")
    else:
        _check_plans(r, *runs[-1], input_)

    # The report keeps the capability's declarations: plans sent when declared and asked for, no bounds when declared
    # none.
    problems, seen = [], 0
    for request, reply in runs:
        value = (entry_of(reply.message) if reply.kind == "SolveResult" else None) or {}
        value = value.get("value") if isinstance(value.get("value"), dict) else None
        if value is None:
            continue
        seen += 1
        if entry_of(request)["value"]["plans"] and sends_plans and value.get("plans") is not True:
            problems.append("asked for plans, a server that declares plans: true sent none")
        if support.get("bounds") is False and value.get("bounds"):
            problems.append("a server that declares bounds: false reported bounds")
    problems = declaration_problems(entry.get("value")) + problems
    r.verdict(
        "progress-declared",
        CAPABILITY,
        DECLARED_RULE,
        problems,
        f"the declarations are well formed, and the reports keep the declared plans: {support.get('plans')} and "
        f"bounds: {support.get('bounds')}",
        unobserved=None if seen else "no report to compare with the declaration",
    )

    # Resources: there exactly when asked, null exactly when the server declares it does not report them.
    asked = r.problem_request("SolveRequest", input_, selection, extensions=asking(False, resources=True))
    reply, wall = timed(r, asked)
    problems, unobserved = [], None
    if reply.kind != "SolveResult" or reply.message.get("termination") == "invalid_request":
        unobserved = f"a solve asking for resources answered {reply.describe()}"
    else:
        value = (entry_of(reply.message) or {}).get("value")
        if not isinstance(value, dict) or "resources" not in value:
            problems.append("a solve that asked for resources has none in its report")
        elif value["resources"] is None:
            if support.get("resources") is True:
                problems.append("a server that declares resources: true answered resources: null")
        elif support.get("resources") is False:
            problems.append("a server that declares resources: false reported resources")
        else:
            problems += resource_problems(value["resources"], value.get("searchMs"), wall)
        for _request, other in runs:  # asked without resources, a report has none
            other_value = (entry_of(other.message) if other.kind == "SolveResult" else None) or {}
            if isinstance(other_value.get("value"), dict) and "resources" in other_value["value"]:
                problems.append("a report not asked for resources carries them")
    r.verdict(
        "progress-resources",
        CAPABILITY,
        RESOURCES_RULE,
        problems,
        f"resources come exactly when asked, as declared (resources: {support.get('resources')}), in their form, "
        "with CPU time the reported cores can spend in the search and in the call",
        unobserved=unobserved,
    )


def timed(r: Runner, request: dict) -> tuple[Any, float]:
    """A solve's reply and the call's wall-clock time in milliseconds, by the runner's clock: from sending it to
    receiving its answer (for a job, to seeing it done)."""
    started = time.monotonic()
    reply, _ = r.solve(request)
    return reply, (time.monotonic() - started) * 1000


def _check_seed(r: Runner, entry: dict, support: dict) -> None:
    """A declared seed parameter is an integer a client can set, and a solve that sets it reports it in provenance
    (extensions/solve-progress, Seeds)."""
    check_id = "progress-parameters"
    pointer = support.get("seedParameter")
    threads = support.get("threadsParameter")
    threads_problems = []
    if isinstance(threads, str) and threads.startswith("/"):
        declared = parameter_schema((r.capability or {}).get("solveParametersSchema"), threads)
        fixed = isinstance(declared, dict) and isinstance(declared.get("const"), int)
        if not isinstance(declared, dict) or not (fixed or declared.get("type") == "integer"):
            threads_problems.append(
                f"threadsParameter {threads} is not declared in solveParametersSchema as an integer"
            )
    named_threads = isinstance(threads, str) and threads.startswith("/") and not threads_problems
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        if threads_problems:
            r.verdict(check_id, CAPABILITY, SEED_RULE, threads_problems, "")
        elif not named_threads:
            r.not_applicable(check_id, CAPABILITY, SEED_RULE, "the server names no seed or threads parameter")
        else:
            found = r.any_fitting_input()
            if found is None:
                r.not_tested(check_id, CAPABILITY, SEED_RULE, NEEDS_INPUT)
                return
            reply, _ = r.solve(r.problem_request("SolveRequest", *found))
            count = at_pointer(((reply.message or {}).get("provenance") or {}).get("solveParameters"), threads)
            problems = (
                []
                if whole(count) and count >= 1
                else [f"provenance.solveParameters has no number of threads at {threads}"]
            )
            r.verdict(
                check_id,
                CAPABILITY,
                SEED_RULE,
                problems if reply.kind == "SolveResult" else [f"a plain solve answered {reply.describe()}"],
                f"{threads} is an integer solve parameter, and a result reports it",
            )
        return
    declared = parameter_schema((r.capability or {}).get("solveParametersSchema"), pointer)
    if not isinstance(declared, dict) or "const" in declared or declared.get("type") != "integer":
        r.verdict(
            check_id,
            CAPABILITY,
            SEED_RULE,
            [f"seedParameter {pointer} is not declared in solveParametersSchema as an integer a client can set"],
            "",
        )
        return
    seed = next((s for s in (7, 1, 0) if not schema.schema_errors(declared, s) and s != declared.get("default")), None)
    found = r.any_fitting_input()
    if seed is None or found is None:
        reason = "no seed the parameter's schema accepts" if seed is None else NEEDS_INPUT
        r.not_tested(check_id, CAPABILITY, SEED_RULE, reason)
        return
    input_, selection = found
    request = r.problem_request("SolveRequest", input_, selection, solveParameters=with_pointer(pointer, seed))
    reply, _ = r.solve(request)
    if reply.kind != "SolveResult" or reply.message.get("termination") == "invalid_request":
        r.verdict(
            check_id,
            CAPABILITY,
            SEED_RULE,
            [f"a solve that set the seed {seed} at {pointer} answered {reply.describe()}"],
            "",
        )
        return
    used = at_pointer((reply.message.get("provenance") or {}).get("solveParameters"), pointer)
    problems = list(threads_problems)
    if named_threads:
        count = at_pointer((reply.message.get("provenance") or {}).get("solveParameters"), threads)
        if count is _MISSING or not whole(count) or count < 1:
            problems.append(f"provenance.solveParameters has no number of threads at {threads}")
    if used is _MISSING:
        problems.append(f"provenance.solveParameters has no seed at {pointer}")
    elif used != seed:
        problems.append(f"the request set the seed {seed} and provenance reports {used!r}")
    r.verdict(
        check_id,
        CAPABILITY,
        SEED_RULE,
        problems,
        f"{pointer} is an integer a client can set, and a solve that set it to {seed} reports that seed",
    )


def _input_with_a_plan(r: Runner, plans: bool, tries: int = 6) -> tuple[dict, dict] | None:
    """A valid input the server accepts whose solve, asking for a report, returns a feasible plan, so that the report
    has incumbents to check; else the first fitting input; None without one. At most `tries` inputs are solved."""
    fitting = [(i, s) for _, i, s in r.valid_inputs() if r.fits(i, s)][:tries]
    for input_, selection in fitting:
        reply, _ = r.solve(r.problem_request("SolveRequest", input_, selection, extensions=asking(plans)))
        if reply.kind == "SolveResult" and reply.message.get("status") in ("feasible", "optimal"):
            return input_, selection
    return fitting[0] if fitting else r.any_fitting_input()


def _check_plans(r: Runner, request: dict, reply: Any, input_: dict) -> None:
    check_id = "progress-plans-verified"
    if r.package is None:
        r.not_tested(check_id, CAPABILITY, VERIFIED_RULE, NEEDS_INPUT)
        return
    if reply.kind != "SolveResult":
        r.not_tested(check_id, CAPABILITY, VERIFIED_RULE, f"solving with plans answered {reply.describe()}")
        return
    value = (entry_of(reply.message) or {}).get("value")
    incumbents = [i for i in (value or {}).get("incumbents", []) if isinstance(i, dict) and i.get("solution")]
    if not incumbents:
        r.not_tested(check_id, CAPABILITY, VERIFIED_RULE, "the report includes no plan to measure")
        return
    applied = reply.message.get("appliedSelection") or {}
    problems = []
    for n, inc in enumerate(incumbents):
        try:
            truth = r.package.evaluate(
                {
                    "input": input_,
                    "objectives": applied.get("objectives", []),
                    "constraints": applied.get("constraints", []),
                    "solution": inc["solution"],
                }
            )
        except PackageError as exc:
            r.not_tested(check_id, CAPABILITY, VERIFIED_RULE, str(exc))
            return
        if not truth["valid"]:
            problems.append(f"incumbent {n}'s plan breaks the definition's rules")
            continue
        for instance, measured in zip(applied.get("constraints", []), truth["constraints"], strict=False):
            if instance["hardness"] == "hard" and (measured["violation"] or 0) > r.package.satisfied_within(
                instance["id"]
            ):
                problems.append(f"incumbent {n}'s plan breaks hard instance {instance['instanceId']}")
        tolerance = r.package.tolerance_of_combined(truth["combinedObjective"])
        if not within(truth["combinedObjective"], inc["combinedObjective"], tolerance):
            problems.append(
                f"incumbent {n}'s combined objective is {inc['combinedObjective']}, the evaluator's "
                f"{truth['combinedObjective']}"
            )
    r.verdict(
        check_id,
        CAPABILITY,
        VERIFIED_RULE,
        problems,
        f"each of the {len(incumbents)} plan(s) included keeps every rule and hard instance, with the combined "
        "objective reported",
    )
