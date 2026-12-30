"""Completed goals across planning cycles, checked against an independent model."""

import json
import random
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from threading import Barrier
from unittest.mock import patch

import pytest

from ascend import cli
from ascend.cli import main
from ascend.commands import plan
from ascend.db import init_db


ODDS = {
    "create": 16, "explicit": 10, "advance": 10, "finish": 14, "retry": 6,
    "race": 5, "reopen": 6, "cancel": 5, "progress": 7, "rename": 4,
    "filter": 7, "missing": 4, "invalid": 3, "empty": 2, "import": 1,
}
TYPES = ("objective", "key_result", "pip_criterion", "career_milestone")
GOAL = ["plan", "goal"]


def _reject_constant(token):
    pytest.fail(f"Invalid JSON number: {token}")


def _capture(args, *, invalid=False):
    out = StringIO()
    err = StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = main([*args, "--json"])
        except SystemExit as exc:
            assert invalid and exc.code == 2 and err.getvalue()
            assert not out.getvalue()
            return None
    if not invalid:
        assert code in (None, 0)
    return out.getvalue()


def _capture_json(args):
    return json.loads(_capture(args), parse_constant=_reject_constant)


def _check_error(output):
    if output is not None:
        error = json.loads(output, parse_constant=_reject_constant)
        assert error["error"]


