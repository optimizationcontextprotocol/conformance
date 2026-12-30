"""A small OCP server for routing.vehicles 0.3.0, written without any OCP SDK, for testing the conformance runner.

`RoutingServer().handle(operation, message)` answers one Core request with one Core message; `http_server.py` and
`mcp_server.py` carry it over the two bindings. The solver is first fit: each visit goes on the first vehicle that can
take it, at the earliest time it can start. It never claims optimal or infeasible. Measuring is done by the
definition's reference evaluator, imported from the package; a plan is `feasible` only when every hard instance holds.
The definition is assembled from a lock, which the capability serves; every solve result carries its fingerprints,
computed with this file's own RFC 8785 serializer.

Without a fault the server conforms. Each fault in FAULTS breaks exactly one rule of the specification, and lists the
runner checks that must fail because of it; tests/test_runner.py holds the runner to that, in both directions.
"""

from __future__ import annotations

import copy
import decimal
import hashlib
import importlib.util
import json
import tempfile
import threading
import time
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "problems" / "routing.vehicles" / "0.3.0"
CORE = json.loads((ROOT / "src" / "ocp_conformance" / "schemas" / "draft" / "core.schema.json").read_text())
DEFINITION_BYTES = (PACKAGE / "definition.json").read_bytes()
DEFINITION = json.loads(DEFINITION_BYTES)
LOCK = json.loads((PACKAGE / DEFINITION["lock"]["path"]).read_text())
REFERENCE = {"id": "routing.vehicles", "version": "0.3.0"}
PROTOCOL_VERSION = CORE["$defs"]["ProtocolVersion"]["const"]
MAX_SAFE_INTEGER = 2**53 - 1


def canonical(value: Any) -> bytes:
    """RFC 8785 (JSON Canonicalization Scheme): members sorted by their UTF-16 code units, no whitespace, numbers as
    ECMAScript writes them, strings with JSON's short escapes. This server's own, as a server of another vendor would
    have it: it shares no code with the runner."""
    if isinstance(value, dict):
        members = sorted(value.items(), key=lambda m: m[0].encode("utf-16-be"))
        return b"{" + b",".join(canonical(k) + b":" + canonical(v) for k, v in members) + b"}"
    if isinstance(value, list):
        return b"[" + b",".join(canonical(v) for v in value) + b"]"
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return json.dumps(value, ensure_ascii=False).encode("utf-8")
    number = float(value)
    if number == 0:
        return b"0"
    if number.is_integer() and abs(number) < 1e21:
        return str(int(number)).encode()
    if 1e-6 <= abs(number) < 1e21:
        return format(decimal.Decimal(repr(number)), "f").encode()
    mantissa, exponent = repr(number).split("e")
    return f"{mantissa.removesuffix('.0')}e{int(exponent):+d}".encode()


def fingerprint(value: Any) -> dict:
    """A Digest of the value's RFC 8785 form."""
    return {"sha256": hashlib.sha256(canonical(value)).hexdigest()}


APPLIED = REFERENCE | {"digest": fingerprint(LOCK)}
"""The version a result names: the served one, with its digest, the SHA-256 of its lock's RFC 8785 form
(problem-definitions, Digest; basic/versioning, How a server matches a version)."""
assert APPLIED["digest"] == DEFINITION["lock"]["digest"], "the lock does not match its digest in definition.json"
REGISTRY = Registry().with_resource(CORE["$id"], Resource.from_contents(CORE))
FALLBACK_START = datetime(2000, 1, 1, tzinfo=UTC)  # any start is allowed when the input names no time

_spec = importlib.util.spec_from_file_location("routing_vehicles_evaluator", PACKAGE / "evaluator.py")
evaluator = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(evaluator)

# fault -> the runner checks it must fail. Solve checks are named after the first case with each input and selection.
VALID_EVALUATIONS = [
    f"evaluation-case/{name}"
    for name in (
        "currency-absent",
        "empty-skill-lists",
        "feasible-plan",
        "no-vehicles",
        "no-visits",
        "objectives-with-scales",
        "objectives-with-scales-minimize-total-duration",
        "objectives-with-scales-minimize-vehicles-used",
        "page-example",
        "preassigned-vehicle-absent",
        "required-skills-absent",
        "route-outside-shift",
        "route-over-volume-capacity",
        "route-over-weight-capacity",
        "service-time-absent",
        "shift-absent",
        "time-window-absent",
        "unassigned-penalty-absent",
        "unassigned-visit-hard",
        "unassigned-visit-soft",
        "vendor-data-ignored",
        "visit-outside-window",
        "volume-absent",
        "ranked",
        "weighted-sum-of-every-part",
    )
]
SOLVES = [
    f"solve/{name}"
    for name in (
        "currency-absent",
        "empty-skill-lists",
        "feasible-plan",
        "no-vehicles",
        "no-visits",
        "objectives-with-scales",
        "objectives-with-scales-minimize-total-duration",
        "objectives-with-scales-minimize-vehicles-used",
        "page-example",
        "preassigned-vehicle-absent",
        "required-skills-absent",
        "route-outside-shift",
        "route-over-volume-capacity",
        "route-over-weight-capacity",
        "service-time-absent",
        "shift-absent",
        "time-window-absent",
        "unassigned-penalty-absent",
        "unassigned-visit-hard",
        "unassigned-visit-soft",
        "vehicle-skills-absent",
        "vendor-data-ignored",
        "visit-outside-window",
        "ranked",
        "weighted-sum-of-every-part",
    )
]
CASES = {
    case["name"]: case for case in (json.loads((PACKAGE / entry["path"]).read_text()) for entry in DEFINITION["cases"])
}
CASE_KINDS = {name: case["package"]["kind"] for name, case in CASES.items()}
"""Each case's base, part or lock, by kind."""


def metric_checks(check: str) -> set[str]:
    """The checks a wrong value of every metric fails, for one case's check (conformance, By base and part): every
    metric here is the base's, its `definedBy`, judged under the base's name, `{check}/base`, the one an objective part
    optimizes included; a base's and a combination case's check is under its own name."""
    assert all(m["definedBy"]["kind"] == "base" for m in DEFINITION["metrics"])
    return {check} if CASE_KINDS[check.split("/", 1)[1]] in ("base", "lock") else {f"{check}/base"}


def assignment_checks(check: str) -> set[str]:
    """The check a wrong evaluation of all_visits_assigned fails, for one case's check: none when the case does not
    select it, the part's own for its own case, and the lock's for any other."""
    case = CASES[check.split("/", 1)[1]]
    if all(c["id"] != "all_visits_assigned" for c in case["request"]["constraints"]):
        return set()
    return {check} if case["package"]["id"] == "all_visits_assigned" else lock_checks(check)


def lock_checks(check: str) -> set[str]:
    """The check a wrong claim about the combined objective fails, for one case's check: the lock's,
    `{check}/lock`, or a combination case's own (conformance, By base and part)."""
    return {check} if CASE_KINDS[check.split("/", 1)[1]] == "lock" else {f"{check}/lock"}


