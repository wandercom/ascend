"""Check roster filters against stored flags across retries and overlapping reads."""

import json
import random
from collections import Counter
from contextlib import closing
from functools import cache
from time import monotonic
from unittest.mock import Mock, patch

import pytest

from ascend import audit, cli
from ascend.commands import roster, team
from ascend.db import init_db
from tests.test_cli import _capture_json


ODDS = {
    "flag": 18, "unflag": 14, "retry-flag": 7, "retry-unflag": 6,
    "unknown": 6, "incomplete": 5, "interrupt": 5, "overlap": 10,
    "team": 6, "flag-only": 6, "combined": 7, "show": 5, "blank": 5,
}
TEAMS = ("T1", "T2")
# Member index -> primary team, additional team, status.
MEMBERS = {
    1: (1, None, "active"),
    2: (2, 1, "active"),
    3: (1, 1, "away"),
    4: (None, 2, "active"),
}
FLAGS = ("oncall", "pto", "pip", "flight_risk", "a%_b", "x'y", "")


def request(*args):
    return _capture_json(list(args))


@pytest.fixture
def build_parser(monkeypatch):
    # Share only the CLI grammar within this test. Each call still parses fresh arguments.
    build = Mock(wraps=cli._build_parser)
    monkeypatch.setattr(cli, "_build_parser", cache(build))
    return build


@pytest.fixture
def make_roster(tmp_path, monkeypatch):
    def create(seed=0):
        path = tmp_path / f"roster-{seed}.db"
        for module in (roster, team):
            monkeypatch.setattr(module, "DB_PATH", path)
        monkeypatch.setattr(audit, "HISTORY_DIR", tmp_path / "history")
        db = init_db(path)
        db.execute("PRAGMA busy_timeout = 0")
        for i, name in enumerate(TEAMS, 1):
            assert request("team", "create", name)["id"] == i
        for i, (primary, extra, status) in MEMBERS.items():
            options = ["--team", str(primary)] if primary else []
            assert request("roster", "add", f"M{i}", *options)["id"] == i
            if extra:
                request("team", "add", f"T{extra}", str(i))
            if status != "active":
                request("roster", "edit", str(i), "--status", status)
        return db

    return create


def choose(rng, flags):
    kind = rng.choices(list(ODDS), weights=list(ODDS.values()))[0]
    i = rng.choice(list(MEMBERS))
    tag = rng.choice(FLAGS)
    if kind == "overlap":
        choices = sorted(pair for pair in flags if pair[1])
        if choices:
            i, tag = rng.choice(choices)
        else:
            tag = tag or "pto"
    elif kind in ("unflag", "retry-unflag") and flags:
        i, tag = rng.choice(sorted(flags))
    if kind == "unknown":
        return kind, 99, rng.choice(("flag", "unflag"))
    if kind == "blank":
        return kind, 1, ""
    if kind == "interrupt":
        tag = "pending"
    return kind, i, tag


def check_storage(db, flags):
    stored = [tuple(r) for r in db.execute("SELECT member_id, flag FROM member_flags")]
    assert sorted(stored) == sorted(flags), (stored, flags)
    members = [tuple(r) for r in db.execute(
        "SELECT id, name, team_id, status FROM members ORDER BY id"
    )]
    assert members == [(i, f"M{i}", p, s) for i, (p, _, s) in MEMBERS.items()]
    links = [tuple(r) for r in db.execute(
        "SELECT member_id, team_id FROM team_members ORDER BY member_id"
    )]
    assert links == [(i, t) for i, (_, t, _) in MEMBERS.items() if t]
    assert [r[0] for r in db.execute("SELECT name FROM teams ORDER BY id")] == list(TEAMS)
    db.execute("BEGIN IMMEDIATE")
    db.rollback()


def expected(flags, group=None, tag=None, status=None):
    result = []
    for i, (primary, extra, state) in MEMBERS.items():
        if group is not None and group not in (primary, extra):
            continue
        if tag is not None and (i, tag) not in flags:
            continue
        if status is not None and state != status:
            continue
        result.append((i, f"M{i}", primary, state, sorted(f for m, f in flags if m == i)))
    return result


