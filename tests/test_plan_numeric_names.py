"""Numeric team names, member names and GitHub handles in planning commands."""

import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from ascend.db import init_db
from tests.test_planning import _capture_json, isolated_home as isolated_home


LARGE_NAME = "93000000000000000001"
LARGE_HANDLE = "94000000000000000001"


@pytest.fixture
def db(isolated_home: Path) -> Iterator[sqlite3.Connection]:
    with closing(init_db(isolated_home / "ascend.db")) as conn:
        conn.executemany(
            "INSERT INTO teams (id, name) VALUES (?, ?)",
            [(7, "62"), (8, "604"), (9, "0062"), (12, LARGE_NAME)],
        )
        conn.executemany(
            "INSERT INTO members (id, name, github) VALUES (?, ?, ?)",
            [
                (17, "Vori", "730"),
                (18, "Nemi", "0730"),
                (21, "805", LARGE_HANDLE),
                (22, LARGE_NAME, None),
                (23, "0805", None),
            ],
        )
        conn.commit()
        yield conn


@pytest.mark.parametrize("team, expected_id", [("604", 8), ("0062", 9), (LARGE_NAME, 12)])
def test_create_goal_by_numeric_team_name(
    db: sqlite3.Connection, team: str, expected_id: int,
) -> None:
    goal = _capture_json(["plan", "goal", "create", "Map", "--team", team])
    assert "error" not in goal
    assert goal["team_id"] == expected_id
    row, = db.execute("SELECT title, team_id FROM goals")
    assert tuple(row) == ("Map", expected_id)


@pytest.mark.parametrize(
    "member, expected_id",
    [
        ("730", 17),
        ("0730", 18),
        ("805", 21),
        ("0805", 23),
        (LARGE_NAME, 22),
        (LARGE_HANDLE, 21),
    ],
)
def test_create_goal_by_numeric_member_name_or_handle(
    db: sqlite3.Connection, member: str, expected_id: int,
) -> None:
    goal = _capture_json(["plan", "goal", "create", "Map", "--member", member])
    assert "error" not in goal
    assert goal["member_id"] == expected_id
    row, = db.execute("SELECT title, member_id FROM goals")
    assert tuple(row) == ("Map", expected_id)


@pytest.mark.parametrize("team, team_id", [("604", 604), ("0062", 62)])
def test_existing_team_id_precedes_numeric_name(
    db: sqlite3.Connection, team: str, team_id: int,
) -> None:
    db.execute("INSERT INTO teams (id, name) VALUES (?, 'Cove')", (team_id,))
    db.commit()

    goal = _capture_json(["plan", "goal", "create", "Map", "--team", team])
    assert goal["team_id"] == team_id
    row, = db.execute("SELECT team_id FROM goals")
    assert row["team_id"] == team_id


@pytest.mark.parametrize("member, member_id", [("730", 730), ("0730", 730), ("805", 805)])
def test_existing_member_id_precedes_numeric_name_or_handle(
    db: sqlite3.Connection, member: str, member_id: int,
) -> None:
    db.execute("INSERT INTO members (id, name) VALUES (?, 'Sela')", (member_id,))
    db.commit()

    goal = _capture_json(["plan", "goal", "create", "Map", "--member", member])
    assert goal["member_id"] == member_id
    row, = db.execute("SELECT member_id FROM goals")
    assert row["member_id"] == member_id


def test_list_goals_by_numeric_handle(db: sqlite3.Connection) -> None:
    db.executemany(
        "INSERT INTO goals (member_id, cycle, type, title) VALUES (?, '2030-Q1', 'objective', ?)",
        [(17, "Map"), (18, "Draft"), (17, "Review")],
    )
    db.commit()

    goals = _capture_json(["plan", "goal", "list", "--member", "730", "--cycle", "2030-Q1"])
    assert isinstance(goals, list)
    assert sorted((g["member_id"], g["title"]) for g in goals) == [(17, "Map"), (17, "Review")]


def test_create_pip_by_numeric_member_name(db: sqlite3.Connection) -> None:
    pip = _capture_json(["plan", "pip", "create", "805", "--criteria", "Review changes"])
    assert "error" not in pip
    assert pip["member_id"] == 21
    criterion, = db.execute("SELECT member_id, type, title FROM goals")
    assert tuple(criterion) == (21, "pip_criterion", "Review changes")
    flag, = db.execute("SELECT member_id, flag FROM member_flags")
    assert tuple(flag) == (21, "pip")


@pytest.mark.parametrize("member", ["805", "730"], ids=["duplicate-names", "name-and-handle"])
def test_ambiguous_numeric_member_does_not_create_pip(
    db: sqlite3.Connection, member: str,
) -> None:
    db.execute("INSERT INTO members (name) VALUES (?)", (member,))
    db.commit()

    result = _capture_json(["plan", "pip", "create", member, "--criteria", "Review changes"])
    assert result["error"] == f"member '{member}' not found"
    assert db.execute("SELECT * FROM goals").fetchall() == []
    assert db.execute("SELECT * FROM member_flags").fetchall() == []


def test_create_pip_prefers_id_over_ambiguous_numeric_matches(db: sqlite3.Connection) -> None:
    db.executemany(
        "INSERT INTO members (id, name) VALUES (?, ?)",
        [(24, "730"), (730, "Sela")],
    )
    db.commit()

    pip = _capture_json(["plan", "pip", "create", "730", "--criteria", "Review changes"])
    assert "error" not in pip
    assert pip["member_id"] == 730
    criterion, = db.execute("SELECT member_id, type, title FROM goals")
    assert tuple(criterion) == (730, "pip_criterion", "Review changes")
    flag, = db.execute("SELECT member_id, flag FROM member_flags")
    assert tuple(flag) == (730, "pip")


def test_show_pip_by_zero_padded_handle(db: sqlite3.Connection) -> None:
    pip = _capture_json(["plan", "pip", "show", "0730"])
    assert "error" not in pip
    assert pip["member_id"] == 18


def test_career_by_numeric_handle(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    summarizer = SimpleNamespace(get_client=lambda config: None)
    monkeypatch.setitem(sys.modules, "ascend.summarizer", summarizer)
    career = _capture_json(["plan", "career", "730"])
    assert "member" in career
    assert career["member"] == "Vori"


@pytest.mark.parametrize("team", ["60", "062", "93000000000000000002"])
def test_unknown_numeric_team_does_not_create_goal(db: sqlite3.Connection, team: str) -> None:
    result = _capture_json(["plan", "goal", "create", "Map", "--team", team])
    assert result["error"] == f"team '{team}' not found"
    assert db.execute("SELECT * FROM goals").fetchall() == []


@pytest.mark.parametrize("member", ["73", "80", "00730", "93000000000000000002"])
def test_unknown_numeric_member_does_not_create_goal(db: sqlite3.Connection, member: str) -> None:
    result = _capture_json(["plan", "goal", "create", "Map", "--member", member])
    assert result["error"] == f"member '{member}' not found"
    assert db.execute("SELECT * FROM goals").fetchall() == []
