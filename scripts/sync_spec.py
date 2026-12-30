"""Copy the specification files this repository uses from a checkout of the specification, or check the copy.

Copied, never edited by hand:

- `schema/draft/core.schema.json` to `src/ocp_conformance/schemas/draft/core.schema.json`, the Core schema the
  runner validates every message against;
- each problem definition package `problems/{id}/{version}/` (its `definition.json`, the files it names and, for a
  definition assembled from a lock, `lock.json`) to `problems/{id}/{version}/`, which the tests and the test servers
  use. The package holds every case, the lock's combination cases included, in `cases/`; the lock's documents, its
  bases, parts and the combination cases' sources, are not copied.

`SPEC_SOURCE.json` records the commit of the checkout the files were copied from.

    uv run python scripts/sync_spec.py ../optimizationcontextprotocol          # copy, and record the commit
    uv run python scripts/sync_spec.py ../optimizationcontextprotocol --check  # exit 1 if a copy differs

tests/test_spec_sync.py runs the check when the specification sits next to this repository.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ("schema/draft/core.schema.json", ROOT / "src" / "ocp_conformance" / "schemas" / "draft" / "core.schema.json")
PROBLEMS = ROOT / "problems"


def package_files(package: Path) -> list[str]:
    """definition.json and every file it names, its lock included, as paths relative to the package."""
    definition = json.loads((package / "definition.json").read_text())
    lock = [definition["lock"]["path"]] if definition.get("lock") else []
    return ["definition.json", *lock, definition["evaluator"]["path"], *(case["path"] for case in definition["cases"])]


def pairs(spec: Path) -> list[tuple[Path, Path]]:
    """(source, copy) for every file this repository copies."""
    found = [(spec / SCHEMA[0], SCHEMA[1])]
    for package in sorted((spec / "problems").glob("*/*/definition.json")):
        folder = package.parent
        relative = folder.relative_to(spec / "problems")
        found += [(folder / name, PROBLEMS / relative / name) for name in package_files(folder)]
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("spec_dir", type=Path, help="a checkout of the specification repository")
    parser.add_argument("--check", action="store_true", help="exit 1 if a copy differs from the specification")
    args = parser.parse_args()
    spec = args.spec_dir.resolve()
    expected = pairs(spec)

    if args.check:
        stale = [copy for source, copy in expected if not copy.exists() or copy.read_bytes() != source.read_bytes()]
        wanted = {copy for _, copy in expected}
        extra = [p for p in PROBLEMS.rglob("*") if p.is_file() and p not in wanted and "__pycache__" not in p.parts]
        for path in stale + extra:
            print(f"differs from the specification: {path.relative_to(ROOT)}", file=sys.stderr)
        if stale or extra:
            print(f"run: uv run python scripts/sync_spec.py {args.spec_dir}", file=sys.stderr)
            return 1
        return 0

    if PROBLEMS.exists():
        shutil.rmtree(PROBLEMS)
    for source, copy in expected:
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(source.read_bytes())
    commit = subprocess.run(
        ["git", "-C", str(spec), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    record = {"repository": "optimizationcontextprotocol/optimizationcontextprotocol", "commit": commit}
    (ROOT / "SPEC_SOURCE.json").write_text(json.dumps(record, indent=2) + "\n")
    print(f"copied {len(expected)} files from {spec} at {commit[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
