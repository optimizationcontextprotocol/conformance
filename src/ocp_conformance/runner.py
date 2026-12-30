"""Runs every check against one server over one binding, and keeps what they share: the capability, the package of
the served definition, and the requests built from them.

The checks are in one module per layer of the specification's conformance page (`protocol`, `capability`,
`definition`). Every check names the rule it enforces (a page and section of the specification). Every check runs,
whatever happened before it; one that cannot run is NOT_TESTED, never a pass.
"""

from __future__ import annotations

import copy
import json
import time
import uuid
from typing import Any

from . import capability, definition, limits, progress, protocol, schema
from .binding import Binding, Reply
from .common import CAPABILITY, EVALUATION, INPUT, LEXICOGRAPHIC, PROTOCOL, WEIGHTED_SUM, schema_rejections
from .package import Case, Package, PackageError, as_request_selection
from .report import Check, Report


class Runner:
    def __init__(
        self,
        binding: Binding,
        target: str,
        packages: list[Package] | None = None,
        time_limit_ms: int | None = None,
        job_timeout: float = 60,
        documents_url: str | None = None,
    ) -> None:
        self.binding = binding
        # An https document host the runner may use for the reference checks (limits.RemoteDocuments).
        self.documents_url = documents_url
        self.packages = packages or []
        self.report = Report(target, binding.name)
        self.requested_time_limit = time_limit_ms
        self.job_timeout = job_timeout
        self.capability: dict | None = None
        self.package: Package | None = None
        # The job job-lifecycle saw done: its request, that request's input and selection, and its outcome as a reply.
        self.job_solve: tuple[dict, dict, dict, Reply] | None = None
        self._input_schemas: dict[str, tuple[dict, Reply]] = {}
        self._valid_inputs: list[tuple[Case, dict, dict]] | None = None

    def verdict(
        self,
        check_id: str,
        layer: str,
        rule: str,
        problems: list[str],
        passed: str,
        definition: dict | None = None,
        unobserved: str | None = None,
        package: dict | None = None,
    ) -> bool:
        """FAIL with the problems; else NOT_TESTED when `unobserved` says what evidence the check could not see (a
        check that saw no evidence never passes); else PASS. `package` is the base, part or lock the check is judged
        under."""
        if not problems and unobserved:
            self.not_tested(check_id, layer, rule, unobserved, definition, package)
            return False
        reason = "; ".join(dict.fromkeys(problems)) if problems else passed
        status = "FAIL" if problems else "PASS"
        self.report.add(Check(check_id, layer, rule, status, reason or "passed", definition, package))
        return not problems

    def not_tested(
        self,
        check_id: str,
        layer: str,
        rule: str,
        reason: str,
        definition: dict | None = None,
        package: dict | None = None,
    ) -> None:
        self.report.add(Check(check_id, layer, rule, "NOT_TESTED", reason, definition, package))

    def not_applicable(
        self,
        check_id: str,
        layer: str,
        rule: str,
        reason: str,
        definition: dict | None = None,
        package: dict | None = None,
    ) -> None:
        self.report.add(Check(check_id, layer, rule, "NOT_APPLICABLE", reason, definition, package))

    def expect_failure(self, check_id: str, layer: str, rule: str, reply: Reply, codes: set[str], context: str) -> bool:
        """The call must be answered with a Failure whose code is one of codes."""
        if reply.failure_code in codes:
            return self.verdict(check_id, layer, rule, [], f"{context}, the server answered {reply.describe()}")
        wanted = " or ".join(sorted(codes))
        return self.verdict(
            check_id,
            layer,
            rule,
            [f"{context}, the server answered {reply.describe()}, expected a Failure {wanted}"],
            "",
        )

    def expect_issue(
        self, check_id: str, layer: str, rule: str, reply: Reply, code: str, context: str, at: str | None = None
    ) -> bool:
        """The call must be answered with a result that reports an issue with this code, at the path `at` when
        given (paths are compared exactly: conformance, How checks are judged)."""
        issues = (reply.message or {}).get("issues") if reply.failure_code is None else None
        where = f" at {at}" if at else ""
        if any(
            isinstance(i, dict) and i.get("code") == code and (at is None or i.get("path") == at) for i in issues or []
        ):
            return self.verdict(check_id, layer, rule, [], f"{context}, the server reported the issue {code}{where}")
        return self.verdict(
            check_id,
            layer,
            rule,
            [f"{context}, the server answered {reply.describe()}, expected a result with the issue {code}{where}"],
            "",
        )

    def call(self, operation: str, message: dict | None) -> Reply:
        return self.binding.call(operation, message)

    @property
    def definition_ref(self) -> dict | None:
        served = (self.capability or {}).get("problemDefinition")
        return {"id": served["id"], "version": served["version"]} if served else None

    def selection_request(self, selection: dict | None = None, **extra: Any) -> dict | None:
        """A GetInputSchemaRequest for the selection (default: the capability's suggested selection)."""
        if self.capability is None:
            return None
        selection = selection if selection is not None else self.capability["suggestedSelection"]
        return {
            "protocolVersion": schema.PROTOCOL_VERSION,
            "kind": "GetInputSchemaRequest",
            "problemDefinition": self.definition_ref,
            "objectives": copy.deepcopy(selection["objectives"]),
            "constraints": copy.deepcopy(selection["constraints"]),
        } | extra

    def problem_request(self, kind: str, input_: dict, selection: dict, **extra: Any) -> dict:
        message = {
            "protocolVersion": schema.PROTOCOL_VERSION,
            "kind": kind,
            "solveId": f"conformance-{uuid.uuid4()}",
            "problemDefinition": self.definition_ref,
            "input": copy.deepcopy(input_),
            "objectives": copy.deepcopy(selection["objectives"]),
            "constraints": copy.deepcopy(selection["constraints"]),
        }
        if kind in ("SolveRequest", "ValidateRequest"):
            message |= {"solveParameters": {}, "budget": {"timeLimitMs": self.time_limit_ms}}
        return message | extra

    @property
    def combined_forms(self) -> list[str]:
        """The combined objective forms the server computes for the described definition, as its capability lists
        them (capability, Combined objective forms)."""
        forms = (self.capability or {}).get("combinedObjectiveForms")
        return [f for f in forms if isinstance(f, str)] if isinstance(forms, list) else []

    @property
    def ranks_needed(self) -> bool:
        """Whether the runner's own selections need ranks: the server computes `lexicographic` and not the weighted
        sum, which a selection without ranks asks for (basic/selection, Selected objectives and constraints)."""
        forms = self.combined_forms
        return LEXICOGRAPHIC in forms and WEIGHTED_SUM not in forms

    @property
    def time_limit_ms(self) -> int:
        budget = (self.capability or {}).get("budget", {})
        low, high = budget.get("minTimeLimitMs", 1), budget.get("maxTimeLimitMs")
        wanted = self.requested_time_limit or max(low, 1000)
        return min(wanted, high) if high else wanted

    @property
    def job_support(self) -> str | None:
        return (self.capability or {}).get("jobSupport")

    def solve(self, request: dict) -> tuple[Reply, Reply | None]:
        """Solve directly, or as a job when the server takes jobs only. Returns (the reply that carries the outcome,
        the job start reply or None)."""
        if self.job_support != "required":
            return self.call("solve", request), None
        start = self.call("start_solve_job", request)
        if start.kind != "SolveJob":
            return start, start
        done, _ = self.wait(start.message)
        if done is None or done.kind != "SolveJob":
            return done or start, start
        outcome = done.message.get("outcome")
        return Reply("solve", request, message=outcome if isinstance(outcome, dict) else None), start

    def wait(self, job: dict) -> tuple[Reply | None, list[str]]:
        """Poll a job until it is done. Returns (the last reply, problems seen on the way)."""
        problems: list[str] = []
        deadline = time.monotonic() + self.job_timeout
        reply = None
        delay = 0.02
        while time.monotonic() < deadline:
            reply = self.call(
                "get_solve_job",
                {"protocolVersion": schema.PROTOCOL_VERSION, "kind": "GetJobRequest", "jobId": job["jobId"]},
            )
            if reply.kind != "SolveJob":
                problems.append(f"looking up job {job['jobId']} answered {reply.describe()}")
                return reply, problems
            if reply.message.get("state") == "done":
                return reply, problems
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
        problems.append(f"job {job['jobId']} was not done within {self.job_timeout:g} s")
        return reply, problems

    def input_schema_for(self, selection: dict) -> Reply:
        key = json.dumps(selection, sort_keys=True)
        if key not in self._input_schemas:
            reply = self.call("get_input_schema", self.selection_request(selection))
            self._input_schemas[key] = (copy.deepcopy(selection), reply)
        return self._input_schemas[key][1]

    def input_schemas_asked(self) -> list[tuple[dict, Reply]]:
        """Each selection the suite asked get input schema about, first asked first, with the server's reply."""
        return list(self._input_schemas.values())

    def valid_inputs(self) -> list[tuple[Case, dict, dict]]:
        """Each distinct (case, input, request selection) from the package whose input and selection the reference
        evaluator accepts, first case first."""
        if self._valid_inputs is not None:
            return self._valid_inputs
        self._valid_inputs = []
        if self.package is None:
            return self._valid_inputs
        seen = set()
        for case in self.package.cases:
            request = case.request
            key = json.dumps([request["input"], request["objectives"], request["constraints"]], sort_keys=True)
            if key in seen or schema_rejections(self.package, request):
                continue
            seen.add(key)
            if case.layer == INPUT and not case.expected["valid"]:
                continue
            check = {k: request[k] for k in ("input", "objectives", "constraints")}
            try:
                if not self.package.evaluate(check)["valid"]:
                    continue
            except PackageError:
                continue
            selection = as_request_selection(request["objectives"], request["constraints"])
            self._valid_inputs.append((case, request["input"], selection))
        return self._valid_inputs

    def fits(self, input_: dict, selection: dict) -> bool:
        """Whether the server accepts the selection and the input satisfies its input schema for it."""
        reply = self.input_schema_for(selection).message or {}
        if not reply.get("valid"):
            return False
        served = reply.get("inputSchema")
        return served is None or not schema.schema_error_places(served, input_)

    def any_valid_input(self) -> tuple[dict, dict] | None:
        """A valid input with a selection this server accepts (the case's, or else the suggested one), preferring one
        the server's input schema accepts too."""
        suggested = self.capability["suggestedSelection"]
        for _, input_, selection in self.valid_inputs():
            if self.fits(input_, selection):
                return input_, selection
        for _, input_, _ in self.valid_inputs():
            if self.fits(input_, suggested):
                return input_, suggested
        for _, input_, selection in self.valid_inputs():
            if self.input_schema_for(selection).message and self.input_schema_for(selection).message.get("valid"):
                return input_, selection
        for _, input_, _ in self.valid_inputs():
            return input_, suggested
        return None

    def any_fitting_input(self) -> tuple[dict, dict] | None:
        """A valid input and selection the server accepts, input schema included, or None."""
        found = self.any_valid_input()
        return found if found is not None and self.fits(*found) else None

    def run(self) -> Report:
        protocol.check_capability(self)
        if self.capability is None:
            for check_id, layer, rule in CAPABILITY_DEPENDENT:
                self.not_tested(check_id, layer, rule, "needs the server's capability")
        else:
            self.choose_package()
            capability.check_served_definition(self)
            capability.check_served_lock(self)
            capability.check_combined_objective_forms(self)
            capability.check_capability_schemas(self)
            capability.check_declarations(self)
            protocol.check_rejections(self)
            protocol.check_versions(self)
            capability.check_selections(self)
            capability.check_forms_accepted(self)
            capability.check_budget(self)
            protocol.check_jobs(self)
            # After the job checks: over HTTP, their answers are what shows the job operations are offered.
            capability.check_job_support(self)
            limits.check_size_limits(self)
            limits.check_references(self)
            progress.check_progress(self)
            capability.check_vendor_data(self)
            definition.check_definition_layers(self)
            self.report.outside_definition = definition.outside_definition(self)
            self.report.selections_asked = len(definition.selections_offered(self))
        self.binding.binding_checks(self)
        if self.capability is not None:
            limits.check_response_sizes(self)
        protocol.check_messages(self)
        return self.report

    def choose_package(self) -> None:
        ref = self.definition_ref
        self.package = next((p for p in self.packages if p.reference == ref), None)


