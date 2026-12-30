"""Seeded CLI sequences against independent connections to one goal store."""

import json
import random
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

import pytest

from ascend.cli import main
from ascend.commands import plan
from ascend.db import init_db


def _command(*args):
    output = StringIO()
    with redirect_stdout(output):
        try:
            sys.exit(main(["plan", "goal", *args, "--json"]))
        except SystemExit as exc:
            code = exc.code if exc.code is not None else 0
    return code, json.loads(output.getvalue())


def _rows(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM goals ORDER BY id")]


def _snapshot(path, expected):
    with closing(sqlite3.connect(path, timeout=0)) as conn:
        conn.row_factory = sqlite3.Row
        row, = _rows(conn)
        # Only the database clock is outside the model.
        assert row == {**expected, "updated_at": row["updated_at"]}
        return row


def _check_store(path, expected):
    with closing(sqlite3.connect(path, timeout=0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        assert [r[0] for r in conn.execute("PRAGMA integrity_check")] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert _rows(conn) == [expected]
        conn.execute("DELETE FROM goals WHERE id = 1")
        assert _rows(conn) == []
        conn.rollback()
        assert _rows(conn) == [expected]

    assert _command("list", "--cycle", "2030-Q1", "--status", "all") == (
        0, [{**expected, "member_name": None}]
    )


def _race(path, expected, action):
    """Run the second CLI synchronously inside the first commit's return path."""
    if action == "race_value":
        args, changes = ("--value", "3"), {"current_value": 3}
    else:
        args, changes = ("--status", "completed"), {"status": "completed"}

    replies = []
    with closing(plan._get_conn()) as first:
        wrapped = Mock(wraps=first)

        def commit():
            first.commit()
            own = _snapshot(path, {**expected, "current_value": 2})
            second = _command("update", "1", *args)
            final = _snapshot(path, {**own, **changes})
            replies.append((own, second, final))

        wrapped.commit.side_effect = commit
        # Each connection is used once. No scheduler waits or sleeps, and
        # SQLite fails immediately if either writer still holds the lock.
        with closing(plan._get_conn()) as second_conn:
            second_conn.execute("PRAGMA busy_timeout=0")
            with patch.object(plan, "_get_conn", side_effect=[wrapped, second_conn]):
                reply = _command("update", "1", "--value", "2")

    (own, second, final), = replies
    return final, [(reply, (0, own)), (second, (0, final))]


@pytest.fixture
def goal_store(tmp_path, monkeypatch):
    path = tmp_path / "goals.db"
    monkeypatch.setattr(plan, "DB_PATH", path)
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path / "history")
    with closing(init_db(path)) as conn:
        conn.execute(
            "INSERT INTO goals (id, cycle, type, title, status) "
            "VALUES (1, '2030-Q1', 'objective', 'Sample goal', 'active')"
        )
        conn.commit()
        expected, = _rows(conn)
    return path, expected


def test_update_missing_goal(goal_store):
    path, expected = goal_store
    code, error = _command("update", "999", "--value", "2")
    assert error == {"error": "goal #999 not found"}
    assert code != 0
    _check_store(path, expected)


@pytest.mark.parametrize("action", ["race_value", "race_status"])
def test_update_reply_before_second_write(goal_store, action):
    path, expected = goal_store
    final, checks = _race(path, expected, action)
    for actual, wanted in checks:
        assert actual == wanted
    _check_store(path, final)


def test_update_without_second_writer(goal_store):
    path, expected = goal_store
    reply = _command("update", "1", "--value", "2")
    updated = _snapshot(path, {**expected, "current_value": 2})
    assert reply == (0, updated)
    _check_store(path, updated)


@pytest.mark.parametrize("seed", range(10))
def test_goal_store_sequence(seed, goal_store):
    path, expected = goal_store
    rng = random.Random(seed)
    actions = rng.choices(
        ["value", "activate", "race_value", "race_status", "missing"],
        weights=[4, 2, 2, 2, 2],
        k=50,
    )
    failures = []
    for step, action in enumerate(actions, 1):
        context = f"seed={seed} step={step} action={action}"
        checks = []
        if action == "missing":
            code, error = _command("update", "999", "--value", "2")
            if code == 0 or error != {"error": "goal #999 not found"}:
                failures.append(f"{context}: exit={code}, reply={error!r}")
        elif action.startswith("race_"):
            expected, checks = _race(path, expected, action)
        else:
            if action == "value":
                value = rng.randrange(4, 100)
                reply = _command("update", "1", "--value", str(value))
                expected["current_value"] = value
            else:
                reply = _command("update", "1", "--status", "active")
                expected["status"] = "active"
            expected = _snapshot(path, expected)
            checks.append((reply, (0, expected)))

        _check_store(path, expected)
        # Keep checking subsequent transactions even when a reply is stale.
        for actual, wanted in checks:
            if actual != wanted:
                failures.append(f"{context}: got {actual!r}, expected {wanted!r}")

    assert not failures, "\n".join(failures)