JOB_OUTCOME = "job-outcome/currency-absent"
"""The check of a job's outcome, named after the case whose input the runner sends as a job, the first valid one."""
FAULTS: dict[str, set[str]] = {
    # The served digest is not the lock's: the served lock no longer matches it either.
    "wrong-digest": {"served-definition", "served-lock"},
    # Serves a lock of another version of the definition, whose digest is not the served one.
    "stale-lock": {"served-lock"},
    "input-fingerprint-of-bytes": {"result-fingerprints"},
    "selection-fingerprint-as-sent": {"result-fingerprints"},
    # Lists the described version in problemDefinitions with another lock than problemDefinition's.
    "listed-lock-differs": {"served-lock"},
    # Lists a combined objective form the definition does not offer.
    "lists-unoffered-form": {"combined-objective-forms"},
    # Takes a resolution in a selection without ranks, and ignores it.
    "accepts-stray-resolution": {"rejects-misplaced-rank"},
    # Lists a Core schema error's issue at another item than the one that breaks the schema; or with the failure's
    # code, INVALID_REQUEST, instead of INVALID_DATA.
    "schema-issue-elsewhere": {"rejects-misplaced-rank"},
    "schema-issue-code": {"rejects-misplaced-rank"},
    "exact-patch-match": {"answers-another-patch"},
    "unlisted-served-version": {"served-versions"},
    # Declares the definition's first objective maximized; the definition minimizes it. (A metric without a vendor
    # prefix, this fault before, now breaks Core's schema, VendorId.)
    "flipped-direction": {"declarations"},
    "solve-parameters-reject-empty": {"capability-schemas"},
    "leaky-failure": {"failure-messages"},
    "accepts-unknown-field": {"rejects-unknown-field"},
    "accepts-large-integer": {"rejects-large-integer"},
    # Lets a lone surrogate or a noncharacter through in the solve ID only, or in member names only.
    "accepts-invalid-solve-id-text": {"rejects-invalid-solve-id-text"},
    "accepts-invalid-member-name": {"rejects-invalid-member-name"},
    # The probe and the lock's combination case that uses one instance ID in two parts.
    "accepts-duplicate-instance": {"rejects-duplicate-instance-id", "input-case/instance-id-in-two-parts"},
    "ignores-required-extension": {"rejects-unknown-required-extension"},
    "no-definition-version-check": {
        "rejects-unsupported-definition-version",
        "rejects-other-minor-version",
        "results-echo-request",
    },
    "schema-before-version": {"rejects-unsupported-protocol-version"},
    # Refuses a protocol version without the ones it supports; or lists `draft`, which no release speaks, among them.
    "version-mismatch-lists-nothing": {"rejects-unsupported-protocol-version"},
    "version-mismatch-lists-draft": {"rejects-unsupported-protocol-version"},
    "accepts-undeclared-objective": {"rejects-undeclared-objective"},
    "clamps-time-limit": {"budget-enforced"},
    "jobs-offered-when-forbidden": {"job-support"},
    "unknown-job-solve-id": {"unknown-job"},
    "job-not-idempotent": {"job-repeat", "job-repeat-at-once"},
    # Looks for the solve ID's job, and only later keeps the new one: requests sent at once each start a job.
    "job-repeat-races": {"job-repeat-at-once"},
    # Keeps a done job for half of the short retentionSeconds it declares.
    "job-dropped-early": {"job-retention"},
    "job-conflict-ignored": {"job-conflict"},
    "cancel-marks-done-job": {"job-cancel"},
    "wrong-solve-id": {"results-echo-request"},
    # Solve and evaluate results name the served version with another digest; the capability and its lock are right.
    "wrong-result-digest": {"results-echo-request"},
    # Every result carries an extension the capability does not list; or one marked required, which a client refuses.
    "undeclared-result-extension": {"result-extensions"},
    "undeclared-required-result-extension": {"result-extensions"},
    # Lists lexicographic in combinedObjectiveForms and refuses every ranked selection, as one that lists it not.
    "refuses-listed-form": {
        "combined-objective-forms-accepted",
        "rejects-misplaced-rank",
        "input-case/ranked-without-a-rank",
    },
    # Reports every metric one too high, in the outcome of a job only.
    "wrong-metric-in-jobs": metric_checks(JOB_OUTCOME),
    "extra-default-parameter": {"applied-selection"},
    "misses-issue": {"input-case/matrix-not-square"},
    "wrong-metric": {c for check in [*VALID_EVALUATIONS, *SOLVES, JOB_OUTCOME] for c in metric_checks(check)},
    # Reports unassigned_penalty in the currency the input states, `KRW`, not in the unit the definition declares, which
    # points at that input field; or the violation of all_visits_assigned, a count, in its penalty's unit.
    "resolved-metric-unit": {c for check in [*VALID_EVALUATIONS, *SOLVES, JOB_OUTCOME] for c in metric_checks(check)},
    "penalty-unit-of-violation": {
        c for check in [*VALID_EVALUATIONS, *SOLVES, JOB_OUTCOME] for c in assignment_checks(check)
    },
    # Reports every combined objective one too high, every metric right: the lock fails, and the base and parts pass
    # (conformance, By base and part); so does the solve progress report's incumbent, the same plan.
    "wrong-combined-objective": {
        "progress-plans-verified",
        *(c for check in [*VALID_EVALUATIONS, *SOLVES, JOB_OUTCOME] for c in lock_checks(check)),
    },
    # Places visits without looking at their time windows, and reports the plan feasible: the case inputs whose plan
    # then breaks the selected hard time window.
    "feasible-outside-window": {
        "solve/time-window-absent",
        "solve/visit-outside-window",
        "solve/page-example",
        "solve/ranked",
        "solve/weighted-sum-of-every-part",
    },
    "unproven-optimum": {c for check in [*SOLVES, JOB_OUTCOME] for c in lock_checks(check)},
    "bound-above-objective": {"result-contents"},
    # Claims optimal with a bound below its objective by more than both its gap tolerances.
    "gap-beyond-tolerance": {"result-contents"},
    "combined-beats-bound": {"result-contents"},
    # Answers infeasible for a case input for which the definition's own case holds a feasible plan.
    "refuted-infeasible": {"solve/empty-skill-lists"},
    # Answers infeasible with an empty conflict set (the rules alone cannot hold) for a case input whose case plan
    # keeps the rules, though it breaks the selected hard time window: only the conflict set is refuted.
    "refuted-conflict-set": {"solve/visit-outside-window"},
    # Proves infeasible with a conflict set that names an instance the selection does not have.
    "conflict-set-unknown-instance": {"result-contents"},
    # Proves infeasible with a conflict set, though its capability's certificateKinds does not list conflict_set.
    "unlisted-certificate-kind": {"certificate-kinds"},
    # Lists a vendor's certificate kind in certificateKinds, though it declares no extension that carries one.
    "uncarried-certificate-kind": {"certificate-kinds-carried"},
    # Claims optimal, with a proof and objectiveBound at its plan's objective, for a case input for which the
    # definition's own case holds a better feasible plan.
    "refuted-optimal": lock_checks("solve/objectives-with-scales"),
    "accepts-oversize-request": {"request-size-limit"},
    "rejects-request-within-limit": {"request-size-limit"},
    "answers-over-response-limit": {"response-size-limit"},
    "ignores-digest": {"reference-digest-checked"},
    "ignores-size": {"reference-size-checked"},
    "fetches-oversize-reference": {"reference-size-limit"},
    "wrong-solution-digest": {"solution-by-reference"},
    "ignores-solution-by-reference": {"solution-by-reference-refused"},
    "progress-unasked": {"progress-asked"},
    "progress-worsens": {"progress-rules"},
    # Reports two bounds, the second below the first.
    "progress-bound-falls": {"progress-rules"},
    "progress-past-limit": {"progress-rules"},
    "progress-misreports-objective": {"progress-plans-verified"},
    "progress-plans-withheld": {"progress-declared"},
    "progress-bad-search-start": {"progress-declared"},
    "progress-resources-unasked": {"progress-rules", "progress-resources"},
    "progress-cpu-beyond-cores": {"progress-resources"},
    "progress-seed-const": {"progress-parameters"},
    "progress-seed-ignored": {"progress-parameters"},
}
# The server needs more input than the definition (a currency and every vehicle's skills). That fails
# input-schema-requires-no-more (server/input-schema: a server never requires more input than its Problem Definition),
# and since no evaluation case's input passes its input schema, the evaluation layer is NOT_TESTED (conformance,
# Layers); with no case input it takes, the job, reference and solve progress checks cannot run either.
NOT_TESTED_FAULTS: dict[str, set[str]] = {
    "requires-more-input": {
        "evaluation-cases",
        "job-lifecycle",
        "job-repeat",
        "job-repeat-at-once",
        "job-conflict",
        "solve-id-shared",
        "job-cancel",
        "job-retention",
        "job-outcome",
        "combined-objective-forms-accepted",
        "reference-input",
        "reference-digest-checked",
        "reference-size-checked",
        "reference-size-limit",
        "reference-evaluate-solution",
        "solution-by-reference",
        "progress-asked",
        "progress-rules",
        "progress-plans-verified",
        "progress-declared",
        "progress-resources",
    }
}
NOT_TESTED_FAULTS_FAIL: dict[str, set[str]] = {"requires-more-input": {"input-schema-requires-no-more"}}
# Not faults: variants that break no rule, and conform but for proves-*. schema-per-selection serves, for each
# selection, an input schema that also requires what the selection needs (volumes with volume_capacity, penalties with
# a soft all_visits_assigned), and still reports MISSING_REQUIRED_DATA for such input, so the definition's
# MISSING_REQUIRED_DATA cases apply to it.
# no-progress does not list the solve progress extension; progress-no-plans lists it with plans false and answers a
# request for plans without them (the fault progress-plans-withheld does so while it declares plans true);
# progress-seeded names a seed solve parameter and reports the seed set; progress-no-resources declares resources
# false and answers a request for them with null. weighted-sum-only computes the weighted sum only: it refuses a ranked
# selection at its first rank, and the definition's ranked cases do not apply to it. hard-assignment-only supports
# all_visits_assigned hard only, so the cases that select it soft do not apply, whatever they expect.
# gapped-proof claims optimal with a bound below its objective, within its gap tolerances; rounded-bound with a bound a
# hair above it, within the agreement tolerance; both claim it, rank by rank under lexicographic, only where no case of
# the definition holds a better feasible plan for the input and selection, as a server whose claim is true would;
# proves-infeasible answers infeasible, with a proof, for the one case input for which no case of the definition holds a
# feasible plan (its solve check is NOT_TESTED, since nothing confirms the answer); proves-conflict-set does so with a
# certificate, an empty conflict set, from a named checker.
VARIANTS = {
    "short-retention",
    "weighted-sum-only",
    "hard-assignment-only",
    "gapped-proof",
    "rounded-bound",
    "proves-infeasible",
    "proves-conflict-set",
    "schema-per-selection",
    "no-references",
    "no-solutions-by-reference",
    "https-only",
    "no-progress",
    "progress-no-plans",
    "progress-seeded",
    "progress-no-resources",
}
# Not a fault that fails a check alone: the capability does not list the binding in use, so size-limits-declared
# fails and the size checks that need the declared limits are NOT_TESTED (tests/test_runner.py).
UNLISTED_FAULTS = {"omits-binding-limits"}
# Case inputs the infeasible faults and variants answer infeasible for, by the case that holds them.
INFEASIBLE_ON = {
    "refuted-infeasible": "empty-skill-lists",
    "proves-infeasible": "vehicle-skills-absent",
    "proves-conflict-set": "vehicle-skills-absent",
    "conflict-set-unknown-instance": "vehicle-skills-absent",
    "unlisted-certificate-kind": "vehicle-skills-absent",
    "refuted-conflict-set": "visit-outside-window",
}
CHECKER = {
    "id": "com.example/conflict-checker",
    "version": "0.1.0",
    "digest": {"sha256": hashlib.sha256(b"com.example/conflict-checker 0.1.0").hexdigest()},
}
"""The tool the conflict set certificates name, with the SHA-256 of the program as run: a vendor's, which the runner
does not run (solve, Statuses and proofs; schema, Checker)."""
# The case input refuted-optimal claims optimal for: the definition's case of that name holds a better feasible plan.
REFUTED_OPTIMAL_ON = "objectives-with-scales"
CASE_INPUTS = {
    name: json.loads((PACKAGE / "cases" / f"{name}.json").read_text())["request"]["input"]
    for name in (*INFEASIBLE_ON.values(), REFUTED_OPTIMAL_ON)
}
# Each case's plan, with the input it is for: the definition's own feasible plans, which the proof variants check their
# claims against.
CASE_PLANS = [
    (request["input"], request["solution"])
    for request in (json.loads(path.read_text())["request"] for path in sorted((PACKAGE / "cases").glob("*.json")))
    if request.get("solution") is not None
]

