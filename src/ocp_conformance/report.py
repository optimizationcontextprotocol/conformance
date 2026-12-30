"""Check outcomes and the `Conformance` report they make (specification: conformance).

Every check names the specification rule it enforces. A check that could not run is NOT_TESTED, which never counts
as a pass: a server conforms, as far as this suite checks, only when every check is PASS or NOT_APPLICABLE.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import __version__, schema

SITE = "https://optimizationcontextprotocol.io"
SPEC = f"{SITE}/specification/draft/"
LAYERS = {
    "protocol": "Protocol",
    "problem_definition_input": "Problem definition: input",
    "problem_definition_evaluation": "Problem definition: evaluation",
    "capability": "Capability",
}
STATUSES = ("PASS", "FAIL", "NOT_TESTED", "NOT_APPLICABLE")
# The suite version is a semantic version (Reference); the package version follows Python's rules.
SUITE = {"id": "ocp-conformance", "version": __version__.replace(".dev0", "-dev")}


@dataclass
class Check:
    id: str
    layer: str
    rule: str  # the specification page and section, such as "basic#message-format", or a site path such as an
    # extension's page, "/extensions/document-references#fetching-a-reference"
    status: str  # PASS, FAIL, NOT_TESTED or NOT_APPLICABLE
    reason: str
    problem_definition: dict | None = None
    package: dict | None = None
    """For a check of a case of a definition assembled from a lock: the base, part or lock it is judged under,
    `{kind, id, version}` (conformance, By base and part)."""

    def to_json(self) -> dict:
        document = {
            "id": self.id,
            "layer": self.layer,
            "problemDefinition": self.problem_definition,
            "status": self.status,
            "reason": f"{self.reason} (rule: {SITE + self.rule if self.rule.startswith('/') else SPEC + self.rule})",
        }
        if self.package is not None:
            document["package"] = self.package
        return document


@dataclass
class Report:
    target: str
    binding: str
    checks: list[Check] = field(default_factory=list)
    implementation: dict = field(default_factory=lambda: {"name": "unknown", "version": "unknown"})
    # SHA-256 hex of the exact artifact checked, when the suite was given it (--artifact). A check of a running server
    # by its address has none, and the report leaves `artifact` out (conformance, Conformance report).
    artifact: str | None = None
    problem_definitions: list[dict] = field(default_factory=list)
    # What the server takes beyond each definition: listed, never checked, and no change to `conforms`
    # (conformance, Outside the definition).
    outside_definition: list[dict] = field(default_factory=list)
    # Why the server could not be reached at all, when the first call made no connection; the checks stay as they are.
    unreachable: str | None = None
    selections_asked: int = 0  # the selections the server offers among those get input schema was asked about

    def add(self, check: Check) -> Check:
        if any(c.id == check.id for c in self.checks):
            raise ValueError(f"check {check.id} reported twice")
        self.checks.append(check)
        return check

    @property
    def conforms(self) -> bool:
        return bool(self.checks) and all(c.status in ("PASS", "NOT_APPLICABLE") for c in self.checks)

    def status_of(self, check_id: str) -> str:
        return next(c.status for c in self.checks if c.id == check_id)

    def to_json(self) -> dict:
        document = {
            "protocolVersion": schema.PROTOCOL_VERSION,
            "kind": "Conformance",
            "implementation": self.implementation,
            "suite": SUITE,
            "problemDefinitions": self.problem_definitions or [{"id": "unknown", "version": "0.0.0"}],
            "checks": [c.to_json() for c in self.checks],
        }
        if self.artifact:
            document["artifact"] = {"sha256": self.artifact}
        if self.outside_definition:
            document["outsideDefinition"] = self.outside_definition
        problems = schema.core_errors("Conformance", document)
        if problems:  # a bug in the runner, never the server's fault
            raise AssertionError(f"the report is not a valid Conformance message: {problems}")
        return document

    def to_text(self) -> str:
        name = f"{self.implementation['name']} {self.implementation['version']}"
        lines = [f"OCP {schema.PROTOCOL_VERSION} conformance of {name} over {self.binding}: {self.target}"]
        lines.append(f"Artifact: sha256 {self.artifact}" if self.artifact else "Artifact: not given (--artifact)")
        if self.unreachable:
            lines.append(f"Cannot reach the server at {self.target}: {self.unreachable}")
        for layer, title in LAYERS.items():
            checks = [c for c in self.checks if c.layer == layer]
            if not checks:
                continue
            counts = {s: sum(c.status == s for c in checks) for s in STATUSES}
            summary = ", ".join(f"{n} {s.lower().replace('_', ' ')}" for s, n in counts.items() if n)
            lines += ["", f"{title}: {summary}"]
            mark = {"PASS": "PASS", "FAIL": "FAIL", "NOT_TESTED": "----", "NOT_APPLICABLE": "n/a "}
            for c in checks:
                detail = "" if c.status == "PASS" else f": {c.reason}"
                part = f" [{_package_name(c.package)}]" if c.package else ""
                lines.append(f"  {mark[c.status]}  {c.id}{part}{detail}")
        lines += self.by_package_text()
        lines += self.outside_text()
        failed = sum(c.status == "FAIL" for c in self.checks)
        untested = sum(c.status == "NOT_TESTED" for c in self.checks)
        lines.append("")
        if self.conforms:
            lines.append("Result: every check passed or does not apply.")
        else:
            cause = f" The server at {self.target} could not be reached." if self.unreachable else ""
            lines.append(
                f"Result: does not conform. {failed} failed, {untested} not tested (not tested is not a pass).{cause}"
            )
        return "\n".join(lines)

    def by_package_text(self) -> list[str]:
        """The checks of the definition's cases, counted by the base, part or lock each is judged under, so a report
        reads part by part (conformance, By base and part). Empty for a definition published without a lock."""
        counted: dict[str, dict[str, int]] = {}
        for c in self.checks:
            if c.package:
                counts = counted.setdefault(_package_name(c.package), dict.fromkeys(STATUSES, 0))
                counts[c.status] += 1
        if not counted:
            return []
        lines = ["", "By base and part (the problem definition checks judged under each)"]
        for name, counts in counted.items():
            summary = ", ".join(f"{n} {s.lower().replace('_', ' ')}" for s, n in counts.items() if n)
            lines.append(f"  {name}: {summary}")
        return lines

    def outside_text(self) -> list[str]:
        lines = []
        for outside in self.outside_definition:
            ref = outside["problemDefinition"]
            lines += [
                "",
                f"Outside the definition {ref['id']} {ref['version']} (listed, not checked; no effect on the result)",
            ]
            if outside["declaredByServer"]:
                lines.append("  Declared by the server, not checked against the definition:")
            for item in outside["declaredByServer"]:
                meaning = f": {item['definition']}" if item["definition"] else " (no definition given)"
                lines.append(f"    {item['kind']} {item['id']}{meaning}")
            if not outside["declaredByServer"]:
                lines.append("  Nothing: the server declares nothing of its own.")
        return lines

    def dumps(self) -> str:
        return json.dumps(self.to_json(), indent=2)


def _package_name(reference: dict) -> str:
    return f"{reference['kind']} {reference['id']} {reference['version']}"