def project(rows):
    return sorted(
        (r["id"], r["name"], r["team_id"], r["status"], sorted(r["flags"]))
        for r in rows
    )


def listing(group, tag, status=None):
    args = ["roster", "list"]
    if group is not None:
        args.extend(["--team", f"T{group}"])
    if tag is not None:
        args.extend(["--flag", tag])
    if status is not None:
        args.extend(["--status", status])
    return project(request(*args))


def interrupt(db, i, tag, verb="flag"):
    # Keep the writer alive until a second connection has acquired the lock.
    with closing(roster._get_conn()) as conn:
        class Interrupted:
            def __getattr__(self, name):
                return getattr(conn, name)

            def commit(self):
                assert conn.in_transaction
                row = conn.execute(
                    "SELECT 1 FROM member_flags WHERE member_id = ? AND flag = ?",
                    (i, tag),
                ).fetchone()
                if verb == "flag":
                    assert row
                else:
                    assert row is None
                raise KeyboardInterrupt

        with patch.object(roster, "_get_conn", return_value=Interrupted()):
            with pytest.raises(KeyboardInterrupt):
                request("roster", verb, str(i), tag)
        db.execute("BEGIN IMMEDIATE")
        db.rollback()


def missing_member(verb, capsys):
    try:
        cli.main(["roster", verb, "99", "pto", "--json"])
    except SystemExit:
        pass
    out, err = capsys.readouterr()
    message = json.loads(out or err)
    assert "not found" in str(message).lower()
    assert isinstance(message, dict)
    assert isinstance(message.get("error"), str)
    assert "not found" in message["error"].lower()


def incomplete_filter(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["roster", "list", "--team", "T1", "--flag"])
    assert exc.value.code != 0
    assert "--flag" in capsys.readouterr().err


def overlap(flags, i, group, tag):
    # Yield to a second CLI command between selection and reading the flags.
    before = expected(flags, group, tag)
    original = roster._row_to_member
    removed = False

    def read(row, conn):
        nonlocal removed
        if not removed:
            request("roster", "unflag", str(i), tag)
            flags.discard((i, tag))
            removed = True
        return original(row, conn)

    with patch.object(roster, "_row_to_member", read):
        actual = listing(group, tag)
    if before:
        assert removed
    if not removed:
        request("roster", "unflag", str(i), tag)
        flags.discard((i, tag))
    after = expected(flags, group, tag)
    if actual not in (before, after):
        return "overlap", (before, after, actual)


def step(db, flags, action, capsys):
    kind, i, tag = action
    group = (MEMBERS[i][0] or MEMBERS[i][1]) if i in MEMBERS else 1
    issue = None
    if kind in ("flag", "unflag", "retry-flag", "retry-unflag"):
        verb = kind.removeprefix("retry-")
        for _ in range(2 if kind.startswith("retry-") else 1):
            request("roster", verb, str(i), tag)
            if verb == "flag":
                flags.add((i, tag))
            else:
                flags.discard((i, tag))
            check_storage(db, flags)
    elif kind == "unknown":
        try:
            missing_member(tag, capsys)
        except json.JSONDecodeError as exc:
            issue = ("invalid-json-" + tag, exc.doc)
        tag = "pto"
    elif kind == "incomplete":
        incomplete_filter(capsys)
    elif kind == "interrupt":
        interrupt(db, i, tag)
    elif kind == "overlap":
        issue = overlap(flags, i, group, tag)
    elif kind == "show":
        row = request("roster", "show", f"M{i}")
        assert project([row]) == [expected(flags)[i - 1]]
    elif kind == "team":
        tag = None
    elif kind == "flag-only":
        group = None

    status = MEMBERS[i][2] if kind == "combined" else None
    want = expected(flags, group, tag, status)
    got = listing(group, tag, status)
    if got != want:
        label = "blank-filter" if tag == "" else "filtered-list"
        issue = label, (want, got)
    for team_id in range(1, len(TEAMS) + 1):
        if team_id != group:
            assert listing(team_id, tag, status) == expected(flags, team_id, tag, status)
    assert listing(None, None) == expected(flags)
    check_storage(db, flags)
    return issue


