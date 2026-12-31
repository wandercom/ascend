"""Check the published database interface without calling its stubs."""

import importlib.util
import inspect
import runpy
import sqlite3
import sys
from pathlib import Path
from typing import get_type_hints

import pytest

from ascend import db

STUB = (
    Path(__file__).resolve().parents[2]
    / "contracts"
    / "contracts_contracts_src_ascend_db_interface_interface"
    / "interface.py"
)
spec = importlib.util.spec_from_file_location("interface", STUB)
assert spec is not None and spec.loader is not None
interface = importlib.util.module_from_spec(spec)
spec.loader.exec_module(interface)


def test_schema_exports_match_implementation():
    assert interface.SCHEMA_VERSION == db.SCHEMA_VERSION
    assert interface._SCHEMA_SQL == db._SCHEMA_SQL


@pytest.mark.parametrize(
    "name, return_type",
    [
        ("get_connection", sqlite3.Connection),
        ("init_db", sqlite3.Connection),
        ("check_db", interface.HealthCheckResult),
    ],
)
def test_database_signature(name, return_type):
    function = getattr(interface, name)
    parameters = inspect.signature(function).parameters
    assert list(parameters) == ["db_path"]
    assert parameters["db_path"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert parameters["db_path"].default is inspect.Parameter.empty
    assert get_type_hints(function) == {"db_path": Path, "return": return_type}


def test_health_check_result_fields():
    assert get_type_hints(interface.HealthCheckResult) == {
        "ok": bool,
        "error": str,
        "version": int,
        "tables": dict,
    }


@pytest.mark.parametrize("include_root", [True, False])
def test_collection_with_src_on_path(monkeypatch, include_root):
    root = Path(__file__).resolve().parents[2]
    paths = [entry for entry in sys.path if Path(entry).resolve() != root]
    monkeypatch.setattr(sys, "path", paths)
    monkeypatch.syspath_prepend(str(root / "src"))
    if include_root:
        monkeypatch.syspath_prepend(str(root))
    for name in list(sys.modules):
        if name == "contracts" or name.startswith("contracts."):
            monkeypatch.delitem(sys.modules, name)

    namespace = runpy.run_path(__file__)
    assert namespace["interface"].SCHEMA_VERSION == db.SCHEMA_VERSION
