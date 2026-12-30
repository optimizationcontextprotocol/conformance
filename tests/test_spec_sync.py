"""The copied specification files (the Core schema and the definition packages) match the specification, when a
checkout sits next to this repository or OCP_SPEC_DIR names one."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import ROOT

SPEC_DIR = Path(os.environ.get("OCP_SPEC_DIR") or ROOT.parent / "optimizationcontextprotocol")


@pytest.mark.skipif(
    not (SPEC_DIR / "schema" / "draft" / "core.schema.json").exists(), reason="no specification checkout"
)
def test_copies_match_the_specification() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "sync_spec.py"), str(SPEC_DIR), "--check"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
