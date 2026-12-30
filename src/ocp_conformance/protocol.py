"""Protocol layer: the capability, calls that must be refused, versions, solve jobs, and rules every answer keeps."""

from __future__ import annotations

import copy
import json
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

from . import canonical, schema
from .binding import RESULT_KIND, Reply
from .common import (
    CAPABILITY,
    LEXICOGRAPHIC,
    NEEDS_INPUT,
    PROTOCOL,
    WEIGHTED_SUM,
    describe_answer,
    parameter_defaults,
    ranked,
)
from .compare import bound_refuted, optimality_report_problems, related
from .limits import by_reference, is_reference

if TYPE_CHECKING:
    from .runner import Runner

TRACEBACK = re.compile(r"Traceback \(most recent call last\)|File \"[^\"]+\", line \d+|^\s+at \S+\(.*:\d+", re.M)


def check_capability(r: Runner) -> None:
    reply = r.call("get_capability", None)
    if reply.unreachable:
        r.report.unreachable = reply.problem
    problems = []
    if reply.kind != "GetCapabilityResult":
        problems.append(f"get capability answered {reply.describe()}")
    else:
        problems += schema.core_errors("GetCapabilityResult", reply.message)
    if not problems:
        r.capability = reply.message
        r.report.implementation = dict(reply.message["serverInfo"])
        # A server may serve several versions and describe the first by default (capability, Served definition):
        # check the version it describes when the suite has its package; else a served version the suite has a
        # package for, asking for its capability by name. One version per run: give one package to check another.
        served = {(v["id"], v["version"]) for v in reply.message["problemDefinitions"]}
        held = [p.reference for p in r.packages if (p.reference["id"], p.reference["version"]) in served]
        wanted = r.definition_ref if r.definition_ref in held else next(iter(held), None)
        if wanted is not None and wanted != r.definition_ref:
            named = r.call(
                "get_capability",
                {
                    "protocolVersion": schema.PROTOCOL_VERSION,
                    "kind": "GetCapabilityRequest",
                    "problemDefinition": wanted,
                },
            )
            if named.kind == "GetCapabilityResult" and not schema.core_errors("GetCapabilityResult", named.message):
                r.capability = named.message
            else:
                problems.append(f"get capability for {wanted['id']} {wanted['version']} answered {named.describe()}")
        r.report.problem_definitions = [r.definition_ref]
    r.verdict(
        "capability",
        PROTOCOL,
        "server/capability#protocol-messages",
        problems,
        "get capability returned a valid GetCapabilityResult",
    )


def check_rejections(r: Runner) -> None:
    base = r.selection_request()
    fmt = "basic#message-format"
    r.expect_failure(
        "rejects-unknown-field",
        PROTOCOL,
        fmt,
        r.call("get_input_schema", base | {"unexpectedField": True}),
        {"INVALID_REQUEST"},
        "for a request with a field Core does not define",
    )
    big = 2**53 + 1
    probe = {"org.example/probe": {"version": "1.0.0", "required": False, "value": big}}
    r.expect_failure(
        "rejects-large-integer",
        PROTOCOL,
        fmt,
        r.call("get_input_schema", base | {"extensions": probe}),
        {"INVALID_REQUEST"},
        f"for a request holding the integer {big}",
    )
    _check_solve_id_text(r)
    _check_member_name_text(r)
    r.expect_failure(
        "rejects-wrong-kind",
        PROTOCOL,
        "basic#requests",
        r.call("get_input_schema", base | {"kind": "ValidateRequest"}),
        {"INVALID_REQUEST"},
        "for a ValidateRequest sent to get input schema",
    )
    rule = "basic/selection#selected-objectives-and-constraints"
    ranks = r.ranks_needed
    # A repeated objective or instance ID is DUPLICATE_ID at the second item (basic/selection, Selected objectives and
    # constraints), here always index 1.
    if base["objectives"] or r.capability["objectives"]:
        first = (
            base["objectives"][0]
            if base["objectives"]
            else ranked({"id": r.capability["objectives"][0]["id"], "weight": 1}, "objectives", ranks)
        )
        twice = base | {"objectives": [first, copy.deepcopy(first)]}
        r.expect_issue(
            "rejects-duplicate-objective",
            PROTOCOL,
            rule,
            r.call("get_input_schema", twice),
            "DUPLICATE_ID",
            "for a selection with one objective twice",
            at="/objectives/1",
        )
    else:
        r.not_applicable("rejects-duplicate-objective", PROTOCOL, rule, "the server declares no objective")
    constraint = base["constraints"][0] if base["constraints"] else _any_instance(r.capability, ranks)
    if constraint:
        twice = base | {"constraints": [constraint, copy.deepcopy(constraint)]}
        r.expect_issue(
            "rejects-duplicate-instance-id",
            PROTOCOL,
            rule,
            r.call("get_input_schema", twice),
            "DUPLICATE_ID",
            "for two constraint instances with the same ID",
            at="/constraints/1",
        )
    else:
        r.not_applicable("rejects-duplicate-instance-id", PROTOCOL, rule, "the server declares no constraint")
    required = {"org.example/not-supported": {"version": "1.0.0", "required": True, "value": {}}}
    r.expect_failure(
        "rejects-unknown-required-extension",
        PROTOCOL,
        "basic/extensions#extension-objects",
        r.call("get_input_schema", base | {"extensions": required}),
        {"UNSUPPORTED_EXTENSION"},
        "for a request that requires an extension the server does not list",
    )
    check_misplaced_rank(r, base)


