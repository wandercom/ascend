"""Offline roster replay and revision ownership across storage reopens."""

import json
import random
import sqlite3
from argparse import Namespace
from contextlib import closing
from datetime import datetime, timezone

import pytest

from ascend.commands import roster
from ascend.db import init_db
from ascend.integrations import github


FIRST = ("unit1", "u1@example.invalid", "s1", "hull")
BLANK = ("unit2", "u2@example.invalid", "s2", "")
CORRECTED = (*BLANK[:3], "hull12")
TRUNCATED = ("unit3", "u3@example.invalid", "s3")
REVISIONS = (
    ("00000001", "Hull", FIRST[1]),
    ("00000002", "Hull-12", BLANK[1]),
)


@pytest.fixture
def workshop(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "roster.db"
    init_db(db_path).close()
    monkeypatch.setattr(roster, "DB_PATH", db_path)
    monkeypatch.setattr(roster, "log_operation", lambda *args, **kwargs: None)
    root = tmp_path / "repos"
    (root / "sample" / ".git").mkdir(parents=True)

    revisions = REVISIONS

    def read_log(cmd, **kwargs):
        assert cmd[3] == "log"
        return "".join(
            "\x1e" + "\x1f".join([key, label, email, "change", "2025-01-02", "1735776000", ""])
            for key, label, email in revisions
        ), "", 0

    monkeypatch.setattr(github, "_run_cmd", read_log)
    monkeypatch.setattr(github, "fetch_prs", lambda *a, **kw: {"coverage_complete": True})
    expected = {}
    ids = {}

    def run(*rows, history=REVISIONS):
        nonlocal revisions
        revisions = history
        if rows:
            path = tmp_path / "members.csv"
            path.write_text("".join(",".join(row) + "\n" for row in rows), encoding="utf-8")
            roster.cmd_roster_import(Namespace(file=str(path), json=True))
            report = json.loads(capsys.readouterr().out)
            new = corrections = 0
            for row in rows:
                if row == TRUNCATED:
                    continue
                email = row[1]
                if email not in expected:
                    expected[email] = row
                    new += 1
                elif expected[email] == BLANK and row == CORRECTED:
                    expected[email] = row
                    corrections += 1

            # Updates can count as imports or skips. Every row must be counted.
            assert report["imported"] + report["skipped"] == len(rows)
            assert new <= report["imported"] <= new + corrections
        else:
            init_db(db_path).close()

        roster.cmd_roster_list(Namespace(json=True))
        listed = json.loads(capsys.readouterr().out)
        with closing(sqlite3.connect(db_path, timeout=0)) as db:
            db.execute("BEGIN IMMEDIATE")
            stored = db.execute(
                "SELECT id, name, email, slack, github FROM members ORDER BY email"
            ).fetchall()
            db.rollback()

        fields = ("id", "name", "email", "slack", "github")
        assert sorted(tuple(m[k] for k in fields) for m in listed) == sorted(stored)
        assert [row[1:] for row in stored] == [
            (name, email, slack, handle or None)
            for name, email, slack, handle in sorted(expected.values(), key=lambda r: r[1])
        ]
        for member_id, name, email, slack, handle in stored:
            assert ids.setdefault(email, member_id) == member_id
            roster.cmd_roster_show(Namespace(member=str(member_id), json=True))
            profile = json.loads(capsys.readouterr().out)
            assert tuple(profile[k] for k in fields) == (member_id, name, email, slack, handle)

        owners = {email: row[3] for email, row in expected.items() if row[3]}
        metrics = github.fetch_all_github(
            listed, str(root), "sample", datetime(2025, 1, 1, tzinfo=timezone.utc),
            skip_fetch=True,
        )
        assert set(metrics) == set(owners.values())
        for handle, data in metrics.items():
            assert sorted(c["hash"] for c in data["commits"]) == [
                key for key, _, email in revisions if owners.get(email) == handle
            ]

    return run


def test_clean_replay(workshop):
    workshop(FIRST, CORRECTED)
    workshop(FIRST, CORRECTED)
    workshop()


def test_blank_handle_correction(workshop):
    workshop(BLANK)
    workshop(CORRECTED)


def test_unresolved_revision_has_no_owner(workshop):
    workshop(FIRST, BLANK)


def test_three_column_row_is_skipped(workshop):
    workshop(TRUNCATED)


@pytest.mark.parametrize("reverse", [False, True])
def test_correction_replay(workshop, reverse):
    original = (BLANK, FIRST) if reverse else (FIRST, BLANK)
    corrected = (CORRECTED, FIRST) if reverse else (FIRST, CORRECTED)
    # Introduce the second revision once its handle is registered.
    workshop(*original, history=REVISIONS[:1])
    workshop(*corrected)
    workshop(*corrected)
    workshop()
    workshop(*original)
    workshop()


@pytest.mark.parametrize("seed", range(10))
def test_revision_sequence(workshop, seed):
    rng = random.Random(seed)
    actions = (
        (FIRST,), (BLANK,), (CORRECTED,), (TRUNCATED,),
        (FIRST, BLANK), (FIRST, CORRECTED), (),
    )
    for _ in range(50):
        rows = rng.choices(actions, weights=(2, 3, 3, 1, 2, 2, 2))[0]
        if rng.randrange(2):
            rows = rows[::-1]
        workshop(*rows)
