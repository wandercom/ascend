"""Check schema upgrades and the published database contracts independently."""

import json
import re
import runpy
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ascend.db import SCHEMA_VERSION, check_db, init_db

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
DB_CONTRACTS = [
    "src_ascend_db",
    "contracts_src_ascend_db_interface",
    "contracts_contracts_src_ascend_db_interface_interface",
]
TABLES = {
    "schema_version",
    "teams",
    "members",
    "member_flags",
    "team_members",
    "meetings",
    "meetings_fts",
    "meeting_items",
    "goals",
    "performance_snapshots",
    "sync_watermarks",
    "coaching_entries",
    "schedules",
    "flags",
    "investigations",
    "consequential_actions",
}


@pytest.fixture
def tmp_db(tmp_path):
    return tmp_path / "test.db"


def test_new_database_version(tmp_db):
    init_db(tmp_db).close()
    with closing(sqlite3.connect(tmp_db)) as conn:
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
        assert row[0] == SCHEMA_VERSION
    result = check_db(tmp_db)
    assert result["ok"] is True
    assert result["version"] == SCHEMA_VERSION


def test_init_db_twice_preserves_schema_and_history(tmp_db):
    versions = "SELECT * FROM schema_version ORDER BY rowid"
    objects = "SELECT * FROM sqlite_master ORDER BY name"
    with closing(init_db(tmp_db)) as conn:
        history = conn.execute(versions).fetchall()
        schema = conn.execute(objects).fetchall()
    with closing(init_db(tmp_db)) as conn:
        assert conn.execute(versions).fetchall() == history
        assert conn.execute(objects).fetchall() == schema


@pytest.fixture
def upgraded_db(tmp_db):
    with closing(sqlite3.connect(tmp_db)) as conn:
        conn.execute("CREATE TABLE schema_version (version INTEGER)")
        conn.execute("INSERT INTO schema_version (version) VALUES (1)")
        conn.commit()
    init_db(tmp_db).close()
    # Opening through the application can run another migration.
    with closing(sqlite3.connect(tmp_db)) as conn:
        yield conn


def test_upgrade_reaches_current_version(upgraded_db):
    row = upgraded_db.execute("SELECT MAX(version) FROM schema_version").fetchone()
    assert row[0] == SCHEMA_VERSION


def test_upgrade_keeps_original_version(upgraded_db):
    assert upgraded_db.execute("SELECT 1 FROM schema_version WHERE version = 1").fetchone()


def test_upgrade_creates_current_tables(upgraded_db):
    rows = upgraded_db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    assert TABLES <= {row[0] for row in rows}


def test_check_db_reports_maximum_after_upgrade(upgraded_db, tmp_db):
    assert check_db(tmp_db)["version"] == SCHEMA_VERSION


@pytest.mark.parametrize("component", DB_CONTRACTS)
@pytest.mark.parametrize("filename", ["interface.json", "interface.py"])
def test_contract_schema_version(component, filename):
    path = CONTRACTS / component / filename
    text = path.read_text()
    if path.suffix == ".json":
        contract = json.loads(text)
        declarations = re.findall(
            r"SCHEMA_VERSION\s*(?:constant is|=)\s*(\d+)",
            "\n".join(contract["invariants"]),
        )
        assert declarations
        for version in declarations:
            assert int(version) == SCHEMA_VERSION
    else:
        assert runpy.run_path(str(path))["SCHEMA_VERSION"] == SCHEMA_VERSION

    # Descriptions and postconditions can drift independently of the constant.
    for version in re.findall(
        r"(?:SCHEMA_VERSION\s*(?:constant is|=|\()|schema to version)\s*(\d+)", text
    ):
        assert int(version) == SCHEMA_VERSION


@pytest.mark.parametrize("component", DB_CONTRACTS[1:])
@pytest.mark.parametrize("filename", ["interface.json", "interface.py"])
def test_contract_schema_table_list(component, filename):
    text = (CONTRACTS / component / filename).read_text()
    schema_lines = [line for line in text.splitlines() if "check_db expects" not in line]
    names = set(re.findall(r"\w+", " ".join(schema_lines)))
    assert TABLES <= names