def check_misplaced_rank(r: Runner, base: dict) -> None:
    """A rank mistake gets one issue at one path (basic/selection, Selected objectives and constraints, the table of
    rank mistakes). From the suggested selection the runner sends:

    - when the server computes the weighted sum: a selection without ranks that gives an objective a `resolution`,
      refused with UNSUPPORTED_SELECTION at that field, `/objectives/0/resolution`;
    - when the server lists `lexicographic`: a ranked selection whose first objective has a rank and no resolution,
      refused with UNSUPPORTED_SELECTION at the item, `/objectives/0`;
    - when it does not: a ranked selection, refused with UNSUPPORTED_SELECTION at its first rank,
      `/objectives/0/rank`;
    - a hard instance with a rank, which breaks Core's schema: a Failure INVALID_REQUEST at the item,
      `/constraints/{i}`, where a JSON Schema validator reports a member its object does not allow.

    Paths are compared exactly but for the Failure's: an issue of an INVALID_REQUEST failure for a place where the
    message breaks Core's schema carries INVALID_DATA, and its path matches when one contains the other, such as
    `/constraints/{i}` and `/constraints/{i}/rank`. A failure's `issues` may be empty; when it lists any, each is
    compared so (conformance, How checks are judged)."""
    check_id, rule = "rejects-misplaced-rank", "basic/selection#selected-objectives-and-constraints"
    forms = r.combined_forms
    if not forms:
        r.not_tested(check_id, PROTOCOL, rule, "the capability lists no combinedObjectiveForms")
        return
    objectives = base["objectives"] or [{"id": d["id"], "weight": 1} for d in r.capability["objectives"][:1]]
    if not objectives:
        r.not_applicable(check_id, PROTOCOL, rule, "the server declares no objective")
        return
    unranked = [{k: v for k, v in o.items() if k not in ("rank", "resolution")} for o in objectives]
    unranked_constraints = [{k: v for k, v in c.items() if k != "rank"} for c in base["constraints"]]
    all_ranked = [ranked(o, "objectives", True) for o in unranked]
    ranked_constraints = [ranked(c, "constraints", True) for c in unranked_constraints]
    probes: list[tuple[str, dict, str]] = []
    if WEIGHTED_SUM in forms:
        first = unranked[0] | {"resolution": 0}
        selection = {"objectives": [first, *unranked[1:]], "constraints": unranked_constraints}
        probes.append(
            ("a selection without ranks that gives an objective a resolution", selection, "/objectives/0/resolution")
        )
    if LEXICOGRAPHIC in forms:
        first = {k: v for k, v in all_ranked[0].items() if k != "resolution"}
        selection = {"objectives": [first, *all_ranked[1:]], "constraints": ranked_constraints}
        probes.append(("a ranked selection whose objective has no resolution", selection, "/objectives/0"))
    else:
        selection = {"objectives": all_ranked, "constraints": ranked_constraints}
        probes.append(("a ranked selection, to a server without lexicographic", selection, "/objectives/0/rank"))
    problems = []
    for what, selection, at in probes:
        reply = r.call("get_input_schema", base | selection)
        issues = (reply.message or {}).get("issues") if reply.kind == "GetInputSchemaResult" else None
        found = (reply.message or {}).get("valid") is False and any(
            isinstance(i, dict) and i.get("code") == "UNSUPPORTED_SELECTION" and i.get("path") == at
            for i in issues or []
        )
        if not found:
            problems.append(
                f"for {what}, the server answered {describe_answer(reply)}, expected UNSUPPORTED_SELECTION at {at}"
            )
    hard = next((i for i, c in enumerate(base["constraints"]) if c.get("hardness") == "hard"), None)
    if hard is not None:
        constraints = copy.deepcopy(base["constraints"])
        constraints[hard]["rank"] = 1
        reply = r.call("get_input_schema", base | {"constraints": constraints})
        at = f"/constraints/{hard}"
        listed = ((reply.message or {}).get("error") or {}).get("issues") if reply.failure_code else None
        if reply.failure_code != "INVALID_REQUEST":
            problems.append(
                f"for a hard instance with a rank, the server answered {reply.describe()}, "
                "expected a Failure INVALID_REQUEST"
            )
        elif elsewhere := [
            f"{i.get('code')} at {i.get('path')}" if isinstance(i, dict) else repr(i)
            for i in listed or []
            if not (
                isinstance(i, dict)
                and i.get("code") == "INVALID_DATA"
                and isinstance(i.get("path"), str)
                and related(i["path"], at)
            )
        ]:
            problems.append(
                f"for a hard instance with a rank, the Failure lists {', '.join(elsewhere)}, expected INVALID_DATA at "
                f"{at} or a path that contains it or that it contains"
            )
    asked = len(probes) + (hard is not None)
    r.verdict(
        check_id, PROTOCOL, rule, problems, f"the {asked} rank mistakes sent were each refused where the table says"
    )


def _check_solve_id_text(r: Runner) -> None:
    """A string with a surrogate or a noncharacter is refused wherever it stands, on every binding (basic, Message
    format). The solve ID is the string a server keeps, looks jobs up by and sends back, so it is where one that got
    in does harm. The Failure cannot carry it: its `solveId` is null."""
    texts = _invalid_texts(r)
    found = r.any_valid_input() or ({}, r.capability["suggestedSelection"])
    solve = "start_solve_job" if r.job_support == "required" else "solve"
    problems = []
    for what, solve_id in texts.items():
        for operation, kind in (("validate", "ValidateRequest"), (solve, "SolveRequest")):
            request = r.problem_request(kind, *found, solveId=solve_id)
            reply = r.binding.send_body(operation, json.dumps(request).encode())
            where = f"for a {kind} whose solveId holds {what}, the server answered {reply.describe()}"
            if reply.failure_code != "INVALID_REQUEST":
                problems.append(f"{where}, expected a Failure INVALID_REQUEST")
            elif reply.message.get("solveId") is not None:
                problems.append(f"{where} whose solveId is not null")
    r.verdict(
        "rejects-invalid-solve-id-text",
        PROTOCOL,
        "basic#message-format",
        problems,
        f"a solveId holding {' or '.join(texts)} was refused with INVALID_REQUEST" + _surrogates_unsent(r),
    )


def _check_member_name_text(r: Runner) -> None:
    """The same rule for a member name ("a string or member name"): here one inside the value of an extension the
    server need not know, where only the message's text, not a schema, can refuse it."""
    problems = []
    texts = _invalid_texts(r)
    for what, name in texts.items():
        probe = {"org.example/probe": {"version": "1.0.0", "required": False, "value": {name: 1}}}
        body = json.dumps(r.selection_request() | {"extensions": probe}).encode()
        reply = r.binding.send_body("get_input_schema", body)
        if reply.failure_code != "INVALID_REQUEST":
            problems.append(
                f"for a member name holding {what}, the server answered {reply.describe()}, expected a Failure "
                "INVALID_REQUEST"
            )
    r.verdict(
        "rejects-invalid-member-name",
        PROTOCOL,
        "basic#message-format",
        problems,
        f"a member name holding {' or '.join(texts)} was refused with INVALID_REQUEST" + _surrogates_unsent(r),
    )


def _invalid_texts(r: Runner) -> dict[str, str]:
    """The strings a receiver must refuse that the runner can send over this binding, by what they hold."""
    texts = {"the noncharacter U+FFFF": "conformance-\uffff"}
    return texts | ({"a lone surrogate": "conformance-\ud800"} if r.binding.sends_surrogates else {})


def _surrogates_unsent(r: Runner) -> str:
    return "" if r.binding.sends_surrogates else " (this binding's client cannot send a lone surrogate)"


