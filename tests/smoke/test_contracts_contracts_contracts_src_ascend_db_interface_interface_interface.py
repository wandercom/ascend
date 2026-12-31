"""Check the published database interface without calling its stubs."""

import inspect
import sqlite3
from pathlib import Path
from typing import get_type_hints

import pytest

from ascend import db
from contracts.contracts_contracts_src_ascend_db_interface_interface import interface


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
