"""Check the database interface against its published contract."""

import inspect
import sqlite3
from pathlib import Path
from typing import get_type_hints

import pytest

from contracts.src_ascend_db import interface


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
    assert get_type_hints(interface.HealthCheckResult) == {
        "ok": bool,
        "error": str,
        "version": int,
        "tables": dict,
    }