def version_mismatch_problems(reply: Reply, refused: str) -> list[str]:
    """What is wrong with the answer to a request in a protocol version the server does not support: it is a Failure
    VERSION_MISMATCH whose `supportedProtocolVersions` lists every version the server supports, so the one this run
    speaks and not the refused one (basic/versioning, Protocol version). `draft` comes without a promise, and a
    registry lists no server that speaks it (Releases, previews and the draft), so a server checked against a release
    does not list it."""
    where = f"for protocol version {refused}, the server answered {reply.describe()}"
    if reply.failure_code != "VERSION_MISMATCH":
        return [f"{where}, expected a Failure VERSION_MISMATCH"]
    listed = reply.message["error"].get("supportedProtocolVersions")
    if not isinstance(listed, list) or not listed:
        return [f"{where} without supportedProtocolVersions, the versions it supports"]
    problems = []
    if schema.PROTOCOL_VERSION not in listed:
        problems.append(f"supportedProtocolVersions {listed} does not list {schema.PROTOCOL_VERSION}, which it speaks")
    if refused in listed:
        problems.append(f"supportedProtocolVersions {listed} lists {refused}, which it refused")
    if "draft" in listed:
        problems.append(f"supportedProtocolVersions {listed} lists draft, which a released server does not speak")
    return problems


def check_versions(r: Runner) -> None:
    rule = "basic/versioning#how-a-server-matches-a-version"
    # The protocol version is checked before the Core schema (basic, Error codes), so this is VERSION_MISMATCH.
    refused = "0.0.1"
    reply = r.call("get_input_schema", r.selection_request() | {"protocolVersion": refused})
    r.verdict(
        "rejects-unsupported-protocol-version",
        PROTOCOL,
        "basic/versioning#protocol-version",
        version_mismatch_problems(reply, refused),
        f"for protocol version {refused}, the server answered a Failure with code VERSION_MISMATCH that lists the "
        "versions it supports",
    )
    found = r.any_valid_input()
    input_, selection = found or ({}, r.capability["suggestedSelection"])
    ref = r.definition_ref
    request = r.problem_request(
        "SolveRequest", input_, selection, problemDefinition={"id": ref["id"], "version": "999.0.0"}
    )
    operation = "start_solve_job" if r.job_support == "required" else "solve"
    r.expect_failure(
        "rejects-unsupported-definition-version",
        PROTOCOL,
        rule,
        r.call(operation, request),
        {"VERSION_MISMATCH"},
        f"for a solve of {ref['id']} 999.0.0",
    )
    major, minor, patch = (ref["version"].split("-")[0].split(".") + ["0", "0"])[:3]
    other_minor = f"{major}.{int(minor) + 1}.0"
    if not any(
        v["id"] == ref["id"] and v["version"].startswith(f"{major}.{int(minor) + 1}.")
        for v in r.capability["problemDefinitions"]
    ):
        r.expect_failure(
            "rejects-other-minor-version",
            PROTOCOL,
            rule,
            r.call(
                "get_input_schema", r.selection_request(problemDefinition={"id": ref["id"], "version": other_minor})
            ),
            {"VERSION_MISMATCH"},
            f"for {ref['id']} {other_minor}, a minor version the server does not list",
        )
    else:
        r.not_applicable("rejects-other-minor-version", PROTOCOL, rule, f"the server lists {ref['id']} {other_minor}")
    # The patch is ignored: a request for a later patch is answered with the served version, which the result names.
    later = f"{major}.{minor}.{int(patch) + 1}"
    reply = r.call("get_input_schema", r.selection_request(problemDefinition={"id": ref["id"], "version": later}))
    served = r.capability["problemDefinition"]
    expected = {"id": served["id"], "version": served["version"], "digest": served["digest"]}
    problems = []
    if reply.kind != "GetInputSchemaResult":
        problems.append(f"for {ref['id']} {later}, the server answered {reply.describe()}")
    elif reply.message.get("problemDefinition") != expected:
        problems.append(
            f"for {ref['id']} {later}, the result names {reply.message.get('problemDefinition')}, "
            f"not the served {served['version']} with its digest"
        )
    r.verdict(
        "answers-another-patch",
        PROTOCOL,
        rule,
        problems,
        f"a request for {later} was answered with {served['version']}, named in the result",
    )
    # Every listed version can be described.
    problems = []
    listed = r.capability["problemDefinitions"]
    if not any(
        (v["id"], v["version"], v["digest"]) == (served["id"], served["version"], served["digest"]) for v in listed
    ):
        problems.append(f"problemDefinitions does not list the described {served['id']} {served['version']}")
    for entry in listed:
        named = r.call(
            "get_capability",
            {
                "protocolVersion": schema.PROTOCOL_VERSION,
                "kind": "GetCapabilityRequest",
                "problemDefinition": {"id": entry["id"], "version": entry["version"]},
            },
        )
        got = (named.message or {}).get("problemDefinition") if named.kind == "GetCapabilityResult" else None
        if not got or (got["id"], got["version"], got["digest"]) != (entry["id"], entry["version"], entry["digest"]):
            problems.append(f"asked for {entry['id']} {entry['version']}, the server answered {named.describe()}")
    r.verdict(
        "served-versions",
        CAPABILITY,
        "server/capability#served-definition",
        problems,
        f"each of the {len(listed)} listed versions is described when asked for",
    )


