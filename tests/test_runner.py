"""The runner against the test servers, in both directions: the faultless server passes every check, and each fault
fails exactly the checks it lists, and nothing is left untested."""

from __future__ import annotations

import http.server
import json
import shutil
import ssl
import subprocess
import threading
import urllib.request

import pytest
from conftest import mcp_command, running_http, running_mcp_http
from http_server import HTTP_FAULTS
from mcp_server import MCP_FAULTS
from routing_vehicles import FAULTS, INFEASIBLE_ON, NOT_TESTED_FAULTS, NOT_TESTED_FAULTS_FAIL

from ocp_conformance.definition import PROVED_INFEASIBLE, check_some_plan_measured
from ocp_conformance.http_binding import HttpBinding
from ocp_conformance.mcp_binding import McpBinding
from ocp_conformance.report import Report
from ocp_conformance.runner import Runner


def check_http(packages: list, fault: str | None = None, jobs: str = "optional") -> Report:
    with running_http(fault, jobs) as url:
        binding = HttpBinding(url, timeout=30)
        return Runner(binding, url, packages, job_timeout=30).run()


def check_mcp(packages: list, fault: str | None = None, jobs: str = "optional") -> Report:
    command = mcp_command(fault, jobs)
    binding = McpBinding(command, timeout=30)
    try:
        return Runner(binding, " ".join(command), packages, job_timeout=30).run()
    finally:
        binding.close()


def check_mcp_http(packages: list, fault: str | None = None, jobs: str = "optional") -> Report:
    with running_mcp_http(fault, jobs) as url:
        binding = McpBinding(url=url, timeout=30)
        try:
            return Runner(binding, url, packages, job_timeout=30).run()
        finally:
            binding.close()


# A fault that leaves the run without evidence for some checks besides those it breaks: one that finds no plan for some
# inputs would list itself here, as those solves have nothing to measure (none does now); requires-more-input lets no
# job start, so over HTTP job-support cannot see the job lookups offered.
NO_PLAN_SOLVES: set[str] = set()
ALSO_NOT_TESTED = {"requires-more-input": {"job-support"}}


def untested_beyond(fault: str, report: Report) -> set[str]:
    """The NOT_TESTED checks a fault leaves that its expected sets do not list but that saw no evidence: an infeasible
    answer with a proof that nothing refutes and nothing confirms is NOT_TESTED (conformance, Claims against known
    plans, An answer without a plan)."""
    if INFEASIBLE_ON.get(fault) == "vehicle-skills-absent":
        return {"solve/vehicle-skills-absent"}
    if fault in NO_PLAN_SOLVES:
        return {c.id for c in report.checks if c.id.startswith("solve/") and c.status == "NOT_TESTED"}
    if fault == "progress-plans-withheld":  # no plan included, so none to measure
        return {"progress-plans-verified"}
    return set()


def outcome(report: Report) -> tuple[set[str], set[str]]:
    report.to_json()  # the report is always a valid Conformance message
    failed = {c.id for c in report.checks if c.status == "FAIL"}
    untested = {c.id for c in report.checks if c.status == "NOT_TESTED"}
    return failed, untested


@pytest.mark.parametrize("jobs", ["forbidden", "optional", "required"])
def test_faultless_http_server_conforms(routing_vehicles, jobs: str) -> None:
    report = check_http([routing_vehicles], jobs=jobs)
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.conforms


@pytest.mark.parametrize("jobs", ["forbidden", "optional", "required"])
def test_faultless_mcp_server_conforms(routing_vehicles, jobs: str) -> None:
    report = check_mcp([routing_vehicles], jobs=jobs)
    assert outcome(report) == (set(), set()), report.to_text()


@pytest.mark.parametrize("jobs", ["forbidden", "optional", "required"])
def test_faultless_mcp_server_conforms_over_streamable_http(routing_vehicles, jobs: str) -> None:
    report = check_mcp_http([routing_vehicles], jobs=jobs)
    assert report.binding == "MCP (Streamable HTTP)"
    assert outcome(report) == (set(), set()), report.to_text()


