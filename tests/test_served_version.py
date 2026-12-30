"""Which served version a run checks (capability, Served definition): the one the server describes when the runner
holds its package, else a served version it holds a package for, asked for by name."""

from __future__ import annotations

import copy

import pytest
from conftest import ROUTING_VEHICLES
from routing_vehicles import RoutingServer

from ocp_conformance import package, protocol, schema
from ocp_conformance.binding import Reply
from ocp_conformance.runner import Runner

OTHER = ROUTING_VEHICLES.parent / "0.2.0"


class TwoVersions:
    """Serves routing.vehicles 0.3.0, the test server's, and another version, and describes `first` unless a request
    names the other."""

    name = "fake"
    key = "http"

    def __init__(self, first: dict, other: dict) -> None:
        self.base = RoutingServer().get_capability({})
        served = self.base["problemDefinition"]
        self.versions = {served["version"]: served, other["version"]: other}
        self.first = first["version"]
        self.replies: list[Reply] = []

    def call(self, operation: str, message: dict | None) -> Reply:
        assert operation == "get_capability"
        version = (message or {}).get("problemDefinition", {}).get("version", self.first)
        cap = copy.deepcopy(self.base)
        cap["problemDefinition"] = copy.deepcopy(self.versions[version])
        order = [self.first] + [v for v in self.versions if v != self.first]
        cap["problemDefinitions"] = [
            {k: self.versions[v][k] for k in ("id", "version", "digest", "lock")} for v in order
        ]
        assert not schema.core_errors("GetCapabilityResult", cap)
        reply = Reply(operation, message, cap)
        self.replies.append(reply)
        return reply


@pytest.fixture(scope="module")
def other() -> package.Package:
    return package.load(OTHER)


def served(pkg: package.Package) -> dict:
    return pkg.reference | {
        "digest": {"sha256": pkg.digest},
        "lock": pkg.lock,
        "inputSchema": pkg.definition["inputSchema"],
        "solutionSchema": pkg.definition["solutionSchema"],
    }


@pytest.mark.parametrize("order", ["other-first", "served-first"])
def test_given_both_packages_the_run_checks_the_version_the_server_describes(routing_vehicles, other, order) -> None:
    packages = [other, routing_vehicles] if order == "other-first" else [routing_vehicles, other]
    binding = TwoVersions(routing_vehicles.reference, served(other))
    r = Runner(binding, "fake", packages)
    protocol.check_capability(r)
    r.choose_package()
    assert r.definition_ref == routing_vehicles.reference
    assert r.package is routing_vehicles
    assert len(binding.replies) == 1  # nothing asked by name
    assert r.report.problem_definitions == [routing_vehicles.reference]


def test_without_the_described_version_s_package_the_run_asks_for_one_it_holds(routing_vehicles, other) -> None:
    binding = TwoVersions(routing_vehicles.reference, served(other))
    r = Runner(binding, "fake", [other])
    protocol.check_capability(r)
    r.choose_package()
    assert r.definition_ref == other.reference
    assert r.package is other
    assert binding.replies[-1].request["problemDefinition"] == other.reference