def check_jobs(r: Runner) -> None:
    ids = (
        "job-lifecycle",
        "job-repeat",
        "job-repeat-at-once",
        "job-conflict",
        "solve-id-shared",
        "job-cancel",
        "job-retention",
        "unknown-job",
    )
    rule = "server/jobs"
    if r.job_support == "forbidden":
        for check_id in ids:
            r.not_applicable(check_id, PROTOCOL, rule, "jobSupport is forbidden")
        return

    unknown = str(uuid.uuid4())
    problems = []
    for operation, kind in (("get_solve_job", "GetJobRequest"), ("cancel_solve_job", "CancelJobRequest")):
        reply = r.call(operation, {"protocolVersion": schema.PROTOCOL_VERSION, "kind": kind, "jobId": unknown})
        if reply.failure_code != "NOT_FOUND":
            problems.append(f"{kind} for an unknown job answered {reply.describe()}, expected a Failure NOT_FOUND")
        elif reply.message.get("solveId") is not None:
            problems.append(f"{kind} for an unknown job: the Failure's solveId is not null")
    r.verdict(
        "unknown-job",
        PROTOCOL,
        "server/solve#error-handling",
        problems,
        "an unknown job is NOT_FOUND, with a null solveId",
    )

    # A request with issues is answered directly, without a job, so the job checks need an input the server takes.
    found = r.any_fitting_input()
    if found is None:
        why = NEEDS_INPUT if r.any_valid_input() is None else "needs a case input the server's input schema accepts"
        for check_id in ids[:-1]:
            r.not_tested(check_id, PROTOCOL, rule, why)
        return
    request = r.problem_request("SolveRequest", *found)
    start = r.call("start_solve_job", request)
    if start.kind != "SolveJob":
        r.verdict("job-lifecycle", PROTOCOL, rule, [f"a job request answered {start.describe()}"], "")
        for check_id in ids[1:-1]:
            r.not_tested(check_id, PROTOCOL, rule, "needs a job, and none was created")
        return
    job = start.message
    finished: dict | None = None  # the job once done, never cancelled
    problems = []
    if job.get("state") != "done" and job.get("outcome") is not None:
        problems.append("a job that is not done has an outcome")
    done, seen = r.wait(job)
    problems += seen
    if done is not None and done.kind == "SolveJob" and done.message.get("state") == "done":
        final = finished = done.message
        if final.get("jobId") != job["jobId"]:
            problems.append("looking up the job returned another job")
        outcome = final.get("outcome") or {}
        r.job_solve = (request, *found, Reply("solve", request, message=outcome))
        if outcome.get("kind") not in ("SolveResult", "Failure"):
            problems.append("a done job's outcome is not a SolveResult or Failure")
        elif outcome.get("solveId") != job["solveId"]:
            problems.append("the outcome does not carry the job's solve ID")
        again = r.call(
            "get_solve_job",
            {"protocolVersion": schema.PROTOCOL_VERSION, "kind": "GetJobRequest", "jobId": job["jobId"]},
        )
        if again.kind != "SolveJob" or again.message.get("state") != "done":
            problems.append(
                f"a done job, looked up again, answered {again.describe()} "
                f"in state {(again.message or {}).get('state')}"
            )
        elif again.message.get("outcome") != outcome:
            problems.append("a done job's outcome changed")
        elif again.message.get("expiresAt", "") < final.get("expiresAt", ""):
            problems.append("expiresAt moved earlier")
    r.verdict(
        "job-lifecycle", PROTOCOL, rule, problems, "the job ran to done, with its solve's outcome, and stayed done"
    )

    repeat = r.call("start_solve_job", copy.deepcopy(request))
    problems = []
    if repeat.kind != "SolveJob":
        problems.append(f"the same job request again answered {repeat.describe()}")
    elif repeat.message.get("jobId") != job["jobId"]:
        problems.append("the same job request again started another job")
    r.verdict(
        "job-repeat",
        PROTOCOL,
        "server/jobs#repeated-job-requests",
        problems,
        "the same job request returned the same job",
    )

    _check_repeat_at_once(r, found)

    different = copy.deepcopy(request)
    if r.capability["budget"].get("minTimeLimitMs", 1) < request["budget"]["timeLimitMs"]:
        different["budget"]["timeLimitMs"] -= 1
    else:
        different["input"] = dict(different["input"], conformanceProbe=True)
    conflict = r.call("start_solve_job", different)
    r.expect_failure(
        "job-conflict",
        PROTOCOL,
        "server/jobs#repeated-job-requests",
        conflict,
        {"SOLVE_ID_CONFLICT"},
        "for a different job request under a used solve ID",
    )

    # Requests of other operations under the job's solve ID are about the same solve, never a conflict
    # (basic/index.mdx, "Solve IDs").
    shared = {k: copy.deepcopy(v) for k, v in request.items() if k != "kind"} | {"kind": "ValidateRequest"}
    validated = r.call("validate", shared)
    r.verdict(
        "solve-id-shared",
        PROTOCOL,
        "basic#solve-ids",
        []
        if validated.kind == "ValidateResult"
        else [f"validate under the job's solve ID answered {validated.describe()}"],
        "validate under a kept job's solve ID was answered, not refused as a conflict",
    )

    second = r.call("start_solve_job", r.problem_request("SolveRequest", *found))
    problems = []
    if second.kind != "SolveJob":
        problems.append(f"a job request answered {second.describe()}")
    else:
        cancel = r.call(
            "cancel_solve_job",
            {
                "protocolVersion": schema.PROTOCOL_VERSION,
                "kind": "CancelJobRequest",
                "jobId": second.message["jobId"],
            },
        )
        if cancel.kind != "SolveJob" or cancel.message.get("jobId") != second.message["jobId"]:
            problems.append(f"cancelling answered {cancel.describe()}, expected the job")
        elif cancel.message.get("state") != "done" and cancel.message.get("cancelRequested") is not True:
            problems.append("a cancelled job that is not done does not show cancelRequested")
        done, seen = r.wait(second.message)
        problems += seen
        outcome = (done.message or {}).get("outcome") if done else None
        if (
            isinstance(outcome, dict)
            and outcome.get("termination") == "cancelled"
            and outcome.get("status") not in ("feasible", "unknown")
        ):
            problems.append(f"a cancelled solve has status {outcome.get('status')}")
    if finished is not None:
        # "Cancelling a done job changes nothing, cancelRequested included" (solve, Cancelling).
        late = r.call(
            "cancel_solve_job",
            {"protocolVersion": schema.PROTOCOL_VERSION, "kind": "CancelJobRequest", "jobId": finished["jobId"]},
        )
        if late.kind != "SolveJob":
            problems.append(f"cancelling a done job answered {late.describe()}, expected the job")
        else:
            for name in ("state", "cancelRequested", "outcome"):
                if late.message.get(name) != finished.get(name):
                    problems.append(f"cancelling a done job changed its {name}")
    r.verdict("job-cancel", PROTOCOL, "server/jobs#cancelling", problems, "a cancelled job was returned and ended done")
    _check_retention(r, found)


AT_ONCE = 8
"""How many times job-repeat-at-once sends the same job request at once."""
RETENTION_WAIT_SECONDS = 10
"""The longest declared `retentionSeconds` that job-retention waits out."""


def _check_repeat_at_once(r: Runner, found: tuple[dict, dict]) -> None:
    """A client that sends a job request again, not knowing whether the first arrived, may have both on the way: the
    same request sent several times at once is still one job."""
    request = r.problem_request("SolveRequest", *found)
    with ThreadPoolExecutor(AT_ONCE) as pool:
        replies = list(pool.map(lambda _: r.call("start_solve_job", copy.deepcopy(request)), range(AT_ONCE)))
    jobs = {x.message.get("jobId"): x.message for x in replies if x.kind == "SolveJob"}
    problems = [f"one of them answered {x.describe()}, expected the job" for x in replies if x.kind != "SolveJob"]
    if len(jobs) > 1:
        problems.append(f"the same job request sent {AT_ONCE} times at once started {len(jobs)} jobs, expected one")
    r.verdict(
        "job-repeat-at-once",
        PROTOCOL,
        "server/jobs#repeated-job-requests",
        problems,
        f"the same job request sent {AT_ONCE} times at once returned one job",
    )
    for job in jobs.values():  # leave none unfinished: a caller may have a limit of them
        r.wait(job)


