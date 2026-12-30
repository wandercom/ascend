"""Team command output and persisted memberships."""

import json
from contextlib import closing, redirect_stdout
from io import StringIO

import pytest

from ascend.cli import main
from ascend.commands import team
from ascend.db import init_db


def _team(*args):
    output = StringIO()
    with redirect_stdout(output):
        main(["team", *args])
    return output.getvalue()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "teams.db"
    monkeypatch.setattr(team, "DB_PATH", path)
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path / "history")
    with closing(init_db(path)) as conn:
        conn.execute("INSERT INTO teams (id, name) VALUES (10, 'North')")
        conn.executemany(
            "INSERT INTO members (id, name) VALUES (?, ?)",
            [(21, "unit1"), (22, "unit2"), (23, "unit3")],
        )
        conn.commit()
        yield conn


@pytest.mark.parametrize(
    "args, message",
    [
        pytest.param(["nORTH"], "already exists", id="case"),
        pytest.param(["South", "--lead", "missing"], "not found", id="lead"),
        pytest.param(["South", "--parent", "missing"], "not found", id="parent"),
    ],
)
def test_create_rejected(db, args, message):
    output = _team("create", *args)
    rows = db.execute("SELECT id, name FROM teams")
    assert [tuple(row) for row in rows] == [(10, "North")]
    assert message in output.lower()
    assert args[-1] in output


def test_create_reports_stored_id(db):
    created = json.loads(_team("create", "South", "--json"))
    stored = db.execute("SELECT id FROM teams WHERE name = 'South'").fetchone()
    assert created["id"] == stored["id"]
    assert created["name"] == "South"


def test_add_by_id(db):
    _team("add", "10", "22")
    rows = db.execute("SELECT team_id, member_id FROM team_members")
    assert [tuple(row) for row in rows] == [(10, 22)]


def test_default_role(db):
    added = json.loads(_team("add", "North", "unit2", "--json"))
    stored = db.execute(
        "SELECT role FROM team_members WHERE team_id = 10 AND member_id = 22"
    ).fetchone()
    assert stored["role"] == "member"
    assert added["role"] == "member"


def test_duplicate_membership(db):
    _team("add", "North", "22")
    output = _team("add", "North", "22")
    assert "already" in output.lower()
    assert "unit2" in output and "North" in output
    rows = db.execute("SELECT team_id, member_id, role FROM team_members")
    assert [tuple(row) for row in rows] == [(10, 22, "member")]


@pytest.fixture
def teams(db):
    db.executescript(
        """
        INSERT INTO teams (id, name, parent_id) VALUES
            (11, 'South', NULL), (12, 'East', 10);
        INSERT INTO team_members (team_id, member_id) VALUES
            (10, 22), (10, 21), (11, 23);
        """
    )


def test_list_counts_per_team(teams):
    listed = json.loads(_team("list", "--json"))
    assert [(t["name"], t["member_count"]) for t in listed] == [
        ("East", 0),
        ("North", 2),
        ("South", 1),
    ]


def test_show_members(teams):
    for name, expected in [
        ("North", [(21, "unit1"), (22, "unit2")]),
        ("South", [(23, "unit3")]),
        ("East", []),
    ]:
        shown = json.loads(_team("show", name, "--json"))
        assert [(m["id"], m["name"]) for m in shown["members"]] == expected


def test_show_children(teams):
    for name, expected in [("North", [(12, "East")]), ("South", []), ("East", [])]:
        shown = json.loads(_team("show", name, "--json"))
        assert [(c["id"], c["name"]) for c in shown["children"]] == expected
