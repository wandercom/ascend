"""Team views combine primary and explicit memberships without changing either."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from ascend.db import init_db
from tests.test_cli import _capture, _capture_json, isolated_home as isolated_home


@pytest.fixture
def db(isolated_home: Path) -> Iterator[sqlite3.Connection]:
    with closing(init_db(isolated_home / "ascend.db")) as conn:
        conn.executemany(
            "INSERT INTO teams (id, name) VALUES (?, ?)",
            [(10, "Reed"), (11, "Pine")],
        )
        conn.commit()
        yield conn


@pytest.fixture
def nilo(db: sqlite3.Connection) -> int:
    added = _capture_json(["roster", "add", "Nilo", "--team", "Reed"])
    row = db.execute(
        "SELECT team_id FROM members WHERE id = ?", (added["id"],)
    ).fetchone()
    assert row["team_id"] == 10
    assert db.execute("SELECT * FROM team_members").fetchall() == []
    return added["id"]


def _counts() -> list[tuple[str, int]]:
    listed = _capture_json(["team", "list"])
    return [(t["name"], t["member_count"]) for t in listed]


def _members(team: str) -> list[tuple[int, str, str]]:
    shown = _capture_json(["team", "show", team])
    return [(m["id"], m["name"], m["role"]) for m in shown["members"]]


def _table(text: str) -> list[dict[str, str]]:
    header, _, *rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in text.splitlines() if line.startswith("|")
    ]
    return [dict(zip(header, row, strict=True)) for row in rows]


def _text_counts() -> list[tuple[str, str]]:
    rows = _table(_capture(["team", "list"]))
    return [(r["Name"], r["Members"]) for r in rows]


def test_list_counts_primary_member(nilo: int) -> None:
    assert _counts() == [("Pine", 0), ("Reed", 1)]


def test_show_primary_member_id_and_role(nilo: int) -> None:
    assert _members("Reed") == [(nilo, "Nilo", "member")]


@pytest.fixture
def reed_with_lead(nilo: int) -> tuple[int, int]:
    pava = _capture_json(["roster", "add", "Pava", "--team", "Reed"])
    _capture(["team", "add", "Reed", "Nilo", "--role", "lead"])
    return nilo, pava["id"]


def test_list_counts_overlap_once(reed_with_lead: tuple[int, int]) -> None:
    assert _counts() == [("Pine", 0), ("Reed", 2)]


def test_list_text_counts_overlap_once(reed_with_lead: tuple[int, int]) -> None:
    assert _text_counts() == [("Pine", "0"), ("Reed", "2")]


def test_show_preserves_explicit_role(reed_with_lead: tuple[int, int]) -> None:
    nilo, pava = reed_with_lead
    assert _members("Reed") == [(nilo, "Nilo", "lead"), (pava, "Pava", "member")]


def test_show_text_preserves_explicit_role(reed_with_lead: tuple[int, int]) -> None:
    shown = _capture(["team", "show", "Reed"])
    assert "**Members:** 2" in shown.splitlines()
    assert [(r["Name"], r["Role"]) for r in _table(shown)] == [
        ("Nilo", "lead"),
        ("Pava", "member"),
    ]


def test_same_name_different_member_ids(nilo: int) -> None:
    other = _capture_json(["roster", "add", "Nilo", "--team", "Reed"])
    assert other["id"] != nilo
    _capture(["team", "add", "Reed", str(nilo)])
    assert sorted(_members("Reed")) == [
        (nilo, "Nilo", "member"),
        (other["id"], "Nilo", "member"),
    ]
    assert _counts() == [("Pine", 0), ("Reed", 2)]


def test_list_counts_primary_and_additional_teams(db: sqlite3.Connection) -> None:
    _capture(["roster", "add", "Pava", "--team", "Reed"])
    _capture(["team", "add", "Pine", "Pava"])
    assert _counts() == [("Pine", 1), ("Reed", 1)]


def test_explicit_role_applies_only_to_its_team(nilo: int) -> None:
    pava = _capture_json(["roster", "add", "Pava", "--team", "Pine"])
    _capture(["team", "add", "Reed", "Pava", "--role", "lead"])
    assert _members("Reed") == [(nilo, "Nilo", "member"), (pava["id"], "Pava", "lead")]
    assert _members("Pine") == [(pava["id"], "Pava", "member")]
    assert _counts() == [("Pine", 1), ("Reed", 2)]


def _move_nilo(db: sqlite3.Connection, nilo: int) -> None:
    # Read both views before the edit to expose stale results on the next read.
    for args in (["list"], ["show", "Reed"], ["show", "Pine"]):
        _capture(["team", *args])
        _capture_json(["team", *args])
    _capture(["roster", "edit", "Nilo", "--team", "Pine"])
    row = db.execute("SELECT team_id FROM members WHERE id = ?", (nilo,)).fetchone()
    assert row["team_id"] == 11
    assert db.execute("SELECT * FROM team_members").fetchall() == []


def test_list_json_after_move(db: sqlite3.Connection, nilo: int) -> None:
    _move_nilo(db, nilo)
    assert _counts() == [("Pine", 1), ("Reed", 0)]


def test_show_json_after_move(db: sqlite3.Connection, nilo: int) -> None:
    _move_nilo(db, nilo)
    assert _members("Reed") == []
    assert _members("Pine") == [(nilo, "Nilo", "member")]


def test_list_text_after_move(db: sqlite3.Connection, nilo: int) -> None:
    _move_nilo(db, nilo)
    assert _text_counts() == [("Pine", "1"), ("Reed", "0")]


def test_show_text_after_move(db: sqlite3.Connection, nilo: int) -> None:
    _move_nilo(db, nilo)
    reed = _capture(["team", "show", "Reed"])
    pine = _capture(["team", "show", "Pine"])
    assert "**Members:** 0" in reed.splitlines()
    assert "Nilo" not in reed
    assert "**Members:** 1" in pine.splitlines()
    assert [(r["Name"], r["Role"]) for r in _table(pine)] == [("Nilo", "member")]


def _membership_state(
    db: sqlite3.Connection,
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    return (
        db.execute("SELECT id, team_id FROM members ORDER BY id").fetchall(),
        db.execute("SELECT * FROM team_members ORDER BY id").fetchall(),
    )


@pytest.mark.parametrize("args", [["list"], ["show", "Reed"]], ids=["list", "show"])
@pytest.mark.parametrize("options", [(), ("--json",)], ids=["text", "json"])
def test_views_leave_memberships_unchanged(
    db: sqlite3.Connection, reed_with_lead: tuple[int, int],
    args: list[str], options: tuple[str, ...],
) -> None:
    _capture(["roster", "add", "Tavi", "--team", "Pine"])
    _capture(["team", "add", "Reed", "Tavi"])
    before = _membership_state(db)
    command = ["team", *args, *options]
    output = _capture(command)
    assert _membership_state(db) == before

    # Closing a connection can hide an uncommitted write from the row comparison.
    db.executescript(
        """
        CREATE TRIGGER reject_membership_insert BEFORE INSERT ON team_members
        BEGIN
            SELECT RAISE(ABORT, 'team view inserted a membership');
        END;
        CREATE TRIGGER reject_primary_update BEFORE UPDATE OF team_id ON members
        BEGIN
            SELECT RAISE(ABORT, 'team view rewrote a primary assignment');
        END;
        """
    )
    assert _capture(command) == output
    assert _membership_state(db) == before