def _check_retention(r: Runner, found: tuple[dict, dict]) -> None:
    """A done job stays readable for the `retentionSeconds` the capability declares (server/capability, Job support).
    The runner looks the job up shortly before they are over. When exactly the job was done, it cannot see, so it
    counts from the last moment it saw the job unfinished, which is never later."""
    check_id, rule = "job-retention", "server/capability#job-support"
    kept = (r.capability.get("jobs") or {}).get("retentionSeconds")
    if not isinstance(kept, int):
        r.not_tested(check_id, PROTOCOL, rule, "the capability's jobs declares no retentionSeconds")
        return
    if kept > RETENTION_WAIT_SECONDS:
        r.not_applicable(
            check_id,
            PROTOCOL,
            rule,
            f"the capability declares retentionSeconds {kept}, and the runner waits {RETENTION_WAIT_SECONDS} at most: "
            "whether a done job is kept that long is not checked",
        )
        return
    unfinished = time.monotonic()
    start = r.call("start_solve_job", r.problem_request("SolveRequest", *found))
    if start.kind != "SolveJob":
        r.not_tested(check_id, PROTOCOL, rule, f"needs a job, and a job request answered {start.describe()}")
        return
    lookup = {"protocolVersion": schema.PROTOCOL_VERSION, "kind": "GetJobRequest", "jobId": start.message["jobId"]}
    deadline = time.monotonic() + r.job_timeout
    reply = start
    while reply.kind == "SolveJob" and reply.message.get("state") != "done" and time.monotonic() < deadline:
        time.sleep(0.05)
        asked = time.monotonic()
        reply = r.call("get_solve_job", lookup)
        if reply.kind == "SolveJob" and reply.message.get("state") != "done":
            unfinished = asked
    if reply.kind != "SolveJob" or reply.message.get("state") != "done":
        r.not_tested(check_id, PROTOCOL, rule, "needs a done job, and the job was not seen done")
        return
    until = unfinished + kept
    time.sleep(max(0.0, until - 0.1 * kept - time.monotonic()))
    late = r.call("get_solve_job", lookup)
    lost = late.kind != "SolveJob" or late.message.get("outcome") != reply.message.get("outcome")
    in_time = time.monotonic() < until
    r.verdict(
        check_id,
        PROTOCOL,
        rule,
        [
            f"a done job, looked up again within the {kept} s the capability declares it is kept, answered "
            f"{late.describe()}, expected the job with its outcome"
        ]
        if lost and in_time
        else [],
        f"a done job was still there with its outcome near the end of the declared {kept} s",
        unobserved=None if in_time else f"the job could not be looked up within the declared {kept} s",
    )


def check_messages(r: Runner) -> None:
    replies = [x for x in r.binding.replies if not x.probe]
    solved = solve_results(r)
    r.verdict(
        "core-messages",
        PROTOCOL,
        "basic#messages",
        [p for x in replies for p in _message_problems(x)],
        f"all {len(replies)} answers were valid Core messages of the kind their operation returns",
    )
    # A job's outcome is what a direct answer to its request would have been (server/jobs), and is held to the same.
    replies += [
        Reply("solve", request, message=result) for request, result, where in solved if where.startswith("job ")
    ]
    _check_result_extensions(r, replies)
    # Each of these checks looks at the answers of one sort; with none of them, it saw nothing and is NOT_TESTED.
    echoing = [x for x in replies if _echoes(x)]
    r.verdict(
        "results-echo-request",
        PROTOCOL,
        "basic#solve-ids",
        [p for x in echoing for p in [*_echo_problems(x), *_digest_problems(r, x)]],
        "every answer carried its request's solve ID and problem definition, with the served version's digest",
        unobserved=None if echoing else "no answer to a request with a solve ID or problem definition came back",
    )
    applying = [x for x in replies if _applied(x) is not None]
    r.verdict(
        "applied-selection",
        PROTOCOL,
        "basic#defaults",
        [p for x in applying for p in applied_problems(r, x)],
        "every applied selection is the request's, with the definition's defaults filled in",
        unobserved=None if applying else "no answer carried an applied selection",
    )
    results = [x for x in replies if x.kind in ("SolveResult", "EvaluateResult") and isinstance(x.request, dict)]
    r.verdict(
        "result-contents",
        PROTOCOL,
        "server/solve#metrics-and-constraint-evaluations",
        [p for x in results for p in content_problems(r, x)],
        "every result measures exactly what it should, and every claim keeps its bounds",
        unobserved=None if results else "no SolveResult or EvaluateResult came back",
    )
    r.verdict(
        "result-fingerprints",
        PROTOCOL,
        "server/solve#provenance",
        [p for request, result, where in solved for p in fingerprint_problems(request, result, where)],
        f"the fingerprints of all {len(solved)} solve results are the digests of their input and applied selection",
        unobserved=None if solved else "no SolveResult came back",
    )
    _check_certificate_kinds(r, solved)
    failures = [x for x in r.binding.replies if x.kind == "Failure"]
    leaks = [
        f"a {x.failure_code} message exposes a traceback"
        for x in failures
        if TRACEBACK.search(str((x.message.get("error") or {}).get("message", "")))
    ]
    r.verdict(
        "failure-messages",
        PROTOCOL,
        "basic#failures",
        leaks,
        f"none of the {len(failures)} Failure messages exposes a traceback",
        unobserved=None if failures else "no Failure came back",
    )


KNOWN_EXTENSIONS = (
    "io.optimizationcontextprotocol/document-references",
    "io.optimizationcontextprotocol/solve-progress",
    "io.optimizationcontextprotocol/agent-guidance",
)
"""The extensions the runner knows; none of them carries a certificate kind."""


def _check_result_extensions(r: Runner, replies: list[Reply]) -> None:
    """ "A server MUST list the extensions it supports in its capability's `extensions`", and an extension's version is
    matched exactly (basic/extensions, Extension objects): an answer carries only what the capability lists. A client
    does not know an unlisted one, and MUST reject the answer when it is marked `required`."""
    check_id, rule = "result-extensions", "basic/extensions#extension-objects"
    if r.capability is None:
        r.not_tested(check_id, PROTOCOL, rule, "needs the server's capability")
        return
    listed = {k: e.get("version") for k, e in (r.capability.get("extensions") or {}).items()}
    problems, answers = [], 0
    for x in replies:
        if not isinstance(x.message, dict) or x.kind == "GetCapabilityResult":
            continue
        answers += 1
        carried = x.message.get("extensions")
        for key, entry in carried.items() if isinstance(carried, dict) else ():
            version = entry.get("version") if isinstance(entry, dict) else None
            if listed.get(key) != version:
                required = isinstance(entry, dict) and entry.get("required") is True
                problems.append(
                    f"a {x.kind} carries the extension {key} {version}, which the capability does not list"
                    + (", marked required, so a client must reject the answer" if required else "")
                )
    r.verdict(
        check_id,
        PROTOCOL,
        rule,
        problems,
        f"none of {answers} answers carried an extension the capability does not list",
        unobserved=None if answers else "no answer to a request came back",
    )


