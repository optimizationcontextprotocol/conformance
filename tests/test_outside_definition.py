"""The report's "outside the definition" section (specification: conformance, Outside the definition): the server's
own objectives, constraints, metrics and vendor data, listed, never checked, changing no outcome; and the input-layer
check that a server's input schema requires nothing the definition leaves optional (server/input-schema)."""

from __future__ import annotations

from types import SimpleNamespace

from conftest import running_http

from ocp_conformance import definition
from ocp_conformance.binding import Reply
from ocp_conformance.http_binding import HttpBinding
from ocp_conformance.report import Check, Report
from ocp_conformance.runner import Runner

SELECTION = {
    "objectives": [{"id": "minimize_total_distance", "weight": 1}],
    "constraints": [
        {"id": "volume_capacity", "hardness": "hard"},
        {"id": "all_visits_assigned", "hardness": "soft", "weight": 1},
    ],
}


def run_http(packages: list, fault: str | None = None) -> Report:
    with running_http(fault) as url:
        return Runner(HttpBinding(url, timeout=30), url, packages, job_timeout=30).run()


def test_input_the_server_requires_beyond_the_definition_fails_the_input_layer(routing_vehicles) -> None:
    report = run_http([routing_vehicles], "requires-more-input")
    assert not report.conforms
    check = next(c for c in report.checks if c.id == "input-schema-requires-no-more")
    assert check.status == "FAIL" and check.layer == "problem_definition_input"
    assert "/currency" in check.reason and "/vehicles/-/skills" in check.reason
    section = report.to_json()["outsideDefinition"]
    assert section == [{"problemDefinition": {"id": "routing.vehicles", "version": "0.3.0"}, "declaredByServer": []}]


def test_input_the_definition_requires_for_the_selection_passes(routing_vehicles) -> None:
    """The test server asks for volumes with volume_capacity and for penalties with a soft all_visits_assigned, as
    the definition does (requiredBy, requiredWhenSoft): the check passes and nothing lies outside the definition."""
    report = run_http([routing_vehicles])
    assert report.conforms
    check = next(c for c in report.checks if c.id == "input-schema-requires-no-more")
    assert check.status == "PASS"
    assert "Nothing: the server declares nothing of its own." in report.to_text()


def test_without_the_package_there_is_no_section() -> None:
    report = run_http([])
    assert "outsideDefinition" not in report.to_json()


def test_the_servers_own_declarations_are_listed_unchecked(routing_vehicles) -> None:
    defined = routing_vehicles.definition
    capability = {
        "objectives": [
            {"id": defined["objectives"][0]["id"]},
            {"id": "com.example/fewest_vehicles", "definition": "Number of vehicles used"},
        ],
        "constraints": [
            {"id": defined["constraints"][0]["id"]},
            {"id": "com.example/driver_breaks", "definition": "A 30-minute break within every 4.5 hours of driving"},
        ],
        "metrics": [{"id": "com.example/longest_route", "definition": "Longest route, in meters", "unit": "m"}],
    }
    reply = Reply(
        "get_input_schema",
        None,
        message={
            "kind": "GetInputSchemaResult",
            "valid": True,
            "inputSchema": defined["inputSchema"],
            "requiredFields": [
                {"path": "/input/vehicles/-/capacity/volume", "reason": "volume_capacity", "unit": "m3"},
                {"path": "/input/visits/-/unassignedPenalty", "reason": "soft all_visits_assigned", "unit": None},
                {"path": "/input/visits/-/serviceTime", "reason": "the server's own travel model", "unit": "s"},
                {"path": "/objectives/0/parameters/scale", "reason": "a selection field, not input", "unit": None},
            ],
        },
    )
    runner = SimpleNamespace(
        capability=capability, package=routing_vehicles, input_schemas_asked=lambda: [(SELECTION, reply)]
    )
    section = definition.outside_definition(runner)  # type: ignore[arg-type]
    assert set(section[0]) == {"problemDefinition", "declaredByServer"}
    assert section[0]["declaredByServer"] == [
        {"kind": "objective", "id": "com.example/fewest_vehicles", "definition": "Number of vehicles used"},
        {
            "kind": "constraint",
            "id": "com.example/driver_breaks",
            "definition": "A 30-minute break within every 4.5 hours of driving",
        },
        {"kind": "metric", "id": "com.example/longest_route", "definition": "Longest route, in meters"},
    ]

    report = Report("test", "http", problem_definitions=[routing_vehicles.reference], outside_definition=section)
    report.add(Check("capability", "protocol", "server/capability", "PASS", "answered"))
    report.selections_asked = 3
    assert report.to_json()["outsideDefinition"] == section  # a valid Conformance message
    assert report.conforms  # listed, not checked
    text = report.to_text()
    assert "  Declared by the server, not checked against the definition:" in text
    assert "    constraint com.example/driver_breaks: A 30-minute break within every 4.5 hours of driving" in text
    assert "serviceTime" not in text


def test_fields_a_core_type_requires_inside_an_optional_object_are_the_definitions() -> None:
    # routing.vehicles' optional timeWindow is a Core TimeWindow, which requires start and end when present.
    from ocp_conformance.definition import required_paths
    from ocp_conformance.schema import core

    definition_schema = {
        "type": "object",
        "properties": {"timeWindow": {"$ref": f"{core()['$id']}#/$defs/TimeWindow"}},
    }
    assert {"/timeWindow/start", "/timeWindow/end"} <= required_paths(definition_schema)
