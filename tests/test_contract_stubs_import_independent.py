"""Import each contract stub in a fresh interpreter without site packages."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STUBS = sorted(path.relative_to(ROOT) for path in ROOT.glob("contracts/*/interface.py"))


@pytest.mark.parametrize("stub", STUBS, ids=str)
def test_contract_stub_imports_independently(stub: Path) -> None:
    module = ".".join(stub.with_suffix("").parts)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-S",
            "-c",
            "import importlib, sys; importlib.import_module(sys.argv[1])",
            module,
        ],
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, f"{stub} failed to import:\n{result.stderr}"
