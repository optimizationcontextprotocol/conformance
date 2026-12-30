"""The served lock (capability, Served definition; conformance, Capability), the combined objective forms a server
lists (capability, Combined objective forms), the table of rank mistakes (basic/selection, Selected objectives and
constraints), and a report read by base and part (conformance, By base and part)."""

from __future__ import annotations

import copy

import pytest
from conftest import ROUTING_VEHICLES
from routing_vehicles import RoutingServer

from ocp_conformance import capability, package, protocol
from ocp_conformance.binding import Reply
from ocp_conformance.http_binding import HttpBinding
from ocp_conformance.report import Check, Report
from ocp_conformance.runner import Runner


def _runner(served: dict, packages: list) -> Runner:
    runner = Runner(HttpBinding("http://127.0.0.1:9", timeout=1), "nowhere", packages)
    runner.capability = RoutingServer().get_capability({}) | {"problemDefinition": served}
    runner.package = next((p for p in packages if p.reference == runner.definition_ref), None)
    return runner


def _served(pkg: package.Package) -> dict:
    return pkg.reference | {
        "digest": {"sha256": pkg.digest},
        "lock": copy.deepcopy(pkg.lock),
        "inputSchema": pkg.definition["inputSchema"],
        "solutionSchema": pkg.definition["solutionSchema"],
    }


def _lock_check(runner: Runner) -> Check:
    capability.check_served_lock(runner)
    return next(c for c in runner.report.checks if c.id == "served-lock")


def test_the_definition_s_lock_with_its_digest_passes(routing_vehicles) -> None:
    assert _lock_check(_runner(_served(routing_vehicles), [routing_vehicles])).status == "PASS"
    # Without the package, the lock is checked against the served digest only.
    alone = _lock_check(_runner(_served(routing_vehicles), []))
    assert alone.status == "PASS" and "pins were not compared" in alone.reason


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda s: s["lock"].update(version="0.2.0"), "the lock of routing.vehicles 0.2.0"),
        (lambda s: s["lock"]["constraints"].pop(), "RFC 8785 SHA-256"),
        (lambda s: s.update(lock=None), "yet the definition is assembled from a lock"),
    ],
)
def test_a_lock_that_is_not_the_definition_s_fails(routing_vehicles, change, expected: str) -> None:
    served = _served(routing_vehicles)
    change(served)
    check = _lock_check(_runner(served, [routing_vehicles]))
    assert check.status == "FAIL" and expected in check.reason


def test_a_definition_without_a_lock_is_served_with_a_null_lock() -> None:
    older = package.load(ROUTING_VEHICLES.parent / "0.1.1")
    assert _lock_check(_runner(_served(older), [older])).status == "PASS"
    assert _lock_check(_runner(_served(older), [])).status == "NOT_TESTED"


def test_the_listed_version_carries_the_same_lock(routing_vehicles) -> None:
    """The described version's entry in problemDefinitions has `lock` as problemDefinition gives it (capability,
    Served definition)."""
    runner = _runner(_served(routing_vehicles), [routing_vehicles])
    entry = next(e for e in runner.capability["problemDefinitions"] if e["version"] == "0.3.0")
    entry["lock"] = copy.deepcopy(entry["lock"]) | {"title": "another build"}
    check = _lock_check(runner)
    assert check.status == "FAIL" and "problemDefinitions entry" in check.reason


@pytest.mark.parametrize(
    ("forms", "status"),
    [
        (["weighted_sum", "lexicographic"], "PASS"),
        (["weighted_sum"], "PASS"),
        (["weighted_sum", "com.example/minimax"], "FAIL"),
        (["weighted_sum", "weighted_sum"], "FAIL"),
    ],
)
def test_the_forms_listed_are_the_definition_s(routing_vehicles, forms: list[str], status: str) -> None:
    runner = _runner(_served(routing_vehicles), [routing_vehicles])
    runner.capability["combinedObjectiveForms"] = forms
    capability.check_combined_objective_forms(runner)
    assert runner.report.status_of("combined-objective-forms") == status