class Model:
    def __init__(self, db, clock):
        self.db = db
        self.clock = clock
        self.quarter = 3
        self.goals = []
        self.set_date()

    def cycle_at(self, offset):
        year, quarter = divmod(self.quarter + offset, 4)
        return f"{2026 + year}-Q{quarter + 1}"

    def set_date(self):
        self.cycle = self.cycle_at(0)
        self.clock.now.return_value = datetime(
            int(self.cycle[:4]), int(self.cycle[-1]) * 3, 28,
        )

    def listing(self, cycle=None, status=None, member=None, kind=None):
        args = GOAL + ["list"]
        for flag, value in (("--cycle", cycle), ("--status", status),
                            ("--member", member), ("--type", kind)):
            if value is not None:
                args.extend([flag, str(value)])
        expected = [
            row for row in self.goals
            if row["cycle"] == (cycle or self.cycle)
            and (status == "all" or row["status"] == (status or "active"))
            and (member is None or row["member_id"] == member)
            and (kind is None or row["type"] == kind)
        ]
        self.compare(_capture_json(args), expected)

    @staticmethod
    def compare(rows, expected):
        assert len(rows) == len(expected), (rows, expected)
        for actual, row in zip(sorted(rows, key=lambda r: r["id"]), expected):
            assert {k: actual[k] for k in row} == row, (actual, row)

    def check(self):
        current = [row for row in self.goals if row["cycle"] == self.cycle]
        summary = _capture_json(["plan", "cycle"])
        assert summary == {
            "cycle": self.cycle,
            "total_goals": len(current),
            "active": sum(row["status"] == "active" for row in current),
            "completed": sum(row["status"] == "completed" for row in current),
            "by_type": dict(Counter(row["type"] for row in current)),
        }, summary
        self.listing()
        self.listing(status="completed")
        for cycle in sorted({row["cycle"] for row in self.goals} - {self.cycle}):
            self.listing(cycle, "completed")
        with closing(sqlite3.connect(self.db, timeout=0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            self.compare(conn.execute("SELECT * FROM goals").fetchall(), self.goals)
            conn.rollback()

    def create(self, action, n):
        title = f"Check {n % 3}"
        member = n % 2 + 1
        kind = TYPES[(n // 2) % 4]
        args = GOAL + ["create", title, "--member", str(member), "--type", kind,
                       "--target", "10"]
        cycle = self.cycle
        if action == "explicit":
            cycle = self.cycle_at(-1 if n % 3 else 1)
            args.extend(["--cycle", cycle])
        row = dict(id=len(self.goals) + 1, title=title, member_id=member, team_id=None,
                   cycle=cycle, type=kind, status="active", target_value=10, description=None)
        self.compare([_capture_json(args)], [row])
        self.goals.append(dict(row, current_value=0))

    def act(self, action, n):
        if action in ("create", "explicit"):
            self.create(action, n)
            return
        if action == "advance":
            self.quarter += 1
            self.set_date()
            return
        if action == "filter":
            cycle = self.goals[n % len(self.goals)]["cycle"] if self.goals else self.cycle
            self.listing(cycle, ("all", "completed", "cancelled")[n % 3],
                         (None, 1, 2)[(n // 3) % 3], (None, *TYPES)[(n // 9) % 5])
            return

        goal = self.goals[n % len(self.goals)] if self.goals else None
        args = GOAL + ["update", str(goal["id"] if goal and action != "missing" else 999)]
        if action == "invalid":
            assert _capture(args + ["--status", "done"], invalid=True) is None
            return
        if action == "empty":
            _check_error(_capture(args, invalid=True))
            return
        status = {"cancel": "cancelled", "reopen": "active"}.get(action, "completed")
        changes = {"status": status}
        flags = ["--status", status]
        if action == "progress":
            changes = {"current_value": n % 21 / 2}
            flags = ["--value", str(changes["current_value"])]
        elif action == "rename":
            changes = {"title": f"Recheck {n}"}
            flags = ["--title", changes["title"]]
        elif action == "import":
            _check_error(_capture(args + flags + ["--value", "inf"], invalid=True))
            return

        if not goal or action == "missing":
            _check_error(_capture(args + flags, invalid=True))
            return
        if action == "race":
            # Different fields must survive either commit order.
            start = Barrier(2)

            def write(options):
                start.wait()
                return main(args + options)

            with redirect_stdout(StringIO()), ThreadPoolExecutor(max_workers=2) as pool:
                for code in pool.map(write, [flags, ["--value", "7"]]):
                    assert code in (None, 0)
            goal.update(status="completed", current_value=7)
            return
        if action == "retry":
            with patch.object(plan, "render_output", side_effect=BrokenPipeError):
                with pytest.raises(BrokenPipeError):
                    main(args + flags)
            goal.update(changes)
            self.check()
        result = _capture_json(args + flags)
        goal.update(changes)
        self.compare([result], [goal])


@pytest.fixture
def goal_store(tmp_path, monkeypatch):
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path / "history")
    with patch.object(plan, "datetime") as clock:
        def create_store(name):
            db = tmp_path / f"{name}.db"
            monkeypatch.setattr("ascend.config.DB_PATH", db)
            monkeypatch.setattr("ascend.commands.roster.DB_PATH", db)
            monkeypatch.setattr(plan, "DB_PATH", db)
            init_db(db).close()
            for label in ("slot-a", "slot-b"):
                _capture_json(["roster", "add", label])
            return Model(db, clock)

        yield create_store


@pytest.fixture
def model(goal_store):
    store = goal_store("goals")
    store.act("create", 4970)
    return store


@pytest.mark.parametrize("action", ["missing", "invalid", "empty"])
def test_rejected_update(model, action):
    model.act(action, 0)
    model.check()


def test_nonfinite_target(goal_store):
    store = goal_store("goals")
    args = GOAL + ["create", "Check 2", "--member", "1", "--type", "key_result",
                   "--target", "inf"]
    _check_error(_capture(args, invalid=True))
    store.check()


def test_finite_target_after_completion(model):
    model.act("finish", 0)
    model.check()
    model.act("advance", 0)
    model.check()


@pytest.mark.parametrize("value", ["inf", "-inf", "nan", "1e999"])
@pytest.mark.parametrize("completed", [False, True])
def test_nonfinite_progress(model, value, completed):
    model.act("progress", 9)
    args = GOAL + ["update", "1"]
    if completed:
        model.act("finish", 0)
    else:
        args.extend(["--status", "completed"])
    _check_error(_capture(args + [f"--value={value}"], invalid=True))
    model.check()


@pytest.mark.parametrize("rollover", [False, True])
def test_completed_listing_after_nonfinite_update(model, rollover):
    cycle = model.cycle
    output = _capture(GOAL + ["update", "1", "--status", "completed", "--value", "inf"],
                      invalid=True)
    if rollover:
        model.act("advance", 0)
    model.listing(cycle if rollover else None, "completed")
    _check_error(output)
    model.check()


def test_retry_across_year_boundary(model):
    model.act("progress", 9)
    model.act("retry", 0)
    model.check()
    model.act("advance", 0)
    model.act("create", 4970)
    model.act("finish", 1)
    model.act("finish", 0)
    model.check()


def test_concurrent_completion_and_progress(model):
    model.act("race", 0)
    model.check()


def test_concurrent_updates_after_worker_delay(model):
    factory = Barrier

    def delayed_barrier(parties, timeout=None):
        # Simulate five seconds consumed before the second worker arrives.
        remaining = None if timeout is None else max(0, timeout - 5)
        return factory(parties, timeout=remaining)

    with patch(f"{__name__}.Barrier", delayed_barrier):
        model.act("race", 0)
    model.check()


def test_completed_goal_sequences(goal_store):
    started = time.monotonic()
    # Reuse the parser while still parsing a fresh namespace for every command.
    parser = cli._build_parser()
    with patch.object(cli, "_build_parser", lambda: parser):
        for seed in range(10):
            store = goal_store(seed)
            rng = random.Random(seed)
            actions = rng.choices(list(ODDS), weights=list(ODDS.values()), k=50)
            for action in actions:
                store.act(action, rng.randrange(10000))
                store.check()
    assert time.monotonic() - started < 30