@pytest.mark.parametrize("fault", sorted(MCP_FAULTS))
def test_each_mcp_fault_fails_exactly_its_checks_over_streamable_http(routing_vehicles, fault: str) -> None:
    report = check_mcp_http([routing_vehicles], fault)
    assert outcome(report) == (MCP_FAULTS[fault], set()), report.to_text()


@pytest.mark.parametrize("fault", sorted({**FAULTS, **HTTP_FAULTS}))
def test_each_http_fault_fails_exactly_its_checks(routing_vehicles, fault: str) -> None:
    report = check_http([routing_vehicles], fault)
    expected = {**FAULTS, **HTTP_FAULTS}[fault]
    assert outcome(report) == (expected, untested_beyond(fault, report)), report.to_text()
    assert not report.conforms


@pytest.mark.parametrize("fault", sorted({**FAULTS, **MCP_FAULTS}))
def test_each_mcp_fault_fails_exactly_its_checks(routing_vehicles, fault: str) -> None:
    report = check_mcp([routing_vehicles], fault)
    expected = {**FAULTS, **MCP_FAULTS}[fault]
    assert outcome(report) == (expected, untested_beyond(fault, report)), report.to_text()


@pytest.mark.parametrize("fault", sorted(NOT_TESTED_FAULTS))
def test_a_layer_where_no_case_applies_is_not_tested(routing_vehicles, fault: str) -> None:
    report = check_http([routing_vehicles], fault)
    untested = NOT_TESTED_FAULTS[fault] | ALSO_NOT_TESTED.get(fault, set())
    assert outcome(report) == (NOT_TESTED_FAULTS_FAIL.get(fault, set()), untested), report.to_text()
    assert not report.conforms
    reason = next(c.reason for c in report.checks if c.id == "evaluation-cases")
    assert "evaluation-case/feasible-plan:" in reason  # every case that does not apply, with its reason


@pytest.mark.parametrize("check", [check_http, check_mcp])
def test_a_short_retention_is_waited_out_and_a_long_one_does_not_apply(routing_vehicles, check) -> None:
    """job-retention looks a done job up near the end of a declared retentionSeconds of 10 or less; the test
    server's usual 600 is not waited out, and is said to be the reason (server/capability, Job support)."""
    report = check([routing_vehicles], "short-retention")
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.status_of("job-retention") == "PASS"
    report = check([routing_vehicles])
    assert report.status_of("job-retention") == "NOT_APPLICABLE"
    assert "retentionSeconds 600" in next(c.reason for c in report.checks if c.id == "job-retention")


def test_without_the_package_the_definition_layers_are_not_tested() -> None:
    report = check_http([])
    failed, untested = outcome(report)
    assert failed == set()
    assert {"served-definition", "input-cases", "evaluation-cases", "budget-enforced", "job-lifecycle"} <= untested
    assert not report.conforms  # not tested never counts as a pass


def test_an_unreachable_server_is_reported_not_passed(routing_vehicles) -> None:
    binding = HttpBinding("http://127.0.0.1:9", timeout=2)
    report = Runner(binding, "nowhere", [routing_vehicles]).run()
    failed, untested = outcome(report)
    assert "capability" in failed and "core-messages" in failed
    assert "input-cases" in untested
    assert not report.conforms
    text = report.to_text()
    assert text.splitlines()[2].startswith("Cannot reach the server at nowhere: the HTTP request failed")
    assert text.endswith("The server at nowhere could not be reached.")


def test_missing_required_data_cases_apply_to_a_server_whose_schema_requires_the_field(routing_vehicles) -> None:
    """A server reports MISSING_REQUIRED_DATA for a field the selection requires even when its own input schema for
    that selection rejects the input, so a case that expects only that code always applies (conformance)."""
    report = check_http([routing_vehicles], "schema-per-selection")
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.conforms
    for case in ("volume-missing-when-selected", "penalty-missing-when-soft"):
        assert report.status_of(f"input-case/{case}") == "PASS"