def unlisted_certificates(capability: dict | None, solved: list[tuple[dict, dict, str]]) -> list[str]:
    """Each result whose proof is a certificate of a kind the capability's `certificateKinds` does not list, as a
    sentence (server/capability, Certificate kinds; conformance, Certificates). `solver_reported` is not a certificate
    and is always allowed."""
    listed = (capability or {}).get("certificateKinds")
    listed = listed if isinstance(listed, list) else []
    problems = []
    for _, result, where in solved:
        proof = result.get("proof")
        kind = proof.get("kind") if isinstance(proof, dict) else None
        if isinstance(kind, str) and kind != "solver_reported" and kind not in listed:
            problems.append(
                f"{where}: the proof is a certificate of kind {kind}, which the capability's certificateKinds "
                f"does not list ({', '.join(listed) or 'none'})"
            )
    return problems


def uncarried_kinds(capability: dict | None) -> tuple[list[str], list[str]]:
    """The vendor certificate kinds the capability lists, split into those no declared extension can carry, since the
    capability declares no extension besides those the runner knows, none of which carries one, and those whose
    extension the runner cannot tell, since it declares some other (server/capability, Certificate kinds; conformance,
    Certificates: "a suite can tell only when it knows every extension the capability declares")."""
    listed = (capability or {}).get("certificateKinds")
    # A vendor's kind is a VendorId, `{prefix}/{name}`; the Core schema's CertificateKind refuses any other entry but
    # `conflict_set`, which core-messages checks.
    vendor = sorted(k for k in listed if isinstance(k, str) and "/" in k) if isinstance(listed, list) else []
    declared = set(((capability or {}).get("extensions") or {}).keys()) - set(KNOWN_EXTENSIONS)
    return ([], vendor) if declared else (vendor, [])


def _check_certificate_kinds(r: Runner, solved: list[tuple[dict, dict, str]]) -> None:
    """Every certificate a result returns is of a kind the capability lists, and every vendor kind it lists is carried
    by an extension it declares, checked when the runner knows every declared extension and NOT_TESTED otherwise
    (server/capability, Certificate kinds; conformance, Certificates). A vendor kind's own rule is the extension's,
    which the runner does not know: such a proof is checked for its Core shape only."""
    rule = "server/capability#certificate-kinds"
    r.verdict(
        "certificate-kinds",
        PROTOCOL,
        rule,
        unlisted_certificates(r.capability, solved),
        f"every certificate in the {len(solved)} solve results is of a kind the capability lists",
        unobserved=None if solved else "no SolveResult came back",
    )
    if r.capability is None:
        r.not_tested("certificate-kinds-carried", PROTOCOL, rule, "no capability came back")
        return
    uncarried, unknown = uncarried_kinds(r.capability)
    if unknown:
        r.not_tested(
            "certificate-kinds-carried",
            PROTOCOL,
            rule,
            f"the capability lists the vendor certificate kinds {', '.join(unknown)} and declares an extension the "
            "runner does not know, which may carry them",
        )
        return
    r.verdict(
        "certificate-kinds-carried",
        PROTOCOL,
        rule,
        [
            f"the capability lists the vendor certificate kind {kind}, and no extension it declares carries it"
            for kind in uncarried
        ],
        "the capability lists no vendor certificate kind without an extension it declares to carry it",
    )


def solve_results(r: Runner) -> list[tuple[dict, dict, str]]:
    """Every SolveResult of the run with the SolveRequest it answers, and where it came from: answers to a solve, a job
    request answered directly, and the outcome of each job seen done (the job's request is the one that started it)."""
    replies = [x for x in r.binding.replies if not x.probe and isinstance(x.message, dict)]
    started = {
        x.message.get("jobId"): x.request
        for x in replies
        if x.operation == "start_solve_job" and x.kind == "SolveJob" and isinstance(x.request, dict)
    }
    found, seen = [], set()
    for x in replies:
        if x.kind == "SolveResult" and isinstance(x.request, dict) and x.request.get("kind") == "SolveRequest":
            found.append((x.request, x.message, f"{x.operation} {x.message.get('solveId')}"))
        elif x.kind == "SolveJob" and isinstance(x.message.get("outcome"), dict):
            outcome, job = x.message["outcome"], x.message.get("jobId")
            if outcome.get("kind") == "SolveResult" and job in started and job not in seen:
                seen.add(job)
                found.append((started[job], outcome, f"job {job}"))
    return found


def selection_fingerprint(applied: dict) -> str:
    """The SHA-256 of the RFC 8785 form of an applied selection as the result reports it, `{objectives,
    constraints}`, objectives sorted by `id` and constraint instances by `instanceId`, each compared as UTF-16 code
    units, as RFC 8785 sorts member names (solve, Provenance)."""

    def key(name: str):
        return lambda item: str(item.get(name, "")).encode("utf-16-be")

    return canonical.sha256(
        {
            "objectives": sorted(applied.get("objectives") or [], key=key("id")),
            "constraints": sorted(applied.get("constraints") or [], key=key("instanceId")),
        }
    )


def fingerprint_problems(request: dict, result: dict, where: str) -> list[str]:
    """A solve result's fingerprints are the SHA-256 of the RFC 8785 form of the request's input as the server
    received it, and of the result's `appliedSelection` (null when it is null); the definition's fingerprint is
    `problemDefinition.digest`, which `fingerprints` does not repeat (solve, Provenance). An input sent by reference is
    checked by the reference checks, not here: the runner holds the document, not the value the server resolved."""
    fingerprints = (result.get("provenance") or {}).get("fingerprints")
    if not isinstance(fingerprints, dict):
        return []  # core-messages reports a result without them
    problems = []
    if not ("input" in by_reference(request) and is_reference(request.get("input"))):
        want = canonical.sha256(request.get("input"))
        if (fingerprints.get("input") or {}).get("sha256") != want:
            problems.append(f"{where}: fingerprints.input is not the SHA-256 of the input's RFC 8785 form, {want}")
    applied = result.get("appliedSelection")
    got = (fingerprints.get("selection") or {}).get("sha256") if fingerprints.get("selection") else None
    if applied is None:
        if fingerprints.get("selection") is not None:
            problems.append(f"{where}: no selection was applied, yet fingerprints.selection is not null")
    elif isinstance(applied, dict):
        try:
            want = selection_fingerprint(applied)
        except canonical.NotCanonical:
            want = None
        if want is not None and got != want:
            problems.append(
                f"{where}: fingerprints.selection is not the SHA-256 of the applied selection's RFC 8785 form, "
                f"objectives by id and instances by instanceId, {want}"
            )
    return problems