def test_flag_sequences(make_roster, capsys, build_parser):
    start = monotonic()
    completed = Counter()
    discrepancies = []
    for seed in range(1, 11):
        rng = random.Random(seed)
        flags = set()
        with closing(make_roster(seed)) as db:
            for index in range(1, 51):
                action = choose(rng, flags)
                issue = step(db, flags, action, capsys)
                completed[seed] += 1
                if issue:
                    discrepancies.append((seed, index, action, issue))
    assert monotonic() - start < 30
    assert not discrepancies, discrepancies[:3]
    assert completed == {seed: 50 for seed in range(1, 11)}
    assert build_parser.call_count == 1


@pytest.mark.usefixtures("build_parser")
def test_list_filters_reset_after_parse_error(make_roster, capsys):
    with closing(make_roster()) as db:
        flags = {(1, "A%_B"), (2, "a%_b"), (3, "axb")}
        for i, tag in sorted(flags):
            request("roster", "flag", str(i), tag)
        assert listing(1, "axb", "away") == expected(flags, 1, "axb", "away")
        incomplete_filter(capsys)
        assert listing(None, None) == expected(flags)
        rows = request("roster-list", "--team=t1", "--flag=axb", "--flag=a%_b")
        assert project(rows) == expected(flags, 1, "a%_b")
        check_storage(db, flags)


def test_removal_during_listing(make_roster):
    with closing(make_roster()) as db:
        request("roster", "flag", "4", "flight_risk")
        flags = {(4, "flight_risk")}
        assert overlap(flags, 4, 2, "flight_risk") is None
        assert listing(2, "flight_risk") == []
        check_storage(db, set())


def test_empty_flag_filter(make_roster):
    with closing(make_roster()) as db:
        assert listing(2, "") == []
        request("roster", "flag", "4", "")
        assert listing(2, "") == expected({(4, "")}, 2, "")
        check_storage(db, {(4, "")})


@pytest.mark.parametrize("verb", ["flag", "unflag"])
def test_missing_member_json(make_roster, capsys, verb):
    with closing(make_roster()) as db:
        request("roster", "flag", "1", "pto")
        missing_member(verb, capsys)
        check_storage(db, {(1, "pto")})


def test_missing_filter_value(make_roster, capsys):
    with closing(make_roster()) as db:
        incomplete_filter(capsys)
        check_storage(db, set())


def test_retries_preserve_other_flags(make_roster):
    with closing(make_roster()) as db:
        request("roster", "flag", "1", "pto")
        request("roster", "flag", "2", "pip")
        unrelated = {(1, "pto"), (2, "pip")}
        for verb in ("flag", "flag", "unflag", "unflag"):
            request("roster", verb, "2", "pto")
            flags = unrelated | {(2, "pto")} if verb == "flag" else unrelated
            check_storage(db, flags)
            assert listing(1, "pto") == expected(flags, 1, "pto")


def test_interrupted_insert_releases_lock(make_roster):
    with closing(make_roster()) as db:
        request("roster", "flag", "1", "pto")
        interrupt(db, 2, "pto")
        check_storage(db, {(1, "pto")})
        assert listing(1, "pto") == expected({(1, "pto")}, 1, "pto")


def test_interrupted_delete_releases_lock(make_roster):
    with closing(make_roster()) as db:
        request("roster", "flag", "1", "pto")
        request("roster", "flag", "2", "pto")
        flags = {(1, "pto"), (2, "pto")}
        interrupt(db, 2, "pto", "unflag")
        check_storage(db, flags)
        assert listing(1, "pto") == expected(flags, 1, "pto")


def test_both_membership_paths_and_status(make_roster):
    with closing(make_roster()) as db:
        flags = set()
        for i in MEMBERS:
            request("roster", "flag", str(i), "pto")
            flags.add((i, "pto"))
        check_storage(db, flags)
        for status in (None, "active", "away"):
            assert listing(1, "pto", status) == expected(flags, 1, "pto", status)