AGENT_GUIDANCE = "io.optimizationcontextprotocol/agent-guidance"
OBJECTIVES = [o["id"] for o in DEFINITION["objectives"]]
CONSTRAINTS = [c["id"] for c in DEFINITION["constraints"]]
SCALE = DEFINITION["objectives"][0]["parametersSchema"]
SELECTION_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "objectives": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"enum": OBJECTIVES},
                    "weight": {"type": "number", "exclusiveMinimum": 0},
                    "parameters": SCALE,
                },
                "required": ["id", "weight"],
            },
        },
        "constraints": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"enum": CONSTRAINTS},
                    "instanceId": {"type": "string"},
                    "hardness": {"enum": ["hard", "soft"]},
                    "weight": {"type": "number", "exclusiveMinimum": 0},
                    "parameters": {"type": "object", "maxProperties": 0},
                },
                "required": ["id", "hardness"],
            },
        },
    },
    "required": ["objectives", "constraints"],
}
SOLVE_PARAMETERS_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "maxProperties": 0,
}
# With progress-seeded (and its faults), one solve parameter: the seed, which first fit ignores but reports.
SEEDED_PARAMETERS_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647, "default": 0},
        "threads": {"const": 1, "default": 1},
    },
    "additionalProperties": False,
}
SEEDED = ("progress-seeded", "progress-seed-const", "progress-seed-ignored")
BUDGET = {"minTimeLimitMs": 1, "maxTimeLimitMs": 5000}
# Small limits keep the tests fast; the floor is 128 KiB and 1 MiB (capability, Size limits).
SIZE_LIMITS = {"maxRequestBytes": 256 * 1024, "maxResponseBytes": 1024 * 1024}
FETCH = {"uriSchemes": ["http"], "maxDocumentBytes": 1024 * 1024}
# The https-only variant fetches https only, as a server on the internet does (tests/test_runner.py).
FETCH_HTTPS = {"uriSchemes": ["https"], "maxDocumentBytes": 1024 * 1024}
RETENTION_SECONDS = 600
SERVER_INFO = {"name": "routing-vehicles-test-server", "version": "0.1.0"}
SOLVER = {"name": "first-fit", "version": "0.1.0"}
SUGGESTED = {
    "objectives": [{"id": "minimize_total_distance", "weight": 1}],
    "constraints": [
        {"id": "weight_capacity", "hardness": "hard"},
        {"id": "time_windows", "hardness": "hard"},
        {"id": "shifts", "hardness": "hard"},
        {"id": "all_visits_assigned", "hardness": "hard"},
    ],
}


def _input_schema(fault: str | None) -> dict:
    """The definition's input schema; with requires-more-input, also a currency, a vehicle and every vehicle's
    skills, which no case of the package gives."""
    schema = copy.deepcopy(DEFINITION["inputSchema"])
    if fault == "requires-more-input":
        schema["required"] = [*schema["required"], "currency"]
        vehicles = schema["properties"]["vehicles"]
        vehicles["minItems"] = 1
        vehicles["items"]["required"] = [*vehicles["items"]["required"], "skills"]
        vehicles["items"]["properties"]["skills"]["minItems"] = 1
    return schema


def compact(value: Any) -> bytes:
    """A message or document as JSON without insignificant whitespace, in UTF-8: how a size is measured."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _validator(name: str) -> Draft202012Validator:
    return Draft202012Validator({"$ref": f"{CORE['$id']}#/$defs/{name}"}, registry=REGISTRY)


VALIDATORS = {
    kind: _validator(kind)
    for kind in (
        "GetCapabilityRequest",
        "GetInputSchemaRequest",
        "ValidateRequest",
        "SolveRequest",
        "EvaluateRequest",
        "GetJobRequest",
        "CancelJobRequest",
    )
}
REQUEST_KIND = {
    "get_capability": "GetCapabilityRequest",
    "get_input_schema": "GetInputSchemaRequest",
    "validate": "ValidateRequest",
    "solve": "SolveRequest",
    "start_solve_job": "SolveRequest",
    "get_solve_job": "GetJobRequest",
    "cancel_solve_job": "CancelJobRequest",
    "evaluate": "EvaluateRequest",
}


class Rejected(Exception):
    """The call cannot be answered: a Failure."""

    def __init__(self, code: str, message: str, issues: list | None = None, supported: list | None = None) -> None:
        super().__init__(message)
        self.supported = supported  # with VERSION_MISMATCH on the protocol version: every version this server speaks
        self.code, self.message, self.issues = code, message, issues or []
        self.retryable = False


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


REFERENCES = "io.optimizationcontextprotocol/document-references"
PROGRESS = "io.optimizationcontextprotocol/solve-progress"


def _entry(message: dict, extension_id: str) -> dict | None:
    """The message's entry for an extension: `extensions` is keyed by extension identifier."""
    return (message.get("extensions") or {}).get(extension_id)


def _reference_value(message: dict) -> dict:
    """The value of the message's document references entry, or {} when it lists none."""
    entry = _entry(message, REFERENCES)
    return entry["value"] if entry and isinstance(entry.get("value"), dict) else {}


def _result_entry() -> dict:
    return {REFERENCES: {"version": "0.1.0", "required": True, "value": {"byReference": ["solution"]}}}


def _is_reference(value: object) -> bool:
    """The extension's DocumentReference shape, checked by hand: Core reads it as any JSON object."""
    return (
        isinstance(value, dict)
        and set(value) == {"uri", "digest", "size", "mediaType"}
        and isinstance(value["uri"], str)
        and isinstance(value["digest"], dict)
        and isinstance(value["digest"].get("sha256"), str)
        and isinstance(value["size"], int)
        and value["mediaType"] == "application/json"
    )


def _issue(code: str, path: str, message: str) -> dict:
    return {"code": code, "path": path, "message": message}


def _duplicates(field: str, ids: list[str]) -> list[dict]:
    """DUPLICATE_ID, Core's issue code, at each item whose ID an earlier one has."""
    seen: dict[str, int] = {}
    issues = []
    for i, item_id in enumerate(ids):
        if item_id in seen:
            used = f"{item_id} is already used by /{field}/{seen[item_id]}"
            issues.append(_issue("DUPLICATE_ID", f"/{field}/{i}", used))
        seen.setdefault(item_id, i)
    return issues


def _rank_issues(message: dict, forms: list[str], fault: str | None) -> list[dict]:
    """The rank mistakes, each with one issue at one path (basic/selection, Selected objectives and constraints): a
    ranked selection to a server without `lexicographic` at its first rank; in a ranked selection, an objective
    without its rank or resolution, or a soft instance without its rank, at the item; in a selection without ranks, an
    objective's resolution at the field. A hard instance with a rank is not valid Core, so never gets here."""
    objectives, constraints = message["objectives"], message["constraints"]
    soft = [(i, c) for i, c in enumerate(constraints) if c["hardness"] == "soft"]
    ranks = [f"/objectives/{i}/rank" for i, o in enumerate(objectives) if "rank" in o]
    ranks += [f"/constraints/{i}/rank" for i, c in soft if "rank" in c]
    if not ranks:
        if fault == "accepts-stray-resolution":
            return []
        return [
            _issue("UNSUPPORTED_SELECTION", f"/objectives/{i}/resolution", "a resolution needs a ranked selection")
            for i, o in enumerate(objectives)
            if "resolution" in o
        ]
    if "lexicographic" not in forms:
        return [_issue("UNSUPPORTED_SELECTION", ranks[0], "This server computes the weighted sum only: no ranks")]
    issues = [
        _issue(
            "UNSUPPORTED_SELECTION",
            f"/objectives/{i}",
            "a ranked selection needs every objective's rank and resolution",
        )
        for i, o in enumerate(objectives)
        if "rank" not in o or "resolution" not in o
    ]
    issues += [
        _issue("UNSUPPORTED_SELECTION", f"/constraints/{i}", "a ranked selection needs every soft instance's rank")
        for i, c in soft
        if "rank" not in c
    ]
    return issues


def _rank_issue(issue: dict) -> bool:
    """Whether an issue of the definition's evaluator is one of the rank mistakes, by where it is."""
    path = issue["path"]
    return issue["code"] == "UNSUPPORTED_SELECTION" and (
        path.endswith(("/rank", "/resolution")) or (path.count("/") == 2 and "rank" in issue.get("message", ""))
    )