def _echoes(reply: Reply) -> bool:
    """Whether the answer is one results-echo-request looks at: a message answering a request that names a solve ID
    or a problem definition."""
    return (
        isinstance(reply.message, dict)
        and isinstance(reply.request, dict)
        and ("solveId" in reply.request or "problemDefinition" in reply.request)
    )


def _applied(reply: Reply) -> dict | None:
    applied = (
        (reply.message or {}).get("appliedSelection")
        if reply.kind in ("GetInputSchemaResult", "SolveResult", "EvaluateResult")
        else None
    )
    request = reply.request
    if not isinstance(applied, dict) or not isinstance(request, dict) or "objectives" not in request:
        return None
    return applied


def applied_problems(r: Runner, reply: Reply) -> list[str]:
    applied = _applied(reply)
    request = reply.request
    if applied is None:
        return []
    where = f"{reply.operation} {request.get('solveId', '')}".strip()
    problems = []
    sent_o, got_o = request["objectives"], applied.get("objectives", [])
    if [o["id"] for o in sent_o] != [o.get("id") for o in got_o]:
        problems.append(f"{where}: applied objectives {[o.get('id') for o in got_o]}, sent {[o['id'] for o in sent_o]}")
    else:
        for sent, got in zip(sent_o, got_o, strict=True):
            if got.get("weight") != sent["weight"]:
                problems.append(
                    f"{where}: objective {sent['id']} applied with weight {got.get('weight')}, sent {sent['weight']}"
                )
            problems += [
                f"{where}: objective {sent['id']}: {p}" for p in _choice_problems(sent, got, RANKS_OF_OBJECTIVE)
            ]
            problems += [
                f"{where}: objective {sent['id']}: {p}" for p in parameter_problems(r, "objectives", sent, got)
            ]
    sent_c, got_c = request["constraints"], applied.get("constraints", [])
    keys = [(c["id"], c.get("instanceId", c["id"]), c["hardness"]) for c in sent_c]
    if keys != [(c.get("id"), c.get("instanceId"), c.get("hardness")) for c in got_c]:
        problems.append(f"{where}: applied constraint instances differ from those sent")
    else:
        for sent, got in zip(sent_c, got_c, strict=True):
            if got.get("weight") != sent.get("weight"):
                problems.append(
                    f"{where}: instance {got['instanceId']} applied with weight {got.get('weight')}, "
                    f"sent {sent.get('weight')}"
                )
            problems += [f"{where}: instance {got['instanceId']}: {p}" for p in _choice_problems(sent, got, ("rank",))]
            problems += [
                f"{where}: instance {got['instanceId']}: {p}" for p in parameter_problems(r, "constraints", sent, got)
            ]
    return problems


RANKS_OF_OBJECTIVE = ("rank", "resolution")


def _choice_problems(sent: dict, got: dict, names: tuple[str, ...]) -> list[str]:
    """A rank and a resolution are the client's choices: applied as sent, and present only when sent (basic/selection,
    Defaults: a server never fills one in; AppliedObjective: "present only under a lexicographic combined
    objective")."""
    return [
        f"{name} applied as {json.dumps(got.get(name))}, sent {json.dumps(sent.get(name))}"
        for name in names
        if (name in got) != (name in sent) or got.get(name) != sent.get(name)
    ]


def parameter_problems(r: Runner, kind: str, sent: dict, got: dict) -> list[str]:
    """Applied parameters keep each sent value, and fill in each one left out with the definition's default."""
    given, applied = sent.get("parameters") or {}, got.get("parameters")
    if not isinstance(applied, dict):
        return ["applied parameters are not an object"]
    problems = [
        f"parameter {k} applied as {json.dumps(applied.get(k))}, sent {json.dumps(v)}"
        for k, v in given.items()
        if applied.get(k) != v
    ]
    declared = r.package.declaration(kind, sent["id"]) if r.package else None
    if declared is None and r.capability is not None:
        declared = next((d for d in r.capability[kind] if d["id"] == sent["id"]), None)
    if declared is None:
        return problems
    for name, default in parameter_defaults(declared["parametersSchema"]).items():
        if name not in given and applied.get(name) != default:
            problems.append(
                f"parameter {name} left out, applied as {json.dumps(applied.get(name))}, "
                f"the default is {json.dumps(default)}"
            )
    problems += [f"applied parameters: {e}" for e in schema.schema_errors(declared["parametersSchema"], applied)]
    return problems


def content_problems(r: Runner, reply: Reply) -> list[str]:
    message = reply.message
    if reply.kind not in ("SolveResult", "EvaluateResult") or not isinstance(reply.request, dict):
        return []
    where = f"{reply.kind} {message.get('solveId')}"
    problems = [f"{where}: {p}" for p in conflict_set_shape(message)] if reply.kind == "SolveResult" else []
    measured = message.get("solution") is not None if reply.kind == "SolveResult" else message.get("valid") is True
    metrics, evaluations = message.get("metrics", []), message.get("constraints", [])
    if not measured:
        if metrics or evaluations:
            problems.append(f"{where}: no measured solution, yet metrics or constraint evaluations are reported")
        return problems
    if reply.kind == "SolveResult":
        instances = [c.get("instanceId") for c in (message.get("appliedSelection") or {}).get("constraints", [])]
        # A solution by reference is fetched and checked by the capability check solution-by-reference.
        inline = not ("solution" in by_reference(message) and is_reference(message["solution"]))
        problems += (
            [
                f"{where}: solution: {e}"
                for e in schema.schema_errors(r.capability["problemDefinition"]["solutionSchema"], message["solution"])
            ]
            if r.capability and inline
            else []
        )
    else:
        instances = [c.get("instanceId", c["id"]) for c in reply.request.get("constraints", [])]
    if sorted(map(str, instances)) != sorted(str(c.get("instanceId")) for c in evaluations):
        problems.append(
            f"{where}: constraint evaluations {[c.get('instanceId') for c in evaluations]} "
            f"are not one per selected instance {instances}"
        )
    defined = {m["id"] for m in r.package.definition["metrics"]} if r.package else set()
    declared = {m["id"] for m in (r.capability or {}).get("metrics", [])}
    reported = {m.get("id") for m in metrics}
    if missing := defined - reported:
        problems.append(f"{where}: the definition's metrics {sorted(missing)} are not reported")
    for metric_id in reported - defined:
        if r.package is not None and metric_id not in declared:
            problems.append(f"{where}: metric {metric_id} is neither the definition's nor declared in the capability")
    if reply.kind == "SolveResult":
        proof, combined, bound = (
            message.get("proof"),
            message.get("combinedObjective"),
            message.get("objectiveBound"),
        )
        # The combined objective is minimized, so a bound is a lower bound: a result's combinedObjective is never
        # below its objectiveBound, and an optimality report's bound is not above its objective, with a gap within
        # one of its gap tolerances (solve, Statuses and proofs). Each comparison allows the combined objective's
        # agreement tolerance (problem definitions, Tolerances), so a bound a float's last digit off is the same value.
        tolerance = (
            r.package.tolerance_of_combined(combined) if r.package is not None else {"absolute": 1e-9, "relative": 1e-9}
        )
        if isinstance(proof, dict) and proof.get("claim") == "optimal" and proof.get("kind") == "solver_reported":
            problems += [f"{where}: {p}" for p in optimality_report_problems(proof, combined, tolerance)]
        # Under lexicographic, item i of a bound bounds the i-th rank used among the plans equal to the result on every
        # earlier item, and the bound may stop early (solve, Ranked objectives): compare.bound_refuted reads it so.
        if combined is not None and bound is not None and bound_refuted(combined, bound, combined, tolerance):
            problems.append(f"{where}: the combined objective {combined} is below objectiveBound {bound}")
    return problems


