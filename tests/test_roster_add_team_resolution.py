"""Primary team resolution through both spellings of roster add."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.cli import main
from ascend.commands import roster
from ascend.db import init_db
from tests.test_cli import _capture, _capture_json, isolated_home as isolated_home


@pytest.fixture
def db(isolated_home: Path) -> Iterator[sqlite3.Connection]:
    with closing(init_db(isolated_home / "ascend.db")) as conn:
        conn.executemany(
            "INSERT INTO teams (id, name) VALUES (?, ?)",
            [(9, "Dune North"), (17, "Dune"), (28, "Mist Bay")],
        )
        conn.commit()
        yield conn


def _members(db: sqlite3.Connection) -> list[tuple[str, int | None]]:
    rows = db.execute("SELECT name, team_id FROM members")
    return [(row["name"], row["team_id"]) for row in rows]


@pytest.mark.parametrize("team", ["Dune", "17"])
def test_add_stores_primary_team(db: sqlite3.Connection, team: str) -> None:
    with patch.object(roster, "cmd_roster_add", wraps=roster.cmd_roster_add) as add:
        _capture(["roster", "add", "Nemi", "--team", team])
    add.assert_called_once()
    assert str(add.call_args.args[0].team) == "17"
    assert _members(db) == [("Nemi", 17)]


@pytest.mark.parametrize(
    "name, team, expected_id",
    [
        ("1.0", "1.0", 2),
        ("1E0", "1e0", 2),
        ("1", "1", 1),
        ("01", "01", 1),
        ("404", "404", 2),
        ("Reef", "1.0", 1),
    ],
)
def test_add_numeric_team_name_or_id(
    db: sqlite3.Connection, name: str, team: str, expected_id: int,
) -> None:
    db.executemany(
        "INSERT INTO teams (id, name) VALUES (?, ?)",
        [(1, "Cove"), (2, name)],
    )
    db.commit()

    result = main(["roster-add", "Nemi", "--team", team])
    assert result in (None, 0)
    assert _members(db) == [("Nemi", expected_id)]


def test_add_case_insensitive_team_json(
    db: sqlite3.Connection, capsys: pytest.CaptureFixture[str],
) -> None:
    result = main(["roster-add", "Veli", "--team", "mist bay", "--json"])
    assert result in (None, 0)
    added = json.loads(capsys.readouterr().out)
    assert "error" not in added
    assert added["name"] == "Veli"
    assert _members(db) == [("Veli", 28)]

    shown = _capture_json(["roster", "show", "Veli"])
    assert shown["id"] == added["id"]
    assert shown["team_name"] == "Mist Bay"


def test_add_exact_team_name_with_shared_prefix(db: sqlite3.Connection) -> None:
    _capture(["roster", "add", "Sela", "--team", "Dune North"])
    assert _members(db) == [("Sela", 9)]
    assert "Sela" in _capture(["roster", "list", "--team", "Dune North"])
    assert "Sela" not in _capture(["roster", "list", "--team", "Dune"])


def _rejected_add(
    db: sqlite3.Connection, capsys: pytest.CaptureFixture[str], *args: str,
) -> str:
    with patch.object(roster, "cmd_roster_add", wraps=roster.cmd_roster_add) as add:
        result = main(["roster", "add", *args])
    assert result == 1
    add.assert_not_called()
    assert _members(db) == []
    out, err = capsys.readouterr()
    return out + err


def test_add_unknown_team_name_json(
    db: sqlite3.Connection, capsys: pytest.CaptureFixture[str],
) -> None:
    output = _rejected_add(db, capsys, "Runi", "--team", "Lagoon", "--json")
    result = json.loads(output)
    assert isinstance(result, dict)
    assert isinstance(result.get("error"), str)
    assert "team" in result["error"].lower()
    assert "lagoon" in result["error"].lower()


def test_add_unknown_team_id_text(
    db: sqlite3.Connection, capsys: pytest.CaptureFixture[str],
) -> None:
    output = _rejected_add(db, capsys, "Tavi", "--team", "999").strip().lower()
    assert "team" in output and "999" in output
    errors = ("error", "unknown", "not found", "no such", "not exist", "invalid")
    assert any(text in output for text in errors)
    assert not output.startswith("{")
    assert "traceback" not in output
    assert "sqlite" not in output
    assert "foreign key" not in output