def _distinct(issues: list[dict]) -> list[dict]:
    """Issues without a repeat of the same code at the same path: one issue for one mistake."""
    seen: set[tuple[str, str]] = set()
    kept = []
    for issue in issues:
        if (issue["code"], issue["path"]) not in seen:
            seen.add((issue["code"], issue["path"]))
            kept.append(issue)
    return kept


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))


def _text(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _too_large(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) > MAX_SAFE_INTEGER
    if isinstance(value, dict):
        return any(_too_large(v) for v in value.values())
    if isinstance(value, list):
        return any(_too_large(v) for v in value)
    return False


def _surrogate(c: str) -> bool:
    return 0xD800 <= ord(c) <= 0xDFFF


def _noncharacter(c: str) -> bool:
    return 0xFDD0 <= ord(c) <= 0xFDEF or ord(c) & 0xFFFE == 0xFFFE


def _has(value: Any, bad: Any, names: bool = True) -> bool:
    """Whether a string or member name (unless not `names`) in the value holds a character `bad` picks."""
    if isinstance(value, str):
        return any(bad(c) for c in value)
    if isinstance(value, list):
        return any(_has(v, bad, names) for v in value)
    if isinstance(value, dict):
        return any((names and _has(k, bad)) or _has(v, bad, names) for k, v in value.items())
    return False


def not_unicode(message: Any, fault: str | None = None) -> str | None:
    """Why a message's strings and member names are not I-JSON's (basic, Message format; RFC 7493, section 2.1), or
    None. Each binding's carrier asks before the message is handled."""
    if fault == "accepts-invalid-solve-id-text" and isinstance(message, dict):
        message = {k: v for k, v in message.items() if k != "solveId"}
    names = fault != "accepts-invalid-member-name"
    if fault != "accepts-lone-surrogate" and _has(message, _surrogate, names):
        return "a string holds a surrogate code point, which I-JSON does not allow"
    if fault != "accepts-noncharacter" and _has(message, _noncharacter, names):
        return "a string holds a noncharacter, which I-JSON does not allow"
    return None


class RoutingServer:
    def __init__(self, fault: str | None = None, job_support: str = "optional", binding: str = "http") -> None:
        if fault is not None and fault not in {*FAULTS, *NOT_TESTED_FAULTS, *VARIANTS, *UNLISTED_FAULTS}:
            raise ValueError(f"unknown fault {fault}")
        self.fault = fault
        self.binding = binding
        # A wrong digest is wrong wherever the served version is named: the capability and every result.
        self.served = REFERENCE | {"digest": {"sha256": "0" * 64}} if fault == "wrong-digest" else APPLIED
        # Solutions returned by reference are kept as files here, for RETENTION_SECONDS at least: the folder lives as
        # long as the server.
        self.store = tempfile.TemporaryDirectory(prefix="routing-vehicles-solutions-")
        self.fetches = None if fault == "no-references" else FETCH_HTTPS if fault == "https-only" else FETCH
        self.solutions = (
            None
            if fault in ("no-references", "no-solutions-by-reference", "ignores-solution-by-reference")
            else {"uriScheme": "file", "retentionSeconds": RETENTION_SECONDS, "access": "anyone_with_uri"}
        )
        self.input_schema = _input_schema(fault)
        # The combined objective forms this server computes: both the definition offers, through its evaluator.
        refuses_ranks = fault in ("weighted-sum-only", "refuses-listed-form")
        self.forms = ["weighted_sum"] if refuses_ranks else ["weighted_sum", "lexicographic"]
        self.job_support = "forbidden" if fault == "jobs-offered-when-forbidden" else job_support
        # How long a done job is kept, as the capability declares it.
        self.retention = 2 if fault in ("short-retention", "job-dropped-early") else RETENTION_SECONDS
        self.jobs: dict[str, dict] = {}
        self.jobs_by_solve: dict[str, str] = {}
        self.lock = threading.Lock()

    # Operations offered ------------------------------------------------------------------------------------------

    def offers(self, operation: str) -> bool:
        if operation == "solve":
            return self.job_support != "required"
        if operation in ("start_solve_job", "get_solve_job", "cancel_solve_job"):
            return self.job_support != "forbidden" or self.fault == "jobs-offered-when-forbidden"
        return operation in REQUEST_KIND

    def request_too_large(self, size: int) -> dict | None:
        """The Failure for a request of `size` bytes over the declared limit, unread: no solve ID (capability, Size
        limits); None when it is within the limit."""
        limit = SIZE_LIMITS["maxRequestBytes"]
        if self.fault == "accepts-oversize-request":
            return None
        if self.fault == "rejects-request-within-limit":
            limit -= 4096
        if size <= limit:
            return None
        return self.failure(
            None,
            "LIMIT_EXCEEDED",
            "The request is larger than this server accepts",
            [_issue("LIMIT_EXCEEDED", "", f"The request is {size} bytes; the limit is {limit} bytes")],
        )

    def response_limited(self, document: dict) -> dict:
        """The answer, or LIMIT_EXCEEDED in its place when it is over the declared response limit."""
        if self.fault == "answers-over-response-limit" or len(compact(document)) <= SIZE_LIMITS["maxResponseBytes"]:
            return document
        return self.failure(document.get("solveId"), "LIMIT_EXCEEDED", "The answer is larger than this server sends")

    def handle(self, operation: str, message: Any) -> dict:
        solve_id = (
            message.get("solveId") if isinstance(message, dict) and isinstance(message.get("solveId"), str) else None
        )
        try:
            if not self.offers(operation):
                raise Rejected("NOT_FOUND", "This server does not offer that operation")
            self.check_message(operation, message)
            resolved = self.resolve(message)
            if operation == "start_solve_job":
                return self.start_solve_job(resolved, message)
            return self.told(getattr(self, operation)(resolved))
        except Rejected as exc:
            if operation in ("get_solve_job", "cancel_solve_job") and exc.code == "NOT_FOUND":
                solve_id = "unknown" if self.fault == "unknown-job-solve-id" else None
            document = self.failure(solve_id, exc.code, exc.message, exc.issues, exc.retryable)
            if exc.supported is not None:
                document["error"]["supportedProtocolVersions"] = exc.supported
            return document

    def told(self, result: dict) -> dict:
        """The result as sent: with what the faults of result messages add to it."""
        if self.fault == "wrong-result-digest" and result["kind"] in ("SolveResult", "EvaluateResult"):
            result["problemDefinition"] = REFERENCE | {"digest": {"sha256": "2" * 64}}
        undeclared = {"undeclared-result-extension": False, "undeclared-required-result-extension": True}
        if self.fault in undeclared and result["kind"].endswith("Result") and result["kind"] != "GetCapabilityResult":
            entry = {"version": "1.0.0", "required": undeclared[self.fault], "value": {}}
            result["extensions"] = result.get("extensions", {}) | {"com.example/undeclared": entry}
        return result

    def failure(
        self, solve_id: str | None, code: str, message: str, issues: list | None = None, retryable_fetch: bool = False
    ) -> dict:
        if self.fault == "leaky-failure":
            message += '\nTraceback (most recent call last):\n  File "server.py", line 1, in handle'
        retryable = code in ("DEADLINE_EXCEEDED",) or retryable_fetch
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "kind": "Failure",
            "solveId": solve_id,
            "error": {"code": code, "message": message, "retryable": retryable, "issues": issues or []},
        }

    # Checks of the call, in the order of the error code table -----------------------------------------------------

    def check_message(self, operation: str, message: Any) -> None:
        kind = REQUEST_KIND[operation]
        if not isinstance(message, dict):
            raise Rejected("INVALID_REQUEST", "The message is not a JSON object")
        if message.get("protocolVersion") != PROTOCOL_VERSION and self.fault != "schema-before-version":
            # Before the Core schema.
            speaks = {
                "version-mismatch-lists-nothing": None,
                "version-mismatch-lists-draft": [PROTOCOL_VERSION, "draft"],
            }.get(self.fault, [PROTOCOL_VERSION])
            raise Rejected("VERSION_MISMATCH", f"This server speaks OCP {PROTOCOL_VERSION} only", supported=speaks)
        if self.fault != "accepts-large-integer" and _too_large(message):
            raise Rejected("INVALID_REQUEST", "The message holds an integer beyond 2^53-1")
        checked = message
        if self.fault == "accepts-unknown-field":
            known = set(CORE["$defs"][kind]["properties"])
            checked = {k: v for k, v in message.items() if k in known}
        errors = list(VALIDATORS[kind].iter_errors(checked))
        if errors:
            # Each error where the validator reports it: a member an object does not allow at that object, such as
            # /constraints/0 for a hard instance with a rank (basic/selection, the table of rank mistakes).
            code = "INVALID_REQUEST" if self.fault == "schema-issue-code" else "INVALID_DATA"
            issues = [_issue(code, "".join(f"/{step}" for step in e.absolute_path), e.message) for e in errors]
            if self.fault == "schema-issue-elsewhere":
                issues = [i | {"path": "/objectives/0"} for i in issues]
            raise Rejected("INVALID_REQUEST", f"The message is not a valid {kind}: {errors[0].message}", issues)
        # A repeated extension is a repeated key, which the binding's parser refuses (basic/extensions).
        extensions = message.get("extensions", {})
        if (
            "problemDefinition" in message
            and self.fault != "no-definition-version-check"
            and not _same_minor(message["problemDefinition"])
            or self.fault == "exact-patch-match"
            and message.get("problemDefinition", REFERENCE) != REFERENCE
        ):
            raise Rejected("VERSION_MISMATCH", "This server solves routing.vehicles 0.3.0 only")
        supported = {REFERENCES} if self.references_entry is not None else set()
        unsupported = [key for key, e in extensions.items() if e["required"] and key not in supported]
        if self.fault != "ignores-required-extension" and unsupported:
            raise Rejected("UNSUPPORTED_EXTENSION", "This server supports the document references extension only")
        if (
            _reference_value(message).get("solutionByReference")
            and self.solutions is None
            and self.fault != "ignores-solution-by-reference"
        ):
            raise Rejected("INVALID_REQUEST", "This server returns no solutions by reference")

    # Documents by reference (extensions/document-references) ---------------------------------------------------------

    @property
    def selection_schema(self) -> dict:
        """The capability's selectionSchema: with hard-assignment-only, all_visits_assigned is hard only."""
        if self.fault != "hard-assignment-only":
            return SELECTION_SCHEMA
        found = copy.deepcopy(SELECTION_SCHEMA)
        found["properties"]["constraints"]["items"]["allOf"] = [
            {
                "if": {"properties": {"id": {"const": "all_visits_assigned"}}},
                "then": {"properties": {"hardness": {"const": "hard"}}},
            }
        ]
        return found

    @property
    def references_entry(self) -> dict | None:
        """The capability's document references entry; None when the server takes and returns no references."""
        if self.fetches is None and self.solutions is None:
            return None
        value = {"fetch": self.fetches, "solutions": self.solutions}
        return {"version": "0.1.0", "required": False, "value": value}

    def resolve(self, message: dict) -> dict:
        """The message with each document reference replaced by its document, fetched and checked."""
        resolved = message
        for field in _reference_value(message).get("byReference", []) if self.references_entry else []:
            value = message.get(field)
            if not _is_reference(value):
                raise Rejected("INVALID_REQUEST", f"The {field} is not a DocumentReference")
            if resolved is message:
                resolved = dict(message)
            resolved[field] = self.fetch(field, value)
        return resolved

    def fetch(self, field: str, reference: dict) -> dict:
        scheme = reference["uri"].split(":", 1)[0].lower()
        if self.fetches is None or scheme not in self.fetches["uriSchemes"]:
            raise Rejected(
                "DOCUMENT_UNAVAILABLE",
                "This server does not fetch from that URI",
                [_issue("DOCUMENT_UNAVAILABLE", f"/{field}/uri", f"the scheme {scheme} is not fetched")],
            )
        maximum = self.fetches["maxDocumentBytes"]
        if reference["size"] > maximum and self.fault != "fetches-oversize-reference":
            raise Rejected(
                "LIMIT_EXCEEDED",
                "The referenced document is larger than this server fetches",
                [_issue("LIMIT_EXCEEDED", f"/{field}/size", f"{reference['size']} bytes; the limit is {maximum}")],
            )
        # A test server only: it fetches from loopback, which a real server's fetch policy refuses.
        read = maximum + 1 if self.fault == "ignores-size" else reference["size"] + 1
        try:
            with urllib.request.urlopen(reference["uri"], timeout=30) as response:  # noqa: S310 (scheme checked)
                data = response.read(read)
        except OSError as exc:
            failure = Rejected(
                "DOCUMENT_UNAVAILABLE",
                "The referenced document could not be fetched",
                [_issue("DOCUMENT_UNAVAILABLE", f"/{field}/uri", type(exc).__name__)],
            )
            failure.retryable = True
            raise failure from None
        if reference["size"] > maximum:  # fetches-oversize-reference: fetched, then refused
            raise Rejected("LIMIT_EXCEEDED", "The referenced document is larger than this server fetches")
        if len(data) != reference["size"] and self.fault != "ignores-size":
            raise Rejected(
                "DOCUMENT_UNAVAILABLE",
                "The referenced document does not have the reference's size",
                [_issue("DOCUMENT_UNAVAILABLE", f"/{field}/size", f"the document is not {reference['size']} bytes")],
            )
        if hashlib.sha256(data).hexdigest() != reference["digest"]["sha256"] and self.fault != "ignores-digest":
            raise Rejected(
                "DOCUMENT_UNAVAILABLE",
                "The referenced document does not match its digest",
                [_issue("DOCUMENT_UNAVAILABLE", f"/{field}/digest", "the SHA-256 differs")],
            )
        try:
            document = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            document = None
        if not isinstance(document, dict):
            raise Rejected("INVALID_REQUEST", "The referenced document is not a JSON object")
        return document

    def keep(self, solution: dict) -> dict:
        """Keep a solution as a file and return a reference to it."""
        data = compact(solution)
        target = Path(self.store.name) / f"{uuid.uuid4()}.json"
        target.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        if self.fault == "wrong-solution-digest":
            digest = "0" * 64
        return {
            "uri": target.as_uri(),
            "digest": {"sha256": digest},
            "size": len(data),
            "mediaType": "application/json",
        }

    def selection_issues(self, message: dict) -> list[dict]:
        """An objective or constraint instance used twice, a time limit outside the budget, and the selection
        schema's own errors: each an issue in the result (basic, Issues; capability, Budget)."""
        issues = _duplicates("objectives", [o["id"] for o in message["objectives"]])
        if self.fault != "accepts-duplicate-instance":
            issues += _duplicates("constraints", [c.get("instanceId", c["id"]) for c in message["constraints"]])
        issues += _rank_issues(message, self.forms, self.fault)
        if "budget" in message and self.fault != "clamps-time-limit":
            limit = message["budget"]["timeLimitMs"]
            if not BUDGET["minTimeLimitMs"] <= limit <= BUDGET["maxTimeLimitMs"]:
                issues.append(
                    _issue("UNSUPPORTED_SELECTION", "/budget/timeLimitMs", f"{limit} ms is outside 1 to 5000 ms")
                )
        selection = {"objectives": message["objectives"], "constraints": message["constraints"]}
        if self.fault == "accepts-undeclared-objective":
            selection["objectives"] = [o for o in selection["objectives"] if o["id"] in OBJECTIVES]
        for error in Draft202012Validator(self.selection_schema).iter_errors(selection):
            path = "".join(f"/{step}" for step in error.absolute_path)
            issues.append(_issue("UNSUPPORTED_SELECTION", path or "/objectives", error.message))
        return _distinct(issues)

    def applied(self, message: dict) -> dict:
        scale = 2 if self.fault == "extra-default-parameter" else 1  # the definition's default is 1
        objectives = [
            {"id": o["id"], "weight": o["weight"]}
            # A ranked selection's ranks and resolutions, as sent (with accepts-stray-resolution, a resolution without
            # ranks too).
            | {name: o[name] for name in ("rank", "resolution") if name in o}
            | {"parameters": {"scale": scale} | o.get("parameters", {})}
            for o in message["objectives"]
        ]
        constraints = []
        for c in message["constraints"]:
            constraints.append(
                {
                    "id": c["id"],
                    "instanceId": c.get("instanceId", c["id"]),
                    "hardness": c["hardness"],
                    "weight": c.get("weight") if c["hardness"] == "soft" else None,
                    "parameters": dict(c.get("parameters", {})),
                }
                | ({"rank": c["rank"]} if "rank" in c else {})
            )
        return {"objectives": objectives, "constraints": constraints}

    def problem_issues(self, message: dict, held_back: bool = False) -> list[dict]:
        """Every issue of the problem fields, each once, in two steps (server/validate, Rules). First the schemas and
        the selection's form: the selection against what the capability offers, the input against the server's input
        schema, Selection's rules (a repeated ID, ranks and resolutions), the solve parameters and the budget. Then the
        definition's checks of the input, of each selected item and the whole selection, and of the data the
        selection needs, as its evaluator makes them, only when the input and the selection pass the first step (and
        not `held_back`, as by an evaluated solution that breaks its schema): a refused solve parameter or time limit
        holds back nothing, since no definition check reads it."""
        issues = self.selection_issues(message)
        schema_errors = held_back or any(
            i["code"] == "UNSUPPORTED_SELECTION" and not _rank_issue(i) and i["path"] != "/budget/timeLimitMs"
            for i in issues
        )
        checker = Draft202012Validator.FORMAT_CHECKER
        validator = Draft202012Validator(self.input_schema, registry=REGISTRY, format_checker=checker)
        for error in validator.iter_errors(message["input"]):
            path = "/input" + "".join(f"/{step}" for step in error.absolute_path)
            if error.validator == "required":
                missing = [p for p in error.validator_value if p not in error.instance]
                issues += [_issue("INVALID_DATA", f"{path}/{p}", error.message) for p in missing]
            else:
                issues.append(_issue("INVALID_DATA", path, error.message))
        schema_errors = schema_errors or any(i["code"] == "INVALID_DATA" for i in issues)
        if self.fault in SEEDED:
            for error in Draft202012Validator(SEEDED_PARAMETERS_SCHEMA).iter_errors(message.get("solveParameters", {})):
                issues.append(_issue("UNSUPPORTED_SELECTION", "/solveParameters", error.message))
        elif "solveParameters" in message and message["solveParameters"]:
            issues.append(_issue("UNSUPPORTED_SELECTION", "/solveParameters", "This server takes no solve parameters"))
        if schema_errors:
            return _distinct(issues)
        found = evaluator.evaluate({"input": message["input"], **self.applied(message)})["issues"]
        if self.fault == "misses-issue":
            found = [i for i in found if i["code"] != "MATRIX_SHAPE"]
        if self.fault == "accepts-duplicate-instance":
            found = [i for i in found if not (i["code"] == "DUPLICATE_ID" and i["path"].startswith("/constraints/"))]
        if "lexicographic" not in self.forms or self.fault == "accepts-stray-resolution":
            # The definition's rank checks are for a server that computes lexicographic; this one refuses ranks
            # itself, at the first, and accepts-stray-resolution ignores a stray resolution.
            found = [i for i in found if not _rank_issue(i)]
        return _distinct(issues + found)

    # The operations --------------------------------------------------------------------------------------------

    def get_capability(self, _message: dict) -> dict:
        digest = self.served["digest"]["sha256"]
        lock = copy.deepcopy(LOCK)
        if self.fault == "stale-lock":
            lock["version"] = "0.2.0"
        listed_lock = copy.deepcopy(lock)
        if self.fault == "listed-lock-differs":
            listed_lock["title"] += " (another build)"
        extra = {"lists-unoffered-form": ["com.example/minimax"], "refuses-listed-form": ["lexicographic"]}
        forms = [*self.forms, *extra.get(self.fault, [])]
        metrics = []
        parameters = copy.deepcopy(SEEDED_PARAMETERS_SCHEMA if self.fault in SEEDED else SOLVE_PARAMETERS_SCHEMA)
        if self.fault == "progress-seed-const":
            parameters["properties"]["seed"] = {"const": 0}
        if self.fault == "solve-parameters-reject-empty":
            parameters["minProperties"] = 1
        units = {m["id"]: m["unit"] for m in DEFINITION["metrics"]}
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "kind": "GetCapabilityResult",
            "serverInfo": SERVER_INFO,
            "problemDefinition": REFERENCE
            | {
                "digest": {"sha256": digest},
                "lock": lock,
                "inputSchema": DEFINITION["inputSchema"],
                "solutionSchema": DEFINITION["solutionSchema"],
            },
            "objectives": [
                {
                    "id": o["id"],
                    "direction": "maximize"
                    if self.fault == "flipped-direction" and o is DEFINITION["objectives"][0]
                    else o["direction"],
                    "parametersSchema": o["parametersSchema"],
                    "unit": units[o["metric"]],
                }
                for o in DEFINITION["objectives"]
            ],
            "constraints": [
                {
                    "id": c["id"],
                    "supportedHardness": ["hard"]
                    if self.fault == "hard-assignment-only" and c["id"] == "all_visits_assigned"
                    else ["hard", "soft"],
                    "weighted": True,
                    "multipleInstances": False,
                    "parametersSchema": c["parametersSchema"],
                    "unit": c["unit"],
                }
                for c in DEFINITION["constraints"]
            ],
            "metrics": metrics,
            "combinedObjectiveForms": forms,
            "certificateKinds": {
                "unlisted-certificate-kind": [],
                "uncarried-certificate-kind": ["conflict_set", "com.example/farkas"],
            }.get(self.fault, ["conflict_set"]),
            "problemDefinitions": (
                [REFERENCE | {"version": "0.1.0", "digest": self.served["digest"], "lock": None}]
                if self.fault == "unlisted-served-version"
                else [copy.deepcopy(self.served) | {"lock": listed_lock}]
            ),
            "vendorData": [],
            "openEnums": [],
            "selectionSchema": self.selection_schema,
            "suggestedSelection": copy.deepcopy(SUGGESTED),
            "solveParametersSchema": parameters,
            "repeatable": True,
            "budget": BUDGET,
            "sizeLimits": {} if self.fault == "omits-binding-limits" else {self.binding: SIZE_LIMITS},
            "jobSupport": self.job_support,
            "jobs": None
            if self.job_support == "forbidden"
            else {
                "access": "anyone_with_job_id",
                "retentionSeconds": self.retention,
                "maxUnfinishedPerCaller": None,
                "keptAcrossRestart": False,
            },
            "limitations": [
                "First fit: found plans are reported feasible at best, never optimal",
                "The time limit is not used: first fit stops on its own",
                "A test server: it fetches documents from loopback, which a real server would refuse",
                "Solutions by reference are files on this machine",
                *(["x" * (SIZE_LIMITS["maxResponseBytes"] + 1)] if self.fault == "answers-over-response-limit" else []),
            ],
        } | ({"extensions": self.extensions} if self.extensions else {})

    @property
    def extensions(self) -> dict:
        """Document references when configured; over MCP, agent guidance, whose start guide `ocp_context`
        the MCP server offers."""
        entries = {REFERENCES: self.references_entry} if self.references_entry is not None else {}
        if self.fault != "no-progress":
            value = {
                "plans": self.fault != "progress-no-plans",
                "bounds": self.fault == "progress-bound-falls",
                "resources": self.fault != "progress-no-resources",
                "seedParameter": "/seed" if self.fault in SEEDED else None,
                "threadsParameter": "/threads" if self.fault in SEEDED else None,
                "searchStart": "whenever" if self.fault == "progress-bad-search-start" else "before_model_build",
            }
            entries[PROGRESS] = {"version": "0.3.0", "required": False, "value": value}
        if self.binding == "mcp" and self.fault != "no-context-tool":
            entries[AGENT_GUIDANCE] = {"version": "0.1.0", "required": False, "value": {}}
        return entries

    def selection_input_schema(self, message: dict) -> dict:
        """The input schema for an accepted selection: the server's, and with schema-per-selection also what the
        selection makes required. Validate still checks the input against the server's schema only, so a missing
        field the selection needs is reported as the definition reports it, MISSING_REQUIRED_DATA."""
        schema = copy.deepcopy(self.input_schema)
        if self.fault != "schema-per-selection":
            return schema
        chosen = {(c["id"], c["hardness"]) for c in message["constraints"]}
        vehicle, visit = schema["properties"]["vehicles"]["items"], schema["properties"]["visits"]["items"]
        if any(c == "volume_capacity" for c, _ in chosen):
            vehicle["properties"]["capacity"]["required"] = [*vehicle["properties"]["capacity"]["required"], "volume"]
            visit["properties"]["demand"]["required"] = [*visit["properties"]["demand"]["required"], "volume"]
        if ("all_visits_assigned", "soft") in chosen:
            visit["required"] = [*visit["required"], "unassignedPenalty"]
        return schema

    def get_input_schema(self, message: dict) -> dict:
        issues = self.selection_issues(message)
        valid = not issues
        required = []
        if valid:
            chosen = {(c["id"], c["hardness"]) for c in message["constraints"]}
            if any(c == "volume_capacity" for c, _ in chosen):
                required.append(
                    {"path": "/input/vehicles/-/capacity/volume", "reason": "volume_capacity", "unit": "m3"}
                )
                required.append({"path": "/input/visits/-/demand/volume", "reason": "volume_capacity", "unit": "m3"})
            if ("all_visits_assigned", "soft") in chosen:
                required.append(
                    {"path": "/input/visits/-/unassignedPenalty", "reason": "a soft all_visits_assigned", "unit": None}
                )
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "kind": "GetInputSchemaResult",
            "problemDefinition": self.served,
            "valid": valid,
            "appliedSelection": self.applied(message) if valid else None,
            "inputSchema": self.selection_input_schema(message) if valid else None,
            "requiredFields": required,
            "recommendedFields": [],
            "issues": issues,
        }

    def validate(self, message: dict) -> dict:
        issues = self.problem_issues(message)
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "kind": "ValidateResult",
            "solveId": message["solveId"],
            "valid": not issues,
            "issues": issues,
        }

    def solve(self, message: dict, direct: bool = True) -> dict:
        result = self.solve_result(message)
        if direct and self.fault == "wrong-solve-id":
            result["solveId"] += "-x"
        return result

    def solve_result(self, message: dict) -> dict:
        issues = self.problem_issues(message)
        applied = None if issues else self.applied(message)
        base = {
            "protocolVersion": PROTOCOL_VERSION,
            "kind": "SolveResult",
            "solveId": message["solveId"],
            "problemDefinition": self.served,
            "objectiveBound": None,
            "provenance": {
                "implementation": SERVER_INFO,
                "solver": SOLVER,
                "solveId": message["solveId"],
                "solveParameters": self.solve_parameters_used(message),
                "limitations": ["First fit: no optimality claim"],
                "fingerprints": self.fingerprints(message, applied),
            },
        }
        nothing = {"solution": None, "combinedObjective": None, "proof": None, "metrics": [], "constraints": []}
        if issues:
            return (
                base
                | nothing
                | {"appliedSelection": None, "issues": issues, "status": "unknown", "termination": "invalid_request"}
            )
        if self.fault in INFEASIBLE_ON and message["input"] == CASE_INPUTS[INFEASIBLE_ON[self.fault]]:
            return (
                base
                | nothing
                | {
                    "appliedSelection": applied,
                    "issues": [],
                    "status": "infeasible",
                    "termination": "completed",
                    "proof": self.infeasibility_proof(),
                }
                | self.extension_entries(self.progress(message, "infeasible", None, None))
            )
        solution = self.first_fit(message["input"], applied)
        measured = self.measure(message["input"], applied, solution)
        if measured is None:  # the plan would break a rule: never returned
            return (
                base
                | nothing
                | {"appliedSelection": applied, "issues": [], "status": "unknown", "termination": "completed"}
                | self.extension_entries(self.progress(message, "unknown", None, None))
            )
        status, proof = ("feasible" if self.keeps_hard(applied, measured) else "unknown"), None
        if self.fault == "feasible-outside-window":
            status = "feasible"
        # The proof and bound faults and variants shift a number: a ranked selection's list is left as it is.
        number = not isinstance(measured["combinedObjective"], list)
        if self.fault == "unproven-optimum":
            status = "optimal"
            claimed = measured["combinedObjective"] + 5 if number else [v + 5 for v in measured["combinedObjective"]]
            proof = {
                "claim": "optimal",
                "kind": "solver_reported",
                "objective": claimed,
                "bound": claimed,
                "relativeGapTolerance": 0,
                "absoluteGapTolerance": 0,
            }
        combined = measured["combinedObjective"]
        if (
            self.fault == "refuted-optimal"
            and number
            and status == "feasible"
            and message["input"] == CASE_INPUTS[REFUTED_OPTIMAL_ON]
        ):
            status = "optimal"
            proof = {
                "claim": "optimal",
                "kind": "solver_reported",
                "objective": combined,
                "bound": combined,
                "relativeGapTolerance": 0,
                "absoluteGapTolerance": 0,
            }
            base = base | {"objectiveBound": combined}
        if (
            self.fault in ("gapped-proof", "rounded-bound", "gap-beyond-tolerance")
            or self.fault == "bound-above-objective"
            and number
        ) and status == "feasible":
            # bound-above-objective's bound is 5 above: only where no case plan beats that either, so that only the
            # server's own plan does.
            beaten = combined + 5 if self.fault == "bound-above-objective" else combined
            if self.case_plan_beats(message["input"], applied, beaten):
                beaten = None
        else:
            beaten = None
        if beaten is not None:
            # A gap within the proof's relative tolerance; a bound 1e-7 above, inside the absolute agreement
            # tolerance (1e-6); a gap of a thousandth, ten times the relative gap tolerance; a bound 5 above, which
            # the plan itself beats. Under lexicographic, each rank alike.
            def shifted(value: float) -> float:
                return (
                    value
                    + {
                        "gapped-proof": -1e-5 * abs(value),
                        "rounded-bound": 1e-7,
                        "gap-beyond-tolerance": -max(1.0, 1e-3 * abs(value)),
                        "bound-above-objective": 5,
                    }[self.fault]
                )

            bound = [shifted(v) for v in combined] if isinstance(combined, list) else shifted(combined)
            status = "optimal"
            proof = {
                "claim": "optimal",
                "kind": "solver_reported",
                "objective": combined,
                "bound": bound,
                "relativeGapTolerance": 1e-4,
                "absoluteGapTolerance": 1e-10,
            }
            if self.fault != "bound-above-objective":
                base = base | {"objectiveBound": bound}
        if (
            self.fault == "combined-beats-bound"
            and number
            and status == "feasible"
            and not self.case_plan_beats(message["input"], applied, combined + 5)
        ):
            base = base | {"objectiveBound": combined + 5}
        if self.fault == "progress-bound-falls" and number and _entry(message, PROGRESS) is not None:
            base = base | {"objectiveBound": combined - 2}  # the last of two bounds, the second below the first
        by_reference = _reference_value(message).get("solutionByReference") and self.solutions is not None
        if by_reference:
            solution = self.keep(solution)
        return (
            base
            | measured
            | {
                "appliedSelection": applied,
                "issues": [],
                "status": status,
                "termination": "completed",
                "solution": solution,
                "proof": proof,
            }
            | self.extension_entries(
                (_result_entry() if by_reference else {})
                | self.progress(message, status, solution, measured["combinedObjective"])
            )
        )

    def fingerprints(self, message: dict, applied: dict | None) -> dict:
        """The digests that tie a result to what was solved: the RFC 8785 SHA-256 of the input as received (its
        references resolved) and of the applied selection, objectives by `id` and instances by `instanceId` (null when
        none was applied); the definition's is the result's problemDefinition.digest (solve, Provenance)."""
        if self.fault == "input-fingerprint-of-bytes":
            given = {"sha256": hashlib.sha256(compact(message["input"])).hexdigest()}
        else:
            given = fingerprint(message["input"])
        selection = None
        if applied is not None:
            ordered = {
                "objectives": sorted(applied["objectives"], key=lambda o: o["id"].encode("utf-16-be")),
                "constraints": sorted(applied["constraints"], key=lambda c: c["instanceId"].encode("utf-16-be")),
            }
            if self.fault == "selection-fingerprint-as-sent":  # the selection sent, without the defaults applied
                ordered = {"objectives": message["objectives"], "constraints": message["constraints"]}
            selection = fingerprint(ordered)
        return {"input": given, "selection": selection}

    def infeasibility_proof(self) -> dict:
        """The proof an infeasible answer carries: the solver's word, or a conflict set certificate."""
        if self.fault == "proves-infeasible" or self.fault == "refuted-infeasible":
            return {"claim": "infeasible", "kind": "solver_reported"}
        named = ["no_such_instance"] if self.fault == "conflict-set-unknown-instance" else []
        return {
            "claim": "infeasible",
            "kind": "conflict_set",
            "checker": CHECKER,
            "data": {"instances": named, "minimal": True},
        }

    @staticmethod
    def extension_entries(entries: dict) -> dict:
        return {"extensions": entries} if entries else {}

    # Solve progress (extensions/solve-progress) ------------------------------------------------------------------

    def progress(self, message: dict, status: str, solution: Any, objective: Any) -> dict:
        """The result's solve progress entry, for a request that asks: the first-fit plan is the one incumbent, found as
        the search started, in a search of 0 ms: first fit is quick, and no report may claim more than the call's
        wall-clock time."""
        asked = _entry(message, PROGRESS)
        if self.fault == "no-progress" or (asked is None and self.fault != "progress-unasked"):
            return {}
        plans = bool(((asked or {}).get("value") or {}).get("plans")) and self.fault not in (
            "progress-no-plans",
            "progress-plans-withheld",
        )
        incumbents = []
        if status in ("feasible", "optimal"):
            plan = solution if plans else None
            if self.fault == "progress-worsens":
                incumbents.append({"elapsedMs": 0, "combinedObjective": objective - 1, "solution": None})
            reported = objective + 5 if self.fault == "progress-misreports-objective" else objective
            incumbents.append({"elapsedMs": 0, "combinedObjective": reported, "solution": plan})
            if self.fault == "progress-misreports-objective":
                incumbents.append({"elapsedMs": 0, "combinedObjective": objective, "solution": plan})
        search = message["budget"]["timeLimitMs"] + 1 if self.fault == "progress-past-limit" else 0
        bounds = []
        if self.fault == "progress-bound-falls" and isinstance(objective, int | float):
            bounds = [
                {"elapsedMs": 0, "objectiveBound": objective - 1},
                {"elapsedMs": 0, "objectiveBound": objective - 2},
            ]
        value = {
            "timeBasis": "server_reported",
            "plans": plans,
            "searchMs": search,
            "incumbents": incumbents,
            "bounds": bounds,
        }
        if ((asked or {}).get("value") or {}).get("resources") or self.fault == "progress-resources-unasked":
            value["resources"] = (
                None
                if self.fault == "progress-no-resources"
                else {
                    "basis": "server_reported",
                    "cpuMs": 99 if self.fault == "progress-cpu-beyond-cores" else 0,
                    "peakMemoryBytes": None,
                    "hardware": {"cpuModel": None, "logicalCores": 1},
                }
            )
        return {PROGRESS: {"version": "0.3.0", "required": False, "value": value}}

    def solve_parameters_used(self, message: dict) -> dict:
        """The solve parameters a result reports: the seed, its default filled in, for a seeded server (with
        progress-seed-ignored, always the default)."""
        if self.fault not in SEEDED:
            return {}
        sent = (message.get("solveParameters") or {}).get("seed", 0)
        return {"seed": 0 if self.fault == "progress-seed-ignored" else sent, "threads": 1}

    def first_fit(self, problem: dict, applied: dict) -> dict:
        """Each visit on the first vehicle that has its skills (its preassigned vehicle, if it has one) and room for
        it, at the earliest time it can start; a visit that fits nowhere stays unassigned. With feasible-outside-window,
        time windows are not looked at."""
        hard = {c["id"] for c in applied["constraints"] if c["hardness"] == "hard"}
        index = {node: i for i, node in enumerate(problem["matrix"]["nodes"])}
        durations = problem["matrix"]["durations"]
        windows = "time_windows" in hard and self.fault != "feasible-outside-window"
        times = [_when(v["shift"]["start"]) for v in problem["vehicles"] if "shift" in v]
        if self.fault != "feasible-outside-window":
            times += [_when(v["timeWindow"]["start"]) for v in problem["visits"] if "timeWindow" in v]
        start = min(times, default=FALLBACK_START)
        routes = {
            v["id"]: {
                "vehicle": v,
                "stops": [],
                "weight": 0,
                "volume": 0,
                "clock": _when(v["shift"]["start"]) if "shift" in v else start,
                "here": problem["depot"],
            }
            for v in problem["vehicles"]
        }
        for visit in problem["visits"]:
            candidates = [visit["preassignedVehicle"]] if "preassignedVehicle" in visit else list(routes)
            for vehicle_id in candidates:
                route = routes[vehicle_id]
                vehicle = route["vehicle"]
                if not set(visit.get("requiredSkills", [])) <= set(vehicle.get("skills", [])):
                    continue
                arrival = route["clock"] + timedelta(seconds=durations[index[route["here"]]][index[visit["id"]]])
                begin = arrival
                if "timeWindow" in visit and self.fault != "feasible-outside-window":
                    begin = max(arrival, _when(visit["timeWindow"]["start"]))
                end = begin + timedelta(seconds=visit.get("serviceTime", 0))
                back = end + timedelta(seconds=durations[index[visit["id"]]][index[problem["depot"]]])
                forced = "preassignedVehicle" in visit
                if not forced:
                    weight = route["weight"] + visit["demand"]["weight"]
                    volume = route["volume"] + visit["demand"].get("volume", 0)
                    if weight > vehicle["capacity"]["weight"]:
                        continue
                    if "volume" in vehicle["capacity"] and volume > vehicle["capacity"]["volume"]:
                        continue
                    if windows and "timeWindow" in visit and begin > _when(visit["timeWindow"]["end"]):
                        continue
                    if "shifts" in hard and "shift" in vehicle and back > _when(vehicle["shift"]["end"]):
                        continue
                route["stops"].append({"visit": visit["id"], "start": _text(begin)})
                route["weight"] += visit["demand"]["weight"]
                route["volume"] += visit["demand"].get("volume", 0)
                route["clock"], route["here"] = end, visit["id"]
                break
        return {
            "routes": [
                {
                    "vehicle": vehicle_id,
                    "departure": _text(_when(r["vehicle"]["shift"]["start"]) if "shift" in r["vehicle"] else start),
                    "stops": r["stops"],
                }
                for vehicle_id, r in routes.items()
                if r["stops"]
            ]
        }

    def case_plan_beats(self, problem: dict, applied: dict, combined: float) -> bool:
        """Whether a plan of the definition's cases for this input keeps every rule and hard instance of the selection
        and has a lower combined objective than this one, as the reference evaluator measures it."""
        for plan_input, plan in CASE_PLANS:
            if plan_input != problem:
                continue
            measured = self.measure(problem, applied, plan)
            if measured is not None and self.keeps_hard(applied, measured) and measured["combinedObjective"] < combined:
                return True
        return False

    def keeps_hard(self, applied: dict, measured: dict) -> bool:
        hard = {c["instanceId"]: c["id"] for c in applied["constraints"] if c["hardness"] == "hard"}
        within = {c["id"]: c["satisfiedWithin"] for c in DEFINITION["constraints"]}
        return all(
            c["violation"] is not None and c["violation"] <= within[hard[c["instanceId"]]]
            for c in measured["constraints"]
            if c["instanceId"] in hard
        )

    def measure(self, problem: dict, applied: dict, solution: dict) -> dict | None:
        """The numbers of a plan, computed by the reference evaluator (computed by this server's call); None when the
        plan breaks a rule."""
        answer = evaluator.evaluate({"input": problem, **applied, "solution": solution})
        if not answer["valid"]:
            return None
        metrics, combined = answer["metrics"], answer["combinedObjective"]
        if self.fault == "wrong-metric":
            metrics = [m | {"value": m["value"] + 1} for m in metrics]
        if self.fault == "wrong-combined-objective":
            combined = [v + 1 for v in combined] if isinstance(combined, list) else combined + 1
        metric_units = {m["id"]: m["unit"] for m in DEFINITION["metrics"]}
        constraint_units = {c["id"]: c["unit"] for c in DEFINITION["constraints"]}
        if self.fault == "resolved-metric-unit":
            metric_units["unassigned_penalty"] = "KRW"
        if self.fault == "penalty-unit-of-violation":
            constraint_units["all_visits_assigned"] = next(
                c["penaltyUnit"] for c in DEFINITION["constraints"] if c["id"] == "all_visits_assigned"
            )
        id_of = {a["instanceId"]: a["id"] for a in applied["constraints"]}
        return {
            "combinedObjective": combined,
            "metrics": [m | {"unit": metric_units[m["id"]]} for m in metrics],
            "constraints": [
                c
                | {
                    "id": id_of[c["instanceId"]],
                    "unit": constraint_units[id_of[c["instanceId"]]],
                }
                for c in answer["constraints"]
            ],
        }

    def evaluate(self, message: dict) -> dict:
        base = {
            "protocolVersion": PROTOCOL_VERSION,
            "kind": "EvaluateResult",
            "solveId": message["solveId"],
            "problemDefinition": self.served,
            "evaluator": SOLVER | {"name": "routing.vehicles reference evaluator"},
            "limitations": ["Measures one plan; no optimality proof"],
        }
        # The solution's shape is checked in the first step with the input's, and holds back the definition's checks
        # too, since the Evaluator reads the solution (server/validate, Rules; evaluate checks in the same steps).
        checker = Draft202012Validator.FORMAT_CHECKER
        validator = Draft202012Validator(DEFINITION["solutionSchema"], registry=REGISTRY, format_checker=checker)
        shape = [
            _issue("INVALID_DATA", "/solution" + "".join(f"/{step}" for step in error.absolute_path), error.message)
            for error in validator.iter_errors(message["solution"])
        ]
        issues = _distinct(self.problem_issues(message, held_back=bool(shape)) + shape)
        # The selection applied, defaults filled in; null when the input or selection has issues (evaluate).
        base["appliedSelection"] = None if issues else self.applied(message)
        applied = self.applied(message)
        if not issues:
            issues = evaluator.evaluate({"input": message["input"], **applied, "solution": message["solution"]})[
                "issues"
            ]
        if issues:
            return base | {
                "valid": False,
                "combinedObjective": None,
                "metrics": [],
                "constraints": [],
                "issues": issues,
            }
        return base | self.measure(message["input"], applied, message["solution"]) | {"valid": True, "issues": []}

    # Solve jobs --------------------------------------------------------------------------------------------------

    def start_solve_job(self, message: dict, sent: dict | None = None) -> dict:
        """`message` with its references resolved; `sent`, as the client sent it, decides whether two job requests
        are the same (basic, Solve IDs: a reference is compared as itself)."""
        sent = message if sent is None else sent
        if self.problem_issues(message):
            return self.solve_result(message)  # a request with issues is answered directly, and no job is created
        races = self.fault == "job-repeat-races"
        looked_up_early = self.jobs_by_solve.get(message["solveId"])
        if races:
            time.sleep(0.2)
        with self.lock:
            existing = looked_up_early if races else self.jobs_by_solve.get(message["solveId"])
            if existing:
                job = self.jobs[existing]
                if job["sent"] != sent and self.fault != "job-conflict-ignored":
                    raise Rejected("SOLVE_ID_CONFLICT", "This solve ID was used for a different request")
                if self.fault != "job-not-idempotent":
                    return self.public(job)
            job_id = str(uuid.uuid4())
            job = {
                "request": copy.deepcopy(message),
                "sent": copy.deepcopy(sent),
                "document": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "kind": "SolveJob",
                    "jobId": job_id,
                    "solveId": message["solveId"],
                    "state": "running",
                    "outcome": None,
                    "cancelRequested": False,
                    "createdAt": _now(),
                    "updatedAt": _now(),
                    "expiresAt": self.expiry(),
                },
            }
            self.jobs[job_id] = job
            self.jobs_by_solve[message["solveId"]] = job_id
        threading.Thread(target=self.run_job, args=(job,), daemon=True).start()
        return self.public(job)

    def run_job(self, job: dict) -> None:
        time.sleep(0.1)  # long enough for a client to see the job running
        with self.lock:
            document = job["document"]
            if document["cancelRequested"]:
                outcome = self.solve_result(job["request"])
                outcome.update(
                    status="unknown",
                    termination="cancelled",
                    solution=None,
                    combinedObjective=None,
                    proof=None,
                    metrics=[],
                    constraints=[],
                )
            else:
                outcome = self.solve(job["request"], direct=False)
            if self.fault == "wrong-metric-in-jobs":
                outcome["metrics"] = [m | {"value": m["value"] + 1} for m in outcome["metrics"]]
            document.update(state="done", outcome=self.told(outcome), updatedAt=_now(), expiresAt=self.expiry())
        kept = self.retention / 2 if self.fault == "job-dropped-early" else self.retention + 0.1
        timer = threading.Timer(kept, self.drop, args=(document,))
        timer.daemon = True
        timer.start()

    def expiry(self) -> str:
        return (datetime.now(UTC) + timedelta(seconds=self.retention)).isoformat().replace("+00:00", "Z")

    def drop(self, document: dict) -> None:
        with self.lock:
            self.jobs.pop(document["jobId"], None)
            if self.jobs_by_solve.get(document["solveId"]) == document["jobId"]:
                del self.jobs_by_solve[document["solveId"]]

    def public(self, job: dict) -> dict:
        return copy.deepcopy(job["document"])

    def find(self, message: dict) -> dict:
        job = self.jobs.get(message["jobId"])
        if job is None:
            raise Rejected("NOT_FOUND", "No such job")
        return job

    def get_solve_job(self, message: dict) -> dict:
        with self.lock:
            return self.public(self.find(message))

    def cancel_solve_job(self, message: dict) -> dict:
        with self.lock:
            job = self.find(message)
            if job["document"]["state"] != "done" or self.fault == "cancel-marks-done-job":
                job["document"].update(cancelRequested=True, updatedAt=_now())
            return self.public(job)


def _same_minor(reference: dict) -> bool:
    """The patch version is ignored: same ID, major and minor (basic/versioning, How a server matches a version)."""
    minor = lambda v: v.split("-")[0].split(".")[:2]  # noqa: E731
    return reference["id"] == REFERENCE["id"] and minor(reference["version"]) == minor(REFERENCE["version"])
