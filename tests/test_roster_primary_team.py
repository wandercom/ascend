"""Primary team assignments and rejected roster changes through the CLI."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path

import pytest

from ascend.cli import main
from ascend.commands import roster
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
            CREATE TABLE roster_writes (target TEXT NOT NULL);
            """
        )
        # Count writes in the same transaction, including timestamp-only changes
        # and row replacements, without reading the clock in any snapshot.
        for table in ("members", "teams", "team_members"):
            for event in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(
                    f"""CREATE TRIGGER record_{table}_{event} AFTER {event} ON {table}
                        BEGIN
                            INSERT INTO roster_writes VALUES ('{table}');
                        END"""
                )
        yield conn


_TableState = tuple[list[dict[str, object]], int]


def _table_state(db: sqlite3.Connection, table: str, columns: str) -> _TableState:
    rows = db.execute(f"SELECT {columns} FROM {table} ORDER BY id")
    writes = db.execute("SELECT COUNT(*) FROM roster_writes WHERE target = ?", (table,))
    return [dict(row) for row in rows], writes.fetchone()[0]


def _memberships(db: sqlite3.Connection) -> _TableState:
    return _table_state(db, "team_members", "id, team_id, member_id, role")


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


@pytest.mark.parametrize("team", ["+3", "3", "003", " 3 ", "3.0", "3e0"])
def test_add_prefers_existing_id_to_numeric_name(
    db: sqlite3.Connection, team: str
) -> None:
    _capture_json(["team", "create", team])
    added = _capture_json(["roster", "add", "Niva", f"--team={team}"])
    row = db.execute("SELECT team_id FROM members WHERE id = ?", (added["id"],))
    assert row.fetchone()["team_id"] == 3


def test_edit_preserves_signed_team_name(db: sqlite3.Connection) -> None:
    named = _capture_json(["team", "create", "+3"])
    _capture(["roster", "edit", "12", "--team=+3"])
    assert _capture_json(["roster", "show", "12"])["team_id"] == named["id"]


@pytest.mark.parametrize(
    "team, expected_id",
    [
        ("0", 0),
        ("0e99999999999999999999", 0),
        ("-3", -3),
        ("٣", 3),
        ("0" * 5000 + "3", 3),
        ("9223372036854775807", 9223372036854775807),
    ],
    ids=["zero", "zero-large-exponent", "negative", "unicode", "padded", "max"],
)
def test_numeric_ids_round_trip(
    db: sqlite3.Connection, team: str, expected_id: int
) -> None:
    db.executescript(
        """INSERT INTO teams (id, name) VALUES
           (0, 'Ash'), (-3, 'Oak'), (9223372036854775807, 'Elm');"""
    )
    _capture(["roster", "add", "Niva", f"--team={team}"])
    shown = _capture_json(["roster", "show", "Niva"])
    assert shown["team_id"] == expected_id
    assert shown["team_name"] == db.execute(
        "SELECT name FROM teams WHERE id = ?", (expected_id,)
    ).fetchone()["name"]


def _roster_state(db: sqlite3.Connection) -> tuple[_TableState, ...]:
    return (
        _table_state(
            db,
            "members",
            "id, name, email, personal_email, github, slack, phone, title, team_id, status",
        ),
        _table_state(db, "teams", "id, name, parent_id, lead_id, description"),
        _memberships(db),
    )


@pytest.mark.parametrize(
    "table, field",
    [
        ("team_members", "joined_at"),
        ("teams", "created_at"),
        ("teams", "updated_at"),
        ("members", "created_at"),
        ("members", "updated_at"),
    ],
)
def test_roster_snapshot_is_independent_of_the_clock(
    db: sqlite3.Connection, table: str, field: str
) -> None:
    # Compare two independent runs of the same setup with different clock values.
    update = f"UPDATE {table} SET {field} = ?"
    before = _roster_state(db)
    db.execute(update, ("2025-01-02 03:04:05",))
    first = _roster_state(db)
    assert first != before
    db.rollback()
    assert _roster_state(db) == before
    db.execute(update, ("2025-02-03 04:05:06",))
    assert _roster_state(db) == first


@pytest.mark.parametrize(
    "update",
    [
        "UPDATE team_members SET role = ? WHERE team_id = 9",
        "UPDATE teams SET name = ? WHERE id = 7",
        "UPDATE members SET title = ? WHERE id = 12",
    ],
)
def test_roster_snapshot_distinguishes_roster_values(
    db: sqlite3.Connection, update: str
) -> None:
    db.execute(update, ("Ivy",))
    first = _roster_state(db)
    db.rollback()
    db.execute(update, ("Reed",))
    assert _roster_state(db) != first


