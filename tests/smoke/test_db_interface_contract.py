"""Check the published database interface against its contract."""

import inspect
import sqlite3
from pathlib import Path
from typing import get_type_hints

import pytest

from ascend import db
from contracts.contracts_src_ascend_db_interface import interface


def test_schema_exports():
    assert interface._SCHEMA_SQL == db._SCHEMA_SQL
    postcondition = f"Schema is at SCHEMA_VERSION ({interface.SCHEMA_VERSION})"
    assert postcondition in (interface.init_db.__doc__ or "")


@pytest.mark.parametrize(
    ("function", "return_type"),
    [
        (interface.get_connection, sqlite3.Connection),
        (interface.init_db, sqlite3.Connection),
        (interface.check_db, interface.HealthCheckResult),
    ],
)
def test_db_signature(function, return_type):
    parameters = inspect.signature(function).parameters
    assert list(parameters) == ["db_path"]
    assert parameters["db_path"].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert parameters["db_path"].default is inspect.Parameter.empty

    hints = get_type_hints(function)
    assert hints["db_path"] is Path
    assert hints["return"] is return_type


def test_health_check_result():
    result = interface.HealthCheckResult
    assert get_type_hints(result) == {
        "ok": bool,
        "error": str,
        "version": int,
        "tables": dict,
    }
    assert not hasattr(result, "ok")
    assert result.error is None
    assert result.version is None
    assert result.tables is None
