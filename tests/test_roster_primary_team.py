"""Primary team assignments and rejected roster changes through the CLI."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from ascend.db import init_db
from tests.test_cli import _capture, _capture_json
from tests.test_cli import isolated_home as isolated_home


@pytest.fixture
def db(isolated_home: Path) -> Iterator[sqlite3.Connection]:
    with closing(init_db(isolated_home / "ascend.db")) as conn:
        conn.executescript(
            """
            INSERT INTO teams (id, name) VALUES
                (3, 'Iris'), (7, 'Fern'), (9, 'Moss'), (11, 'Pine');
            INSERT INTO members (id, name, title, team_id, created_at, updated_at)
                VALUES (12, 'Sola', 'Engineer', 3,
                        '2025-01-02 03:04:05', '2025-01-02 03:04:05');
            INSERT INTO team_members (team_id, member_id, role) VALUES
                (9, 12, 'lead'), (11, 12, 'member');
            """
        )
        yield conn


def _memberships(db: sqlite3.Connection) -> list[dict[str, object]]:
    return [dict(row) for row in db.execute("SELECT * FROM team_members ORDER BY id")]


@pytest.mark.parametrize("team, expected_id", [("Fern", 7), ("3", 3)])
def test_add_stores_primary_team(
    db: sqlite3.Connection, team: str, expected_id: int
) -> None:
    before = _memberships(db)
    output = _capture(["roster", "add", "Niva", "--team", team])
    assert "Niva" in output
    assert "error" not in output.lower()
    rows = db.execute("SELECT team_id FROM members WHERE name = 'Niva'")
    assert [row["team_id"] for row in rows] == [expected_id]
    assert _memberships(db) == before


def test_show_after_add_by_mixed_case_team(db: sqlite3.Connection) -> None:
    before = _memberships(db)
    added = _capture_json(["roster", "add", "Oru", "--team", "fErN"])
    assert "error" not in added
    assert _memberships(db) == before
    shown = _capture_json(["roster", "show", "Oru"])
    assert shown["id"] == added["id"]
    assert shown["name"] == "Oru"
    assert shown["team_name"] == "Fern"
    assert shown["team_id"] == 7


@pytest.mark.parametrize("team", ["7", "fErN"])
def test_edit_primary_team_and_title(db: sqlite3.Connection, team: str) -> None:
    before = _memberships(db)
    _capture(["roster", "edit", "12", "--team", team, "--title", "Lead"])
    row = db.execute("SELECT team_id, title FROM members WHERE id = 12").fetchone()
    assert tuple(row) == (7, "Lead")
    assert _memberships(db) == before


def _roster_state(db: sqlite3.Connection) -> tuple[list[dict[str, object]], ...]:
    return (
        [dict(row) for row in db.execute("SELECT * FROM members ORDER BY id")],
        [dict(row) for row in db.execute("SELECT * FROM teams ORDER BY id")],
        _memberships(db),
    )


def _check_rejection(
    db: sqlite3.Connection, args: list[str], team: str, json_mode: bool
) -> None:
    before = _roster_state(db)
    if json_mode:
        result = _capture_json(args)
        assert isinstance(result, dict)
        assert isinstance(result.get("error"), str)
        message = result["error"]
    else:
        message = _capture(args)
        assert message.lower().startswith("error")
    assert "team" in message.lower()
    assert team in message
    assert "foreign key" not in message.lower()
    assert "sqlite" not in message.lower()
    assert "traceback" not in message.lower()
    assert _roster_state(db) == before


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
class TestMissingTeam:
    # "Missing" and "Unknown" can occur in generic errors. Briar must be echoed too.
    @pytest.mark.parametrize("team", ["Missing", "Briar"])
    def test_add_by_name(
        self, db: sqlite3.Connection, json_mode: bool, team: str
    ) -> None:
        args = ["roster", "add", "Tavi", "--team", team]
        _check_rejection(db, args, team, json_mode)

    def test_add_by_id(self, db: sqlite3.Connection, json_mode: bool) -> None:
        args = ["roster", "add", "Miri", "--team", "904"]
        _check_rejection(db, args, "904", json_mode)

    def test_edit_by_id_and_title(
        self, db: sqlite3.Connection, json_mode: bool
    ) -> None:
        args = ["roster", "edit", "12", "--team", "904", "--title", "Lead"]
        _check_rejection(db, args, "904", json_mode)

    @pytest.mark.parametrize("team", ["Unknown", "Briar"])
    def test_edit_by_name(
        self, db: sqlite3.Connection, json_mode: bool, team: str
    ) -> None:
        args = ["roster", "edit", "12", "--team", team]
        _check_rejection(db, args, team, json_mode)