def _check_rejection(
    db: sqlite3.Connection, args: list[str], team: str, json_mode: bool
) -> str:
    before = _roster_state(db)
    output = StringIO()
    with redirect_stdout(output), pytest.raises(SystemExit) as exc:
        main([*args, "--json"] if json_mode else args)
    assert exc.value.code == 1
    if json_mode:
        result = json.loads(output.getvalue())
        assert isinstance(result, dict)
        assert isinstance(result.get("error"), str)
        message = result["error"]
    else:
        message = output.getvalue()
        assert message.lower().startswith("error")
    assert "team" in message.lower()
    assert team in message
    assert "foreign key" not in message.lower()
    assert "sqlite" not in message.lower()
    assert "traceback" not in message.lower()
    assert _roster_state(db) == before
    return message


@pytest.mark.parametrize(
    "team", ["1e-99999999999999999999", "3.00000000000000001", "9223372036854775808"]
)
def test_numeric_input_cannot_round_to_another_team(
    db: sqlite3.Connection, team: str
) -> None:
    db.execute("INSERT INTO teams (id, name) VALUES (0, 'Ash')")
    db.commit()
    args = ["roster", "add", "Tavi", "--team", team]
    _check_rejection(db, args, team, json_mode=True)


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


@pytest.mark.parametrize(
    "team, json_mode",
    [("Straẞe", True), ("Straẞe", False), ("strasse", True), ("straße", True)],
)
@pytest.mark.parametrize("command", [["add", "Niva"], ["edit", "12"]])
def test_ambiguous_team_requires_id(
    db: sqlite3.Connection, command: list[str], team: str, json_mode: bool
) -> None:
    _capture_json(["team", "create", "STRASSE"])
    _capture_json(["team", "create", "Straße"])
    args = ["roster", *command, "--team", team, "--title", "Lead"]
    error = _check_rejection(db, args, team, json_mode)
    assert "ambiguous" in error.lower()
    assert "team id" in error.lower()


def test_unique_unicode_name_and_explicit_id(db: sqlite3.Connection) -> None:
    first = _capture_json(["team", "create", "STRASSE"])
    _capture(["roster", "edit", "12", "--team", "Straẞe"])
    assert _capture_json(["roster", "show", "12"])["team_id"] == first["id"]
    second = _capture_json(["team", "create", "Straße"])
    _capture(["roster", "edit", "12", "--team", str(second["id"])])
    assert _capture_json(["roster", "show", "12"])["team_id"] == second["id"]


@pytest.fixture
def command_conn(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> Iterator[sqlite3.Connection]:
    db.execute("PRAGMA busy_timeout = 0")
    with closing(roster._get_conn()) as conn:
        conn.execute("PRAGMA busy_timeout = 0")
        monkeypatch.setattr(roster, "_get_conn", lambda: conn)
        yield conn


@pytest.mark.usefixtures("command_conn")
@pytest.mark.parametrize("command", [["add", "Tavi"], ["edit", "12"]])
def test_unknown_team_with_another_writer(
    db: sqlite3.Connection, command: list[str]
) -> None:
    db.execute("BEGIN IMMEDIATE")
    args = ["roster", *command, "--team", "Unknown", "--title", "Lead"]
    _check_rejection(db, args, "Unknown", json_mode=True)


@pytest.mark.usefixtures("command_conn")
@pytest.mark.parametrize(
    "command, error",
    [
        (["add", "Niva", "--github", "sola"], "already exists"),
        (["edit", "404"], "member '404' not found"),
    ],
)
def test_member_errors_do_not_need_a_write_lock(
    db: sqlite3.Connection, command: list[str], error: str
) -> None:
    db.execute("UPDATE members SET github = 'sola' WHERE id = 12")
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    before = _roster_state(db)
    assert error in _capture(["roster", *command, "--team", "Fern"])
    assert _roster_state(db) == before


@pytest.mark.parametrize("command", [["add", "Niva"], ["edit", "12"]])
def test_team_is_rechecked_after_another_writer_renames_it(
    db: sqlite3.Connection, command_conn: sqlite3.Connection, command: list[str]
) -> None:
    db.execute("UPDATE teams SET name = 'Elm' WHERE id = 7")

    # The first read sees Fern. Commit the rename just as the command takes the lock.
    def finish_rename(sql: str) -> None:
        if sql.startswith("BEGIN"):
            db.commit()

    command_conn.set_trace_callback(finish_rename)
    args = ["roster", *command, "--team", "Fern", "--title", "Lead"]
    _check_rejection(db, args, "Fern", json_mode=False)
    assert not db.in_transaction
    db.execute("BEGIN IMMEDIATE")