# The checks that need the capability, reported NOT_TESTED when there is none.
CAPABILITY_DEPENDENT = [
    ("served-definition", CAPABILITY, "server/capability#served-definition"),
    ("served-lock", CAPABILITY, "server/capability#served-definition"),
    ("combined-objective-forms", CAPABILITY, "server/capability#combined-objective-forms"),
    ("capability-schemas", CAPABILITY, "server/capability#selection-schema"),
    ("declarations", CAPABILITY, "server/capability#objectives-and-constraints-the-definition-does-not-define"),
    ("rejects-unknown-field", PROTOCOL, "basic#message-format"),
    ("rejects-large-integer", PROTOCOL, "basic#message-format"),
    ("rejects-invalid-solve-id-text", PROTOCOL, "basic#message-format"),
    ("rejects-invalid-member-name", PROTOCOL, "basic#message-format"),
    ("rejects-wrong-kind", PROTOCOL, "basic#requests"),
    ("rejects-duplicate-objective", PROTOCOL, "basic/selection#selected-objectives-and-constraints"),
    ("rejects-duplicate-instance-id", PROTOCOL, "basic/selection#selected-objectives-and-constraints"),
    ("rejects-unknown-required-extension", PROTOCOL, "basic/extensions#extension-objects"),
    ("rejects-misplaced-rank", PROTOCOL, "basic/selection#selected-objectives-and-constraints"),
    ("rejects-unsupported-protocol-version", PROTOCOL, "basic/versioning#protocol-version"),
    ("rejects-unsupported-definition-version", PROTOCOL, "basic/versioning#how-a-server-matches-a-version"),
    ("rejects-other-minor-version", PROTOCOL, "basic/versioning#how-a-server-matches-a-version"),
    ("answers-another-patch", PROTOCOL, "basic/versioning#how-a-server-matches-a-version"),
    ("served-versions", CAPABILITY, "server/capability#served-definition"),
    ("vendor-data-ignored", CAPABILITY, "problem-definitions#vendor-data"),
    ("vendor-data-unselected", CAPABILITY, "server/capability#vendor-data"),
    ("suggested-selection-accepted", CAPABILITY, "server/capability#using-a-capability"),
    ("rejects-undeclared-objective", CAPABILITY, "server/input-schema#error-handling"),
    ("rejects-undeclared-constraint", CAPABILITY, "server/input-schema#error-handling"),
    ("rejects-unsupported-hardness", CAPABILITY, "server/input-schema#error-handling"),
    ("declared-selections-accepted", CAPABILITY, "server/capability#using-a-capability"),
    ("combined-objective-forms-accepted", CAPABILITY, "server/solve#protocol-messages"),
    ("budget-enforced", CAPABILITY, "server/capability#budget"),
    ("job-support", CAPABILITY, "server/capability#job-support"),
    ("unknown-job", PROTOCOL, "server/solve#error-handling"),
    ("job-lifecycle", PROTOCOL, "server/jobs"),
    ("job-repeat", PROTOCOL, "server/jobs#repeated-job-requests"),
    ("job-repeat-at-once", PROTOCOL, "server/jobs#repeated-job-requests"),
    ("job-conflict", PROTOCOL, "server/jobs#repeated-job-requests"),
    ("solve-id-shared", PROTOCOL, "basic#solve-ids"),
    ("job-cancel", PROTOCOL, "server/jobs#cancelling"),
    ("job-retention", PROTOCOL, "server/capability#job-support"),
    ("size-limits-declared", CAPABILITY, limits.SIZE_RULE),
    ("request-size-limit", CAPABILITY, limits.SIZE_RULE),
    ("response-size-limit", CAPABILITY, limits.SIZE_RULE),
    *((check_id, CAPABILITY, limits.FETCH_RULE) for check_id in limits.FETCH_CHECKS),
    ("solution-by-reference", CAPABILITY, limits.SOLUTION_RULE),
    ("solution-by-reference-refused", CAPABILITY, limits.SOLUTION_RULE),
    *((check_id, CAPABILITY, rule) for check_id, rule in progress.CHECKS),
    ("input-cases", INPUT, "conformance#layers"),
    ("evaluation-cases", EVALUATION, "conformance#layers"),
]
