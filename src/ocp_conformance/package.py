"""A problem definition package on disk: its definition, digest, lock, cases and reference evaluator.

Specification: problem-definitions, Packages, Digest and Bases, parts and locks. A definition assembled from a lock is
read as its assembled package, `definition.json` with `lock.json` beside it: its digest is the SHA-256 of the lock's
RFC 8785 form, and each case names the base or part it belongs to, or the lock for a combination case, one that
selects several parts and checks how they combine; `definedBy` on each metric, objective and constraint names the
base or part that defines it, so each field of a response is judged under that name (conformance, By base and part).
The bases and parts themselves are not read; the specification's definition check is what ties the lock to them.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import canonical, schema


class PackageError(Exception):
    """The folder is not a usable problem definition package."""


@dataclass
class Case:
    name: str
    layer: str  # problem_definition_input or problem_definition_evaluation
    request: dict  # an EvaluatorRequest: {input, objectives, constraints, solution?}
    expected: dict  # an EvaluatorResponse
    package: dict | None = None
    """For a definition assembled from a lock, the base or part the case belongs to, or the lock for a combination
    case: `{kind, id, version}`."""


@dataclass
class Package:
    folder: Path
    definition: dict
    digest: str
    """The definition's digest, its identity: the SHA-256 of its lock's RFC 8785 form, or, for a definition
    published without a lock, of definition.json exactly as it is on disk (problem-definitions, Digest)."""
    cases: list[Case] = field(default_factory=list)
    lock: dict | None = None
    """The definition's lock, `lock.json`, as parsed JSON; None for a definition published without one."""

    @property
    def id(self) -> str:
        return self.definition["id"]

    @property
    def version(self) -> str:
        return self.definition["version"]

    @property
    def reference(self) -> dict:
        return {"id": self.id, "version": self.version}

    def evaluate(self, request: dict, timeout: float = 60) -> dict:
        """Run the reference evaluator as its `command` in the package folder on one EvaluatorRequest, and return its
        EvaluatorResponse. Raises PackageError when it fails or answers something that is not one."""
        command = self.definition["evaluator"]["command"]
        try:
            run = subprocess.run(
                command, cwd=self.folder, input=json.dumps(request), capture_output=True, text=True, timeout=timeout
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PackageError(f"the reference evaluator did not run: {exc}") from exc
        if run.returncode != 0:
            last = (run.stderr.strip().splitlines() or ["no output"])[-1]
            raise PackageError(f"the reference evaluator failed: {last}")
        try:
            response = json.loads(run.stdout)
        except json.JSONDecodeError as exc:
            raise PackageError("the reference evaluator did not write JSON") from exc
        problems = schema.core_errors("EvaluatorResponse", response)
        if problems:
            raise PackageError(f"the reference evaluator's response is not an EvaluatorResponse: {problems[0]}")
        return response

    @property
    def combined_forms(self) -> list[str]:
        """The combined objective forms the definition offers: for one assembled from a lock, its
        `combinedObjectiveForms` (Core's `weighted_sum` and `lexicographic`, and any a required extension adds); for
        one written whole, the one form its `combinedObjective` names (problem-definitions, Combined objective)."""
        forms = self.definition.get("combinedObjectiveForms")
        if forms:
            return [f["form"] for f in forms]
        return [self.definition["combinedObjective"]["form"]]

    def tolerance_of_metric(self, metric_id: str) -> dict:
        for metric in self.definition["metrics"]:
            if metric["id"] == metric_id and metric.get("tolerance"):
                return metric["tolerance"]
        return self.definition["tolerance"]

    def tolerance_of_constraint(self, constraint_id: str | None) -> dict:
        for constraint in self.definition["constraints"]:
            if constraint["id"] == constraint_id and constraint.get("tolerance"):
                return constraint["tolerance"]
        return self.definition["tolerance"]

    def tolerance_of_combined(self, value: object = None) -> dict:
        """The agreement tolerance of the combined objective `value`: for a list, of the `lexicographic` form when the
        definition gives that form its own (solve, Ranked objectives, Agreement); else of `combinedObjective`, or the
        definition's."""
        if isinstance(value, list):
            for form in self.definition.get("combinedObjectiveForms") or []:
                if form.get("form") == "lexicographic" and form.get("tolerance"):
                    return form["tolerance"]
        return self.definition["combinedObjective"].get("tolerance") or self.definition["tolerance"]

    def satisfied_within(self, constraint_id: str | None) -> float:
        for constraint in self.definition["constraints"]:
            if constraint["id"] == constraint_id:
                return constraint["satisfiedWithin"]
        return 0

    @property
    def lock_reference(self) -> dict | None:
        """The lock's name, `{kind, id, version}`, or None for a definition published without one."""
        return {"kind": "lock", "id": self.lock["id"], "version": self.lock["version"]} if self.lock else None

    @property
    def base_reference(self) -> dict | None:
        """The pinned base's name, `{kind, id, version}`, or None for a definition published without a lock."""
        return (
            {"kind": "base", "id": self.lock["base"]["id"], "version": self.lock["base"]["version"]}
            if self.lock
            else None
        )

    def defined_by(self, kind: str, item_id: str) -> dict | None:
        """The base or part that defines the definition's metric, objective or constraint (kind: metrics, objectives,
        constraints) with this ID, its `definedBy` `{kind, id, version}`; None for a definition written whole or an
        ID it does not have (problem-definitions, Assembly; conformance, By base and part)."""
        declared = self.declaration(kind, item_id)
        return declared.get("definedBy") if declared else None

    def declaration(self, kind: str, item_id: str) -> dict | None:
        """The definition's metric, objective or constraint (kind: metrics, objectives, constraints) with this ID, or
        None."""
        return next((d for d in self.definition[kind] if d["id"] == item_id), None)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load(folder: Path) -> Package:
    """Read a package, checking that it is a ProblemDefinition and that every file matches its digest."""
    folder = folder.resolve()
    path = folder / "definition.json"
    try:
        raw = path.read_bytes()
        definition = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise PackageError(f"{path}: {exc}") from exc
    problems = schema.core_errors("ProblemDefinition", definition)
    if problems:
        raise PackageError(f"{path} is not a ProblemDefinition: {problems[0]}")
    lock = load_lock(folder, definition) if definition.get("lock") else None
    package = Package(folder, definition, canonical.sha256(lock) if lock else sha256(raw), lock=lock)
    files = [definition["evaluator"], *definition["cases"]]
    for entry in files:
        file = folder / entry["path"]
        if not file.is_file():
            raise PackageError(f"{file}: listed in definition.json but missing")
        if sha256(file.read_bytes()) != entry["digest"]["sha256"]:
            raise PackageError(f"{file}: does not match its digest in definition.json")
    for entry in definition["cases"]:
        document = json.loads((folder / entry["path"]).read_text())
        problems = schema.core_errors("ProblemDefinitionCaseFile", document)
        if problems:
            raise PackageError(f"{entry['path']} is not a ProblemDefinitionCaseFile: {problems[0]}")
        owner = document.get("package")
        if lock is not None and not pinned(lock, owner):
            raise PackageError(
                f"{entry['path']}: names {_show(owner) if owner else 'no base or part'}, which the lock does not pin"
            )
        package.cases.append(
            Case(document["name"], document["layer"], document["request"], document["expected"], owner)
        )
    if lock is not None:
        _check_combination_cases(folder, lock, package)
    return package


def _check_combination_cases(folder: Path, lock: dict, package: Package) -> None:
    """The package's combination cases are its cases whose `package` names the lock, read from `cases/` like every
    other (problem-definitions, Assembly: the package holds every case). The lock's own list of them is used only to
    confirm them when the lock's documents are at hand, beside `lock.json` at `documents/{digest}` (problem-definitions,
    Locks, Where the documents come from): each such document matches the SHA-256 that names it and is among the
    package's cases as written. A package without its documents is read from `cases/` alone."""
    reference = {"kind": "lock", "id": lock["id"], "version": lock["version"]}
    documents = (folder / package.definition["lock"]["path"]).parent / "documents"
    for entry in lock.get("cases", []):
        file = documents / entry["digest"]["sha256"]
        if not file.is_file():
            continue
        raw = file.read_bytes()
        if sha256(raw) != entry["digest"]["sha256"]:
            raise PackageError(f"{file}: does not match the SHA-256 that names it")
        written = json.loads(raw)
        copy = next((c for c in package.cases if c.name == written.get("name") and c.package == reference), None)
        if copy is None or (copy.layer, copy.request, copy.expected) != (
            written.get("layer"),
            written.get("request"),
            written.get("expected"),
        ):
            raise PackageError(f"{file}: the lock's combination case is not among the package's cases as written")


def load_lock(folder: Path, definition: dict) -> dict:
    """The lock `definition.json` names, checked: a ProblemDefinitionLock whose RFC 8785 SHA-256 is the digest
    definition.json gives it, for the same definition (problem-definitions, Assembly)."""
    entry = definition["lock"]
    path = folder / entry["path"]
    try:
        lock = schema.loads_strict(path.read_bytes())
    except (OSError, schema.NotStrictJson) as exc:
        raise PackageError(f"{path}: {exc}") from exc
    problems = schema.core_errors("ProblemDefinitionLock", lock)
    if problems:
        raise PackageError(f"{path} is not a ProblemDefinitionLock: {problems[0]}")
    try:
        found = canonical.sha256(lock)
    except canonical.NotCanonical as exc:
        raise PackageError(f"{path} has no RFC 8785 form: {exc}") from exc
    if found != entry["digest"]["sha256"]:
        raise PackageError(f"{path}: its RFC 8785 SHA-256 is {found}, not the digest in definition.json")
    if (lock["id"], lock["version"]) != (definition["id"], definition["version"]):
        raise PackageError(f"{path} is the lock of {lock['id']} {lock['version']}, not of this definition")
    return lock


def pinned(lock: dict, reference: dict | None) -> bool:
    """Whether a case's `package`, `{kind, id, version}`, is the lock's base, a part it pins, or the lock itself (a
    combination case)."""
    if not isinstance(reference, dict):
        return False
    kind, key = reference.get("kind"), (reference.get("id"), reference.get("version"))
    if kind == "lock":
        return key == (lock["id"], lock["version"])
    if kind == "base":
        return key == (lock["base"]["id"], lock["base"]["version"])
    pins = {"constraint": lock["constraints"], "objective": lock["objectives"]}.get(kind)
    if pins is None:
        pins = [p for p in lock["parts"] if p["kind"] == kind]
    return any(key == (p["id"], p["version"]) for p in pins)


def _show(reference: dict) -> str:
    return f"{reference.get('kind')} {reference.get('id')} {reference.get('version')}"


def as_request_selection(objectives: list[dict], constraints: list[dict]) -> dict[str, list[dict]]:
    """A case's applied selection in the form a request takes, saying the same thing in the fewest fields: a hard
    instance has no weight, an instance ID equal to the constraint's ID and empty parameters are left out (each is
    what absence means: input-schema, Selection), as the conformance page asks (Layers). A rank and a resolution are
    the client's choices and are always stated (basic/selection, Defaults), so they are kept as they are."""
    request_objectives = []
    for o in objectives:
        item: dict[str, Any] = {"id": o["id"], "weight": o["weight"]}
        for name in ("rank", "resolution"):
            if o.get(name) is not None:
                item[name] = o[name]
        if o.get("parameters"):
            item["parameters"] = o["parameters"]
        request_objectives.append(item)
    request_constraints = []
    for c in constraints:
        item = {"id": c["id"], "hardness": c["hardness"]}
        if c.get("instanceId") not in (None, c["id"]):
            item["instanceId"] = c["instanceId"]
        if c["hardness"] == "soft":
            item["weight"] = c["weight"]
        if c.get("rank") is not None:
            item["rank"] = c["rank"]
        if c.get("parameters"):
            item["parameters"] = c["parameters"]
        request_constraints.append(item)
    return {"objectives": request_objectives, "constraints": request_constraints}
