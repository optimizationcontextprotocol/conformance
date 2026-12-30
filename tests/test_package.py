"""A problem definition package read from disk: a definition assembled from a lock, its digest and its cases by base
and part (problem-definitions, Digest and Bases, parts and locks; conformance, By base and part)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest
from conftest import ROUTING_VEHICLES

from ocp_conformance import canonical, package
from ocp_conformance.package import as_request_selection


def test_a_definition_assembled_from_a_lock_has_its_lock_s_digest(routing_vehicles) -> None:
    lock = json.loads((ROUTING_VEHICLES / "lock.json").read_text())
    assert routing_vehicles.lock == lock
    assert routing_vehicles.digest == canonical.sha256(lock) == routing_vehicles.definition["lock"]["digest"]["sha256"]
    assert routing_vehicles.combined_forms == ["weighted_sum", "lexicographic"]
    assert package.load(ROUTING_VEHICLES.parent / "0.2.0").combined_forms == ["weighted_sum"]


def test_each_case_names_the_base_or_part_it_belongs_to(routing_vehicles) -> None:
    owners = {case.name: case.package for case in routing_vehicles.cases}
    assert owners["matrix-not-square"] == {"kind": "base", "id": "routing.vehicles", "version": "0.3.0"}
    assert owners["visit-outside-window"]["kind"] == "constraint"
    assert owners["visit-outside-window"]["id"] == "time_windows"
    assert owners["objectives-with-scales"]["kind"] == "objective"
    assert all(package.pinned(routing_vehicles.lock, owner) for owner in owners.values())


def test_the_lock_s_combination_cases_are_cases_of_the_lock(routing_vehicles) -> None:
    """The package holds every combination case in `cases/`, with `package` naming the lock, so a report reads it apart
    from the base and the parts (conformance, By base and part); the package needs no `combinations/` beside it."""
    lock = routing_vehicles.lock
    reference = {"kind": "lock", "id": lock["id"], "version": lock["version"]}
    named = {case.name for case in routing_vehicles.cases if case.package == reference}
    assert len(named) == len(lock["cases"])
    assert {"ranked", "weighted-sum-of-every-part", "instance-id-in-two-parts"} <= named
    assert not (ROUTING_VEHICLES / "combinations").exists()


def _with_documents(tmp_path: Path) -> tuple[Path, Path]:
    """A copy of the package whose lock lists, for its combination case `ranked`, the digest of a document at hand
    beside `lock.json`, `documents/{digest}`: the case as the package holds it. The lock and its digest in
    definition.json are rewritten to match."""
    folder = _copy(tmp_path)
    case = (folder / "cases" / "ranked.json").read_bytes()
    digest = hashlib.sha256(case).hexdigest()
    (folder / "documents").mkdir()
    (folder / "documents" / digest).write_bytes(case)
    lock = json.loads((folder / "lock.json").read_text())
    entry = next(e for e in lock["cases"] if e["path"].endswith("/ranked.json"))
    entry["digest"]["sha256"] = digest
    (folder / "lock.json").write_text(json.dumps(lock))
    definition = json.loads((folder / "definition.json").read_text())
    definition["lock"]["digest"]["sha256"] = canonical.sha256(lock)
    (folder / "definition.json").write_text(json.dumps(definition))
    return folder, folder / "documents" / digest


def test_a_combination_case_at_hand_confirms_the_package_s_copy(tmp_path: Path) -> None:
    """When the lock's documents are at hand, at `documents/{digest}` beside `lock.json`, each combination case there
    matches the digest that names it and is among the package's cases as written (problem-definitions, Locks)."""
    folder, document = _with_documents(tmp_path)
    assert package.load(folder).lock is not None
    path = folder / "cases" / "ranked.json"
    case = json.loads(path.read_text())
    case["expected"]["combinedObjective"] = [0, 0, 0]
    path.write_bytes(json.dumps(case).encode())
    definition = json.loads((folder / "definition.json").read_text())
    entry = next(e for e in definition["cases"] if e["path"].endswith("/ranked.json"))
    entry["digest"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (folder / "definition.json").write_text(json.dumps(definition))
    with pytest.raises(package.PackageError, match="not among the package's cases as written"):
        package.load(folder)
    document.write_bytes(document.read_bytes() + b" ")
    with pytest.raises(package.PackageError, match="does not match the SHA-256 that names it"):
        package.load(folder)


def test_a_definition_without_a_lock_keeps_the_digest_of_its_bytes() -> None:
    older = package.load(ROUTING_VEHICLES.parent / "0.1.1")
    assert older.lock is None
    assert all(case.package is None for case in older.cases)


def _copy(tmp_path: Path) -> Path:
    folder = tmp_path / "routing.vehicles"
    shutil.copytree(ROUTING_VEHICLES, folder)
    return folder


def test_a_lock_that_does_not_match_its_digest_is_refused(tmp_path: Path) -> None:
    folder = _copy(tmp_path)
    lock = json.loads((folder / "lock.json").read_text())
    lock["title"] += " (changed)"
    (folder / "lock.json").write_text(json.dumps(lock))
    with pytest.raises(package.PackageError, match="not the digest in definition.json"):
        package.load(folder)


def test_a_case_of_a_part_the_lock_does_not_pin_is_refused(tmp_path: Path) -> None:
    folder = _copy(tmp_path)
    path = folder / "cases" / "visit-outside-window.json"
    case = json.loads(path.read_text())
    case["package"] = {"kind": "constraint", "id": "max_stops", "version": "0.1.0"}
    path.write_bytes(json.dumps(case).encode())
    definition = json.loads((folder / "definition.json").read_text())
    entry = next(e for e in definition["cases"] if e["path"].endswith("visit-outside-window.json"))
    entry["digest"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (folder / "definition.json").write_text(json.dumps(definition))
    with pytest.raises(package.PackageError, match="which the lock does not pin"):
        package.load(folder)


def test_a_request_selection_keeps_ranks_and_resolutions() -> None:
    objectives = [
        {"id": "a", "weight": 1, "rank": 1, "resolution": 0.5, "parameters": {}},
        {"id": "b", "weight": 2, "parameters": {"scale": 2}},
    ]
    constraints = [
        {"id": "c", "instanceId": "c", "hardness": "soft", "weight": 3, "rank": 2, "parameters": {}},
        {"id": "d", "instanceId": "d", "hardness": "hard", "weight": None, "parameters": {}},
    ]
    assert as_request_selection(objectives, constraints) == {
        "objectives": [
            {"id": "a", "weight": 1, "rank": 1, "resolution": 0.5},
            {"id": "b", "weight": 2, "parameters": {"scale": 2}},
        ],
        "constraints": [{"id": "c", "hardness": "soft", "weight": 3, "rank": 2}, {"id": "d", "hardness": "hard"}],
    }


def test_definition_json_names_who_defines_each_metric_objective_and_constraint(routing_vehicles) -> None:
    """`definedBy` names the base or part that defines each metric, objective and constraint: the base's metric that an
    objective part optimizes is the base's (problem-definitions, Assembly; conformance, By base and part)."""
    base = routing_vehicles.base_reference
    assert routing_vehicles.defined_by("metrics", "total_distance") == base
    distance = {"kind": "objective", "id": "minimize_total_distance", "version": "0.1.0"}
    assert routing_vehicles.defined_by("objectives", "minimize_total_distance") == distance
    windows = {"kind": "constraint", "id": "time_windows", "version": "0.1.0"}
    assert routing_vehicles.defined_by("constraints", "time_windows") == windows
    assert package.load(ROUTING_VEHICLES.parent / "0.1.1").defined_by("metrics", "total_distance") is None