def conflict_set_shape(result: dict) -> list[str]:
    """Every member of a conflict set is an instance ID of the result's applied selection, hard there, named once; a
    soft member or an unknown ID makes the certificate invalid (conformance, Certificates; solve, Statuses and
    proofs). The rest of a certificate's form, `checker` with its digest included, is the Core schema's, which
    core-messages checks. A certificate of a vendor's kind is checked by the rule of the extension that carries it,
    which the runner does not know, so only its Core shape and its kind's place in `certificateKinds`
    (certificate-kinds) are checked."""
    proof = result.get("proof")
    if not isinstance(proof, dict) or proof.get("kind") != "conflict_set" or not isinstance(proof.get("data"), dict):
        return []
    named = proof["data"].get("instances")
    if not isinstance(named, list):
        return []
    hardness = {
        c.get("instanceId"): c.get("hardness") for c in (result.get("appliedSelection") or {}).get("constraints") or []
    }
    problems = [
        f"the conflict set names {i!r}, which is not an instance of the applied selection"
        if i not in hardness
        else f"the conflict set names {i!r}, which is {hardness[i]} in the applied selection, not hard"
        for i in named
        if hardness.get(i) != "hard"
    ]
    if len(set(map(str, named))) != len(named):
        problems.append("the conflict set names an instance twice")
    return problems


def _message_problems(reply: Reply) -> list[str]:
    if reply.message is None:
        return [f"{reply.operation}: {reply.problem}"]
    kind = reply.kind
    # A job request with issues is answered with the SolveResult a direct solve would give (jobs, Protocol messages).
    also = ("SolveResult",) if reply.operation == "start_solve_job" else ()
    if kind not in (RESULT_KIND[reply.operation], "Failure", *also):
        return [f"{reply.operation} answered kind {kind!r}, expected {RESULT_KIND[reply.operation]} or Failure"]
    return [f"{reply.operation} {kind}{e}" for e in (f" {line}" for line in schema.core_errors(kind, reply.message))]


def _echo_problems(reply: Reply) -> list[str]:
    message, request = reply.message, reply.request
    if not isinstance(message, dict) or not isinstance(request, dict):
        return []
    problems = []
    kind = message.get("kind")
    if "solveId" in request and kind != "Failure":
        if message.get("solveId") != request["solveId"]:
            problems.append(
                f"{reply.operation}: the {kind}'s solveId {message.get('solveId')!r} "
                f"is not the request's {request['solveId']!r}"
            )
        provenance = message.get("provenance")
        if isinstance(provenance, dict) and provenance.get("solveId") != request["solveId"]:
            problems.append(f"{reply.operation}: provenance.solveId {provenance.get('solveId')!r} is not the request's")
        outcome = message.get("outcome")
        if isinstance(outcome, dict) and outcome.get("solveId") != request["solveId"]:
            problems.append(f"{reply.operation}: the job's outcome carries solve ID {outcome.get('solveId')!r}")
    if "solveId" in request and kind == "Failure" and message.get("solveId") not in (request["solveId"], None):
        problems.append(f"{reply.operation}: the Failure's solveId {message.get('solveId')!r} is not the request's")
    if "problemDefinition" in request and kind in ("GetInputSchemaResult", "SolveResult", "EvaluateResult"):
        # The result names the applied version with its digest: the request's ID, major and minor version
        # (basic/versioning, How a server matches a version).
        applied, asked = message.get("problemDefinition") or {}, request["problemDefinition"] or {}
        minor = lambda v: tuple(str(v).split("-")[0].split(".")[:2])  # noqa: E731
        if applied.get("id") != asked.get("id") or minor(applied.get("version")) != minor(asked.get("version")):
            problems.append(f"{reply.operation}: the {kind}'s problemDefinition is not the version the request names")
    return problems


def _digest_problems(r: Runner, reply: Reply) -> list[str]:
    """A result MUST carry "the exact version the server applied with its digest" (basic, Results), and the capability
    lists every version served with its digest (server/capability, Served definition)."""
    if reply.kind not in ("GetInputSchemaResult", "SolveResult", "EvaluateResult") or r.capability is None:
        return []
    applied = reply.message.get("problemDefinition")
    if not isinstance(applied, dict):
        return []  # core-messages reports it
    named = (applied.get("id"), applied.get("version"))
    # The version described is served whether or not it is listed: served-versions reports one that is not.
    versions = [*r.capability["problemDefinitions"], r.capability["problemDefinition"]]
    served = {(v["id"], v["version"]): v["digest"] for v in versions}
    if named not in served:
        return [f"{reply.operation}: the {reply.kind} names {named[0]} {named[1]}, which the capability does not list"]
    if applied.get("digest") != served[named]:
        return [
            f"{reply.operation}: the {reply.kind} names {named[0]} {named[1]} with the digest "
            f"{json.dumps(applied.get('digest'))}, the capability with {json.dumps(served[named])}"
        ]
    return []


def _any_instance(capability: dict, ranks: bool) -> dict | None:
    for d in capability["constraints"]:
        hardness = d["supportedHardness"][0]
        instance = {"id": d["id"], "hardness": hardness} | ({"weight": 1} if hardness == "soft" else {})
        return ranked(instance, "constraints", ranks)
    return None