@pytest.mark.parametrize("variant", ["gapped-proof", "rounded-bound"])
def test_a_proof_with_a_gap_or_a_rounded_bound_conforms(routing_vehicles, variant: str) -> None:
    """A bound below the objective is a gap, and one a hair above it agrees within the combined objective's tolerance:
    neither breaks "no solution beats the bound" (server/solve, Statuses and proofs; problem definitions,
    Tolerances)."""
    report = check_http([routing_vehicles], variant)
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.conforms
    assert report.status_of("result-contents") == "PASS"


@pytest.mark.parametrize(
    ("check", "variant"),
    [(check_http, "proves-infeasible"), (check_mcp, "proves-infeasible"), (check_http, "proves-conflict-set")],
)
def test_a_proved_infeasible_case_input_is_not_tested(routing_vehicles, check, variant: str) -> None:
    """A case input answered infeasible with a proof, for which no case of the definition holds a feasible plan, leaves
    no plan to measure, and nothing confirms the answer: its solve check is NOT_TESTED with the reason, never a pass
    (conformance, Claims against known plans, An answer without a plan). A conflict set certificate is the server's
    word too: no case plan keeps its instances, and the runner runs no full check."""
    report = check([routing_vehicles], variant)
    assert outcome(report) == (set(), {"solve/vehicle-skills-absent"}), report.to_text()
    assert not report.conforms
    solve = next(c for c in report.checks if c.id == "solve/vehicle-skills-absent")
    assert solve.reason.startswith(PROVED_INFEASIBLE)


def test_no_plan_measured_at_all_is_not_tested(routing_vehicles) -> None:
    """When every solve check saw a proved infeasible answer, the evaluation layer measured no plan of the server's:
    solve-plans is NOT_TESTED (conformance, Problem Definition: evaluation)."""
    runner = Runner(HttpBinding("http://127.0.0.1:9", timeout=1), "nowhere", [routing_vehicles])
    runner.package = routing_vehicles
    runner.not_tested("solve/a", "problem_definition_evaluation", "r", f"{PROVED_INFEASIBLE}, and so on")
    check_some_plan_measured(runner)
    assert runner.report.status_of("solve-plans") == "NOT_TESTED"
    runner.verdict("solve/b", "problem_definition_evaluation", "r", [], "measured")
    again = Runner(HttpBinding("http://127.0.0.1:9", timeout=1), "nowhere", [routing_vehicles])
    again.package = routing_vehicles
    again.report.checks = [c for c in runner.report.checks if c.id != "solve-plans"]
    check_some_plan_measured(again)
    assert "solve-plans" not in {c.id for c in again.report.checks}


@pytest.mark.parametrize("check", [check_http, check_mcp])
def test_a_server_without_the_references_extension_conforms(routing_vehicles, check) -> None:
    """A server that does not list the document references extension: every reference check is NOT_APPLICABLE
    (extensions/document-references, Conformance)."""
    report = check([routing_vehicles], "no-references")
    assert outcome(report) == (set(), set()), report.to_text()
    for check_id in ("reference-input", "solution-by-reference", "solution-by-reference-refused"):
        assert report.status_of(check_id) == "NOT_APPLICABLE"


@pytest.mark.parametrize("check", [check_http, check_mcp])
def test_a_server_without_lexicographic_conforms(routing_vehicles, check) -> None:
    """A server whose combinedObjectiveForms lists only weighted_sum refuses a ranked selection at its first rank,
    and the definition's ranked cases do not apply to it (basic/selection, the table of rank mistakes)."""
    report = check([routing_vehicles], "weighted-sum-only")
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.status_of("rejects-misplaced-rank") == "PASS"
    for check_id in ("evaluation-case/ranked", "input-case/ranked-without-a-rank"):
        assert report.status_of(check_id) == "NOT_APPLICABLE"
        reason = next(c.reason for c in report.checks if c.id == check_id)
        assert "combinedObjectiveForms does not list" in reason


