"""Check the database interface against its published contract."""

import importlib.util
import inspect
import re
import runpy
import sqlite3
import sys
from pathlib import Path
from typing import get_type_hints

import pytest

STUB = Path(__file__).resolve().parents[2] / "contracts/src_ascend_db/interface.py"


def load_interface():
    spec = importlib.util.spec_from_file_location("_db_contract_interface", STUB)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


interface = load_interface()


def test_smoke_file_loads_without_contracts_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "contracts.src_ascend_db", None)
    monkeypatch.delitem(sys.modules, interface.__name__)
    assert runpy.run_path(__file__)["interface"].__file__ == str(STUB)


@pytest.mark.parametrize(
    "table",
    [
        "schema_version",
        "teams",
        "members",
        "member_flags",
        "team_members",
        "meetings",
        "meeting_items",
        "goals",
        "performance_snapshots",
        "sync_watermarks",
        "coaching_entries",
        "schedules",
        "flags",
        "investigations",
        "consequential_actions",
    ],
)
def test_schema_creates_table_if_missing(table):
    sql = " ".join(interface._SCHEMA_SQL.split())
    assert re.search(rf"\bCREATE TABLE IF NOT EXISTS {table} *\(", sql, re.I)


def test_schema_exports():
    assert interface._SCHEMA_SQL.strip()
    assert type(interface.SCHEMA_VERSION) is int


@pytest.mark.parametrize(
    "name, return_type",
    [
        ("get_connection", sqlite3.Connection),
        ("init_db", sqlite3.Connection),
        ("check_db", dict),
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
    assert inspect.isclass(interface.HealthCheckResult)
    assert get_type_hints(interface.HealthCheckResult) == {
        "ok": bool,
        "error": str,
        "version": int,
        "tables": dict,
    }