class Server:
    """A binding that hands each call to the test server, as its HTTP or MCP binding would."""

    name, key = "fake", "http"

    def __init__(self, server: RoutingServer, moved: dict[str, str] | None = None) -> None:
        self.server = server
        self.moved = moved or {}
        self.replies: list[Reply] = []
        self.sent: list[dict] = []

    def call(self, operation: str, message: dict | None) -> Reply:
        self.sent.append(copy.deepcopy(message))
        answer = self.server.handle(operation, copy.deepcopy(message))
        for issue in answer.get("issues") or []:  # a server that reports a mistake elsewhere
            issue["path"] = self.moved.get(issue["path"], issue["path"])
        reply = Reply(operation, message, answer)
        self.replies.append(reply)
        return reply


def _rank_check(server: RoutingServer, moved: dict[str, str] | None = None) -> Check:
    binding = Server(server, moved)
    runner = Runner(binding, "fake", [])
    runner.capability = server.get_capability({})
    protocol.check_misplaced_rank(runner, runner.selection_request())
    return next(c for c in runner.report.checks if c.id == "rejects-misplaced-rank")


def test_each_rank_mistake_is_refused_where_the_table_says() -> None:
    """A resolution without ranks at the field, a ranked objective without a resolution at the item, and a hard
    instance with a rank refused as not valid Core, its issue at the item where a JSON Schema validator reports it
    (basic/selection, the table of rank mistakes)."""
    server = RoutingServer()
    check = _rank_check(server)
    assert check.status == "PASS", check.reason
    assert "the 3 rank mistakes" in check.reason


def test_a_server_without_lexicographic_refuses_ranks_at_the_first() -> None:
    check = _rank_check(RoutingServer("weighted-sum-only"))
    assert check.status == "PASS", check.reason


@pytest.mark.parametrize(
    ("fault", "moved"),
    [
        ("accepts-stray-resolution", None),
        (None, {"/objectives/0": "/objectives/0/resolution"}),  # a missing resolution reported at the field
        (None, {"/objectives/0/resolution": "/objectives/0"}),  # a stray resolution reported at the item
        ("weighted-sum-only", {"/objectives/0/rank": "/objectives/0"}),
        ("schema-issue-elsewhere", None),  # the hard instance's rank listed at another item
        ("schema-issue-code", None),  # listed with the failure's code, not INVALID_DATA
    ],
)
def test_a_rank_mistake_accepted_or_reported_elsewhere_fails(fault: str | None, moved: dict | None) -> None:
    assert _rank_check(RoutingServer(fault), moved).status == "FAIL"


def test_without_the_forms_the_rank_rule_is_not_tested() -> None:
    server = RoutingServer()
    runner = Runner(Server(server), "fake", [])
    runner.capability = server.get_capability({})
    del runner.capability["combinedObjectiveForms"]
    protocol.check_misplaced_rank(runner, runner.selection_request())
    assert runner.report.status_of("rejects-misplaced-rank") == "NOT_TESTED"


def test_a_report_reads_by_base_and_part() -> None:
    part = {"kind": "constraint", "id": "time_windows", "version": "0.1.0"}
    report = Report(target="s", binding="http")
    report.add(Check("solve/a", "problem_definition_evaluation", "r", "PASS", "ok", None, part))
    report.add(Check("solve/b", "problem_definition_evaluation", "r", "FAIL", "no", None, part))
    report.add(Check("capability", "protocol", "r", "PASS", "ok"))
    assert report.checks[0].to_json()["package"] == part
    assert "package" not in report.checks[2].to_json()
    text = report.to_text()
    assert "solve/b [constraint time_windows 0.1.0]: no" in text
    assert "constraint time_windows 0.1.0: 1 pass, 1 fail" in text