def test_a_case_that_selects_a_hardness_the_server_does_not_support_does_not_apply(routing_vehicles) -> None:
    """A server that supports all_visits_assigned hard only: every case that selects it soft is NOT_APPLICABLE, even
    ranked-without-a-rank, which expects only an issue of its selection (conformance, How checks are judged)."""
    report = check_http([routing_vehicles], "hard-assignment-only")
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.status_of("rejects-unsupported-hardness") == "PASS"
    for check_id in ("input-case/ranked-without-a-rank", "input-case/penalty-missing-when-soft", "solve/ranked"):
        assert report.status_of(check_id) == "NOT_APPLICABLE"
        reason = next(c.reason for c in report.checks if c.id == check_id)
        assert "a hardness its declaration does not support" in reason


def test_a_server_that_returns_no_solutions_by_reference_refuses_a_request_for_one(routing_vehicles) -> None:
    """The extension listed with solutions null: asking for a solution by reference is refused with INVALID_REQUEST."""
    report = check_http([routing_vehicles], "no-solutions-by-reference")
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.status_of("solution-by-reference") == "NOT_APPLICABLE"
    assert report.status_of("solution-by-reference-refused") == "PASS"


def test_a_server_without_the_solve_progress_extension_conforms(routing_vehicles) -> None:
    """A server that does not list solve progress: its checks are NOT_APPLICABLE (extensions/solve-progress,
    Conformance)."""
    report = check_http([routing_vehicles], "no-progress")
    assert outcome(report) == (set(), set()), report.to_text()
    for check_id in (
        "progress-asked",
        "progress-rules",
        "progress-plans-verified",
        "progress-declared",
        "progress-resources",
        "progress-parameters",
    ):
        assert report.status_of(check_id) == "NOT_APPLICABLE"


def test_a_server_that_names_a_seed_parameter_reports_the_seed_set(routing_vehicles) -> None:
    """Solve progress 0.3.0 with a seed parameter: a solve that sets it reports that seed in its provenance
    (extensions/solve-progress, Seeds)."""
    report = check_http([routing_vehicles], "progress-seeded")
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.status_of("progress-parameters") == "PASS"


def test_a_server_that_does_not_report_resources_answers_null(routing_vehicles) -> None:
    """Solve progress listed with resources false: a request for resources gets resources null (extensions/
    solve-progress, Resources)."""
    report = check_http([routing_vehicles], "progress-no-resources")
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.status_of("progress-resources") == "PASS"


def test_a_server_that_sends_no_plans_answers_a_request_for_them_without(routing_vehicles) -> None:
    """Solve progress listed with plans false: a request for plans is answered without them, plans false in the
    report, and the report's rules are still checked."""
    report = check_http([routing_vehicles], "progress-no-plans")
    assert outcome(report) == (set(), set()), report.to_text()
    assert report.status_of("progress-declared") == "PASS"
    assert report.status_of("progress-rules") == "PASS"
    assert report.status_of("progress-plans-verified") == "NOT_APPLICABLE"


@pytest.mark.parametrize("check", [check_http, check_mcp])
def test_a_binding_missing_from_size_limits_fails_and_leaves_the_size_checks_untested(routing_vehicles, check) -> None:
    report = check([routing_vehicles], "omits-binding-limits")
    assert outcome(report) == ({"size-limits-declared"}, {"request-size-limit", "response-size-limit"}), (
        report.to_text()
    )


