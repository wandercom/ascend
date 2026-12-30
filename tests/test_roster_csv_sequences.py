"""Headerless roster imports with no GitHub account."""

import json
import random
from argparse import Namespace
from contextlib import closing

import pytest

from ascend.commands import roster
from ascend.db import init_db


@pytest.fixture
def import_row(tmp_path, monkeypatch, capsys):
    db_path = tmp_path / "roster.db"
    monkeypatch.setattr(roster, "DB_PATH", db_path)
    monkeypatch.setattr(roster, "log_operation", lambda *args, **kwargs: None)
    ids = {}
    previous = {}

    with closing(init_db(db_path)) as db:
        def run(number, slack):
            email = f"u{number}@example.invalid"
            path = tmp_path / f"unit{number}.csv"
            path.write_text(f"unit{number},{email},{slack},\n", encoding="utf-8")
            roster.cmd_roster_import(Namespace(file=str(path), json=True))
            report = json.loads(capsys.readouterr().out)
            counts = report["imported"], report["skipped"]

            roster.cmd_roster_list(Namespace(json=True))
            listed = json.loads(capsys.readouterr().out)
            fields = ("email", "id", "name", "slack", "github")
            stored = db.execute(
                "SELECT email, id, name, slack, github FROM members ORDER BY email"
            ).fetchall()
            assert sorted(tuple(m[k] for k in fields) for m in listed) == [
                tuple(row) for row in stored
            ]

            if email not in ids:
                assert counts == (1, 0), (email, report)
            elif previous[email] == slack:
                assert counts == (0, 1), (email, report)
            else:
                # A changed handle may be updated or ignored, but must keep its ID.
                assert counts in ((1, 0), (0, 1))

            assert [row["email"] for row in stored] == sorted(set(ids) | {email})
            current = {row["email"]: row["id"] for row in stored}
            assert ids.items() <= current.items()
            ids[email] = current[email]
            previous[email] = slack

        yield run


@pytest.mark.parametrize("second, expected", [(4, (2, 0)), (3, (1, 1))])
def test_blank_github_in_one_csv(tmp_path, second, expected):
    path = tmp_path / "members.csv"
    path.write_text(
        "unit3,u3@example.invalid,s3,\n"
        f"unit{second},u{second}@example.invalid,s{second},\n",
        encoding="utf-8",
    )
    with closing(init_db(tmp_path / "roster.db")) as db:
        assert roster._import_csv(path, db) == expected


@pytest.mark.parametrize("order", [(3, 4), (4, 3)])
def test_distinct_members_and_retries(import_row, order):
    for number in order * 2:
        import_row(number, f"s{number}")


@pytest.mark.parametrize("seed", range(10))
def test_csv_sequence(import_row, seed):
    rng = random.Random(seed)
    handles = {}
    repeat = None
    for step in range(50):
        action = rng.choices(("new", "retry", "change"), weights=(4, 3, 3))[0]
        if repeat is not None:
            number = repeat
            repeat = None
        elif not handles or action == "new":
            number = len(handles) + 1
            handles[number] = f"s{number}"
        else:
            number = rng.choice(list(handles))
            if action == "change" and step < 49:
                handles[number] = f"s{number}-edit{step}"
                repeat = number
        import_row(number, handles[number])
