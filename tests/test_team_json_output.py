"""Team rejections and clipboard output through the JSON CLI."""

import json

import pytest

from tests import test_team


db = test_team.db


@pytest.fixture(autouse=True)
def clipboard(monkeypatch):
    copied = []

    def copy(text):
        copied.append(json.loads(text))
        return True

    monkeypatch.setattr("ascend.output.copy_to_clipboard", copy)
    return copied


@pytest.fixture
def pond(db):
    db.executescript(
        """
        INSERT INTO teams (id, name) VALUES (11, 'Pond');
        INSERT INTO members (id, name) VALUES (24, 'fern');
        INSERT INTO team_members (team_id, member_id, role) VALUES (11, 24, 'lead');
        """
    )
    return db


def _team_state(db):
    return (
        db.execute("SELECT * FROM teams ORDER BY id").fetchall(),
        db.execute("SELECT * FROM team_members ORDER BY id").fetchall(),
    )


def _error(db, args, text):
    before = _team_state(db)
    result = json.loads(test_team._team(*args, "--json"))
    assert isinstance(result, dict)
    assert isinstance(result.get("error"), str)
    assert _team_state(db) == before
    assert test_team._team(*args).strip() == text
    return result["error"].lower()


def test_create_duplicate_team_json(pond):
    error = _error(
        pond, ["create", "pOND"], "Error: team 'pOND' already exists (id=11)"
    )
    assert "pond" in error
    assert "already exists" in error


def test_create_missing_lead_json(pond):
    error = _error(
        pond,
        ["create", "Ridge", "--lead", "missingfern"],
        "Error: member 'missingfern' not found",
    )
    assert "missingfern" in error
    assert "not found" in error


def test_create_missing_parent_json(pond):
    error = _error(
        pond,
        ["create", "Grove", "--parent", "missingpond"],
        "Error: parent team 'missingpond' not found",
    )
    assert "missingpond" in error
    assert "not found" in error


def test_add_missing_team_json(pond):
    error = _error(
        pond, ["add", "missingridge", "fern"], "Error: team 'missingridge' not found"
    )
    assert "missingridge" in error
    assert "not found" in error


def test_add_missing_member_json(pond):
    error = _error(
        pond, ["add", "Pond", "missingmoss"], "Error: member 'missingmoss' not found"
    )
    assert "missingmoss" in error
    assert "not found" in error


def test_add_duplicate_membership_json(pond):
    error = _error(pond, ["add", "Pond", "fern"], "fern is already in Pond")
    assert "fern" in error and "pond" in error
    assert "already" in error


def test_show_missing_team_json(pond):
    error = _error(
        pond, ["show", "missingridge"], "Error: team 'missingridge' not found"
    )
    assert "missingridge" in error
    assert "not found" in error


def test_show_json_copies_only_on_request(pond, clipboard):
    pond.execute("INSERT INTO teams (id, name, parent_id) VALUES (12, 'Grove', 11)")
    pond.commit()

    original = json.loads(test_team._team("show", "Pond", "--json"))
    assert clipboard == []

    shown = json.loads(test_team._team("show", "Pond", "--json", "--copy"))
    assert shown == original
    assert shown["name"] == "Pond"
    assert [(m["id"], m["name"]) for m in shown["members"]] == [(24, "fern")]
    assert [(c["id"], c["name"]) for c in shown["children"]] == [(12, "Grove")]
    assert clipboard == [shown]
