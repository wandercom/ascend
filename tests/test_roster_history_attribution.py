"""Offline attribution checks shared by the timeline and aggregate collectors."""

from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from random import Random
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from ascend.integrations import github, github_window


LONG = "tile12"
SHORT = "tile1"
REGISTERED = "owner@example.invalid"
UNKNOWN = "visitor@example.invalid"
# Name, email and independently known owner once both participants are present.
AUTHORS = (
    (SHORT, REGISTERED.upper(), LONG),
    ("badge12", UNKNOWN, None),
    (LONG, UNKNOWN, LONG),
    ("TiLe12", UNKNOWN, LONG),
    ("TILE1", UNKNOWN, SHORT),
    ("writer", "tile12@example.invalid", LONG),
)


class RosterHistoryTests(TestCase):
    def check_reports(self, histories, order):
        root = Path("synthetic")
        repos = [root / "amber", root / "blue"]
        members = [{"github": h, "email": REGISTERED if h == LONG else ""} for h in order]
        expected = {h: set() for h in order}
        logs = {}
        for repo, history in zip(repos, histories):
            rows = []
            for key, author in history.items():
                name, email, owner = AUTHORS[author]
                if owner in expected:
                    expected[owner].add(key)
                rows.append("\x1e" + "\x1f".join(
                    [key, name, email, "change", "2025-01-02", "1735776000", ""]
                ))
            logs[str(repo)] = "".join(rows)

        timeline = SimpleNamespace(commits=[], coauthored=[])
        seen, coauthors, touches = set(), set(), defaultdict(list)
        for repo in repos:
            for record in github._parse_commit_records(logs[str(repo)]):
                github_window._take_commit(
                    timeline, record, repo.name, order, {REGISTERED: LONG},
                    touches, seen, coauthors,
                )

        def read_log(cmd, **kwargs):
            self.assertEqual(cmd[3], "log")
            return logs[cmd[2]], "", 0

        # The aggregate collector constructs a set internally. Force its traversal
        # order at the resolver boundary without relying on Python's hash seed.
        resolve = github._match_handle

        def ordered_match(name, email, handles, addresses):
            self.assertEqual(handles, set(order))
            return resolve(name, email, order, addresses)

        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(Path, "is_dir", return_value=True),
            patch.object(Path, "iterdir", return_value=repos),
            patch.object(github, "_run_cmd", read_log),
            patch.object(github, "fetch_prs", return_value={"coverage_complete": True}),
            patch.object(github, "_match_handle", ordered_match),
        ):
            aggregate = github.fetch_all_github(
                members, str(root), "sample", datetime(2025, 1, 1, tzinfo=timezone.utc),
                skip_fetch=True,
            )

        self.assertCountEqual(
            [(c["handle"], c["hash"]) for c in timeline.commits],
            [(h, key) for h, keys in expected.items() for key in keys],
        )
        self.assertEqual(set(aggregate), set(order))
        for handle, keys in expected.items():
            commits = aggregate[handle]["commits"]
            self.assertCountEqual([c["hash"] for c in commits], keys)
            self.assertEqual(len(commits), sum(c["handle"] == handle for c in timeline.commits))

    def replay(self, order):
        histories = ({"00000001": 0}, {"00000002": 1})
        self.check_reports(histories, (LONG,))
        histories[1]["00000002"] = 2
        self.check_reports(histories, (LONG,))
        self.check_reports(histories, order)

    def test_short_first(self):
        self.replay((SHORT, LONG))

    def test_long_first(self):
        self.replay((LONG, SHORT))

    def run_history(self, seed):
        rng = Random(seed)
        histories = ({"00000001": 0}, {"00000001": 0, "00000002": 3})
        for step in range(50):
            action = rng.choices(["add", "amend", "mirror", "remove"], [4, 3, 2, 1])[0]
            project = rng.randrange(2)
            history = histories[project]
            if action == "add" or not history:
                history[f"{step + 3:08x}"] = rng.randrange(len(AUTHORS))
            else:
                key = rng.choice(list(history))
                if action == "amend":
                    author = rng.randrange(len(AUTHORS))
                    for copy in histories:
                        if key in copy:
                            copy[key] = author
                elif action == "mirror":
                    histories[1 - project][key] = history[key]
                else:
                    del history[key]
            for order in ((SHORT, LONG), (LONG, SHORT)):
                with self.subTest(step=step, action=action, order=order):
                    self.check_reports(histories, order)


def history_test(seed):
    def test(self):
        self.run_history(seed)
    return test


for seed in range(10):
    setattr(RosterHistoryTests, f"test_history_{seed}", history_test(seed))
