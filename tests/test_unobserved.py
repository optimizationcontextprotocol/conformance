"""A check that could not observe the evidence it needs is NOT_TESTED with the reason, never PASS (conformance: not
tested never counts as a pass). Each test takes away one check's evidence and expects NOT_TESTED."""

from __future__ import annotations

import sys

from conftest import mcp_command, running_http

from ocp_conformance import limits
from ocp_conformance.binding import Reply
from ocp_conformance.http_binding import HttpBinding
from ocp_conformance.mcp_binding import McpBinding
from ocp_conformance.report import Report
from ocp_conformance.runner import Runner


def run_http(packages: list, change=None, jobs: str = "optional") -> Report:
    """Run the suite against the faultless test server; `change(operation, message, reply)` may replace an answer."""
    with running_http(None, jobs) as url:
        binding = HttpBinding(url, timeout=30)
        if change is not None:
            call = binding.call

            def changed(operation: str, message: dict | None) -> Reply:
                return change(operation, message, call(operation, message))

            binding.call = changed
        return Runner(binding, url, packages, job_timeout=30).run()


def failure(operation: str, message: dict | None) -> Reply:
    error = {"code": "EXECUTION_ERROR", "message": "broken", "retryable": False}
    return Reply(operation, message, message={"protocolVersion": "0.1.0", "kind": "Failure", "error": error})


def test_reference_size_limit_is_untested_when_the_runner_cannot_tell_a_fetch(routing_vehicles, monkeypatch) -> None:
    """The oversized reference points at a small document; LIMIT_EXCEEDED alone does not show it was not fetched."""
    monkeypatch.setattr(limits.DocumentHost, "fetched", lambda self, path: None)
    report = run_http([routing_vehicles])
    assert report.status_of("reference-size-limit") == "NOT_TESTED", report.to_text()
    assert "cannot tell whether the server fetched it" in _reason(report, "reference-size-limit")


def test_digest_and_size_checks_are_untested_when_the_server_cannot_reach_the_host(
    routing_vehicles, monkeypatch
) -> None:
    """A server that cannot fetch from the runner's host answers DOCUMENT_UNAVAILABLE to every reference: that is
    no evidence it checked a digest or a size."""
    put = limits.DocumentHost.put

    def unreachable(self, document: bytes) -> tuple[str, str]:
        uri, path = put(self, document)
        return f"http://127.0.0.1:9{path}", path  # nothing listens there

    monkeypatch.setattr(limits.DocumentHost, "put", unreachable)
    report = run_http([routing_vehicles])
    assert report.status_of("reference-input") == "FAIL"
    assert report.status_of("reference-digest-checked") == "NOT_TESTED", report.to_text()
    assert report.status_of("reference-size-checked") == "NOT_TESTED"
    assert report.status_of("reference-size-limit") == "PASS"  # LIMIT_EXCEEDED, and the host saw no fetch


def test_digest_and_size_checks_are_untested_when_the_server_answers_without_fetching(
    routing_vehicles, monkeypatch
) -> None:
    """The host saw the server never fetch a document it can only find wrong by reading it."""
    monkeypatch.setattr(limits.DocumentHost, "fetched", lambda self, path: path in self.requested[:1])
    report = run_http([routing_vehicles])
    assert report.status_of("reference-digest-checked") == "NOT_TESTED", report.to_text()
    assert report.status_of("reference-size-checked") == "NOT_TESTED"


def test_reference_comparisons_are_untested_when_the_inline_answer_is_a_failure(routing_vehicles) -> None:
    """With no inline answer to compare, a by-reference Failure of another code is no pass either."""

    def inline_fails(operation: str, message: dict | None, reply: Reply) -> Reply:
        if operation in ("validate", "evaluate") and "extensions" not in (message or {}):
            return failure(operation, message)
        return reply

    report = run_http([routing_vehicles], inline_fails)
    for check_id in ("reference-input", "reference-evaluate-solution"):
        assert report.status_of(check_id) == "NOT_TESTED", (check_id, report.to_text())
        assert "no answer to compare" in _reason(report, check_id)
    assert report.status_of("reference-digest-checked") == "NOT_TESTED"


def test_a_solve_without_a_plan_is_untested(routing_vehicles) -> None:
    """Nothing to measure: the solve check saw no plan."""

    def no_plan(operation: str, message: dict | None, reply: Reply) -> Reply:
        if operation == "solve" and reply.kind == "SolveResult" and reply.message.get("solution") is not None:
            reply.message.update(solution=None, status="unknown", termination="time_limit", metrics=[], constraints=[])
            reply.message.pop("proof", None)
        return reply

    report = run_http([routing_vehicles], no_plan, jobs="forbidden")
    solves = [c for c in report.checks if c.id.startswith("solve/")]
    assert solves and all(c.status == "NOT_TESTED" for c in solves), report.to_text()


def test_the_message_checks_are_untested_when_nothing_was_answered(routing_vehicles) -> None:
    binding = HttpBinding("http://127.0.0.1:9", timeout=2)
    report = Runner(binding, "nowhere", [routing_vehicles]).run()
    for check_id in ("results-echo-request", "applied-selection", "result-contents", "failure-messages", "http-status"):
        assert report.status_of(check_id) == "NOT_TESTED", (check_id, report.to_text())


def test_response_size_limit_is_untested_without_a_measured_answer(routing_vehicles, monkeypatch) -> None:
    reply = HttpBinding.reply

    def unsized(self, *args) -> Reply:
        found = reply(self, *args)
        found.size = None
        return found

    monkeypatch.setattr(HttpBinding, "reply", unsized)
    report = run_http([routing_vehicles])
    assert report.status_of("response-size-limit") == "NOT_TESTED", report.to_text()


def test_mcp_tool_results_are_untested_when_no_call_returned_a_result(routing_vehicles) -> None:
    binding = McpBinding(mcp_command(), timeout=30)
    try:
        binding.call_tool = lambda name, arguments: (None, "the MCP call failed: test")
        report = Runner(binding, sys.executable, [routing_vehicles], job_timeout=30).run()
    finally:
        binding.close()
    assert report.status_of("mcp-tool-results") == "NOT_TESTED", report.to_text()


def test_job_support_is_untested_over_http_when_no_job_was_seen() -> None:
    """Over HTTP an unknown job is NOT_FOUND whether or not the job lookups are offered; without a job (no input
    to start one), the runner cannot see that they are."""
    report = run_http([])
    assert report.status_of("job-support") == "NOT_TESTED", report.to_text()
    assert "get_solve_job and cancel_solve_job never returned a job" in _reason(report, "job-support")


def _reason(report: Report, check_id: str) -> str:
    return next(c.reason for c in report.checks if c.id == check_id)
