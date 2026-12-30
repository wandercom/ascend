"""Import each contract stub in a fresh interpreter without site packages."""

from __future__ import annotations

import importlib
import inspect
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import get_type_hints

import pytest

ROOT = Path(__file__).resolve().parents[1]
STUBS = sorted(path.relative_to(ROOT) for path in ROOT.glob("contracts/*/interface.py"))
DB_STUBS = [stub for stub in STUBS if "_db" in stub.parent.name]

LOAD_STUB = """
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("stub", sys.argv[1])
stub = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = stub
spec.loader.exec_module(stub)
"""


@pytest.mark.parametrize("stub", STUBS, ids=str)
def test_contract_stub_imports_independently(stub: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-I",
            "-S",
            "-c",
            LOAD_STUB,
            str(ROOT / stub),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, f"{stub} failed to import:\n{result.stderr}"


@pytest.mark.parametrize("stub", STUBS, ids=str)
def test_contract_annotations_resolve(stub: Path) -> None:
    module = importlib.import_module(".".join(stub.with_suffix("").parts))
    namespace = vars(module).copy()
    if "_summarizer" in stub.parent.name:
        # Only the non-standard types need stand-ins.
        namespace["anthropic"] = SimpleNamespace(Anthropic=object)
        namespace.setdefault("AscendConfig", object)
    for member in vars(module).values():
        if inspect.isfunction(member) or inspect.isclass(member):
            if member.__module__ == module.__name__:
                get_type_hints(member, globalns=namespace)


@pytest.mark.parametrize("stub", DB_STUBS, ids=str)
def test_schema_discovery(stub: Path) -> None:
    from ascend.db import _SCHEMA_SQL

    module = importlib.import_module(".".join(stub.with_suffix("").parts))
    assert "get_connection" in dir(module)
    assert module._SCHEMA_SQL == _SCHEMA_SQL
    assert "_SCHEMA_SQL" in dir(module)
    assert dict(inspect.getmembers(module))["_SCHEMA_SQL"] == _SCHEMA_SQL