class _DocumentHost(http.server.BaseHTTPRequestHandler):
    """The https document host contract a registry provides (limits.RemoteDocuments), in memory."""

    documents: dict[str, bytes] = {}
    requested: list[str] = []
    listing_fails = False  # GET BASE answers 500: the runner cannot read which documents were fetched
    refuses_documents = False  # PUT answers 500

    def log_message(self, *args) -> None:
        pass

    def _name(self) -> str | None:
        prefix = "/space/"
        return self.path[len(prefix) :] if self.path.startswith(prefix) else None

    def do_PUT(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.refuses_documents:
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.documents[self._name()] = body
        self.send_response(201)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/space":
            body = None if self.listing_fails else json.dumps({"requested": self.requested}).encode()
        else:
            name = self._name()
            self.requested.append(name)
            body = self.documents.get(name)
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")

    def do_DELETE(self) -> None:  # noqa: N802
        self.documents.clear()
        self.send_response(204)
        self.end_headers()


@pytest.fixture
def https_documents(tmp_path, monkeypatch):
    """An https document host on loopback, with a self-signed certificate the process is told to trust."""
    if shutil.which("openssl") is None:
        pytest.skip("openssl is needed to make a test certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
         "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )  # fmt: skip
    # Trust it in this process: the runner and the test server both fetch with urllib.
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda *a, **k: ssl.create_default_context(cafile=cert))
    monkeypatch.setattr(urllib.request, "_opener", None)  # an opener built earlier keeps its own context
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    _DocumentHost.documents, _DocumentHost.requested = {}, []
    _DocumentHost.listing_fails = _DocumentHost.refuses_documents = False
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DocumentHost)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"https://localhost:{httpd.server_address[1]}/space"
    finally:
        httpd.shutdown()
        httpd.server_close()


FETCH_CHECK_IDS = {
    "reference-input",
    "reference-digest-checked",
    "reference-size-checked",
    "reference-size-limit",
    "reference-evaluate-solution",
}


def test_a_server_that_fetches_only_https_is_untested_without_a_document_host(routing_vehicles) -> None:
    report = check_http([routing_vehicles], "https-only")
    assert outcome(report) == (set(), FETCH_CHECK_IDS), report.to_text()


def test_an_https_document_host_lets_the_runner_check_an_https_only_server(routing_vehicles, https_documents) -> None:
    """--reference-documents-url: the runner PUTs its test documents on the host, the server fetches them over
    https, and the host's log tells the runner which were fetched."""
    with running_http("https-only") as url:
        binding = HttpBinding(url, timeout=30)
        report = Runner(binding, url, [routing_vehicles], job_timeout=30, documents_url=https_documents).run()
    assert outcome(report) == (set(), set()), report.to_text()
    for check_id in FETCH_CHECK_IDS:
        assert report.status_of(check_id) == "PASS", check_id
    assert _DocumentHost.requested, "the server fetched nothing from the document host"
    assert _DocumentHost.documents == {}, "the runner did not clear the host when done"


def test_reference_size_limit_is_untested_when_the_host_cannot_list_fetches(routing_vehicles, https_documents) -> None:
    """The oversized reference claims a size its small document does not have, so LIMIT_EXCEEDED alone does not show
    the server left it unfetched: without the host's list of fetched documents the check is NOT_TESTED, not PASS."""
    _DocumentHost.listing_fails = True
    with running_http("https-only") as url:
        binding = HttpBinding(url, timeout=30)
        report = Runner(binding, url, [routing_vehicles], job_timeout=30, documents_url=https_documents).run()
    assert report.status_of("reference-size-limit") == "NOT_TESTED", report.to_text()
    assert report.status_of("reference-input") == "PASS"


def test_a_document_host_that_refuses_documents_leaves_the_fetch_checks_untested(
    routing_vehicles, https_documents
) -> None:
    _DocumentHost.refuses_documents = True
    with running_http("https-only") as url:
        binding = HttpBinding(url, timeout=30)
        report = Runner(binding, url, [routing_vehicles], job_timeout=30, documents_url=https_documents).run()
    assert outcome(report) == (set(), FETCH_CHECK_IDS), report.to_text()
