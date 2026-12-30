"""Offline roster reimports across username edits and interrupted CSV reads."""

import csv
import gc
import json
import random
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from unittest.mock import patch

import pytest

from ascend import audit
from ascend.commands import roster
from ascend.db import init_db
from tests.test_cli import _capture_json

ODDS = {
    "current": 14, "edit": 11, "numeric": 9, "stale": 7, "repeat": 7,
    "profile": 9, "toggle": 7, "short": 6, "interrupt": 5, "overlap": 6,
    "show": 8, "search": 6, "missing": 5,
}
NUMBER = "73001"
NOTE = "Repeated observations for the same local record. " * 3


@dataclass
class Record:
    handle: str
    label: str = "R0"
    title: str | None = None
    flagged: bool = False

    def line(self):
        return f"{self.label},{self.label}@example.invalid,@{self.label},{self.handle}\n"


class Model:
    def __init__(self, home, db):
        self.home = home
        self.db = db
        self.rows = {}
        self.focus = 1

    def check(self):
        self.db.execute("BEGIN IMMEDIATE")
        self.db.rollback()
        assert not self.db.execute("PRAGMA foreign_key_check").fetchall()
        stored = [dict(r) for r in self.db.execute("SELECT * FROM members ORDER BY id")]
        assert [r["id"] for r in stored] == list(self.rows)
        expected_notes = []
        for row in stored:
            member_id = row["id"]
            item = self.rows[member_id]
            assert row["github"] == item.handle
            assert row["name"] == row["slack"] == item.label
            assert row["email"] == f"{item.label}@example.invalid"
            assert row["title"] == item.title
            assert row["status"] == "active"
            flags = self.db.execute(
                "SELECT flag FROM member_flags WHERE member_id = ?", (member_id,)
            )
            row["flags"] = [f[0] for f in flags]
            assert row["flags"] == (["oncall"] if item.flagged else [])
            if item.title:
                expected_notes.append((member_id, "observation", NOTE.strip()))
        notes = self.db.execute(
            "SELECT member_id, kind, content FROM coaching_entries ORDER BY member_id"
        )
        assert list(map(tuple, notes)) == expected_notes
        listed = _capture_json(["roster", "list"])
        assert sorted(listed, key=lambda r: r["id"]) == stored

    def load(self, items, short=False):
        path = self.home / "roster.csv"
        path.write_text(
            ("X,cut\n" if short else "") + "".join(r.line() for r in items),
            encoding="utf-8",
        )
        result = _capture_json(["roster", "import", str(path)])
        added = 0
        for item in items:
            # Each label supplies a stable email, even after a username edit.
            if not any(r.label == item.label for r in self.rows.values()):
                self.rows[len(self.rows) + 1] = item
                added += 1
        assert result["imported"] == added
        assert result["skipped"] == len(items) + int(short) - added

    def interleave(self, action, index):
        items = [Record(f"side-{index}-{n}", f"S{index}-{n}") for n in (1, 2)]
        reader = csv.reader
        paused = False

        def rows(stream):
            nonlocal paused
            source = reader(stream)
            yield next(source)
            paused = True
            if action == "interrupt":
                raise KeyboardInterrupt
            before = _capture_json(["roster", "list"])
            assert sorted(r["github"] for r in before) == sorted(
                r.handle for r in self.rows.values()
            )
            yield from source

        with patch.object(csv, "reader", rows):
            if action == "interrupt":
                with pytest.raises(KeyboardInterrupt):
                    self.load(items)
            else:
                self.load(items)
        assert paused

    def step(self, action, index):
        item = self.rows[self.focus]
        if action in ("numeric", "stale"):
            source = Record(NUMBER, "R1") if action == "numeric" else Record("unit-0")
            self.load([source])
            self.focus = next(i for i, r in self.rows.items() if r.label == source.label)
        elif action in ("current", "short", "repeat"):
            self.load([item] * (2 if action == "repeat" else 1), short=action == "short")
        elif action in ("overlap", "interrupt"):
            self.interleave(action, index)
        elif action == "missing":
            result = _capture_json(["roster", "import", str(self.home / "missing.csv")])
            assert result["error"]
            assert "imported" not in result
        elif action == "edit":
            new = f"rev-{index}"
            _capture_json(["roster", "edit", str(self.focus), "--github", new])
            item.handle = new
        elif action == "profile":
            folder = self.home / str(index) / item.handle
            folder.mkdir(parents=True)
            (folder / "profile.md").write_text(
                f"# {item.label}\n## Role\nLevel 2\n", encoding="utf-8"
            )
            (folder / "notes.md").write_text(NOTE, encoding="utf-8")
            result = _capture_json(["roster", "import", str(folder.parent)])
            assert (result["imported"], result["skipped"]) == (1, 0)
            item.title = "Level 2"
        elif action == "toggle":
            verb = "unflag" if item.flagged else "flag"
            _capture_json(["roster", verb, str(self.focus), "oncall"])
            item.flagged = not item.flagged
        elif action == "search":
            found = _capture_json(["roster", "search", item.handle])
            expected = [i for i, r in self.rows.items() if item.handle in r.handle]
            assert sorted(r["id"] for r in found) == expected
        else:
            assert action == "show"
            result = _capture_json(["roster", "show", item.handle])
            assert result["id"] == self.focus
            assert result["github"] == item.handle
            assert result["title"] == item.title
            assert result["flags"] == (["oncall"] if item.flagged else [])


@contextmanager
def roster_model(home):
    path = home / "roster.db"
    with (
        patch.object(roster, "DB_PATH", path),
        patch.object(audit, "HISTORY_DIR", home / "history"),
        closing(init_db(path)) as db,
    ):
        db.execute("PRAGMA busy_timeout = 0")
        model = Model(home, db)
        model.load([Record("unit-0")])
        model.check()
        yield model


def test_numeric_username_without_matching_id(tmp_path):
    with roster_model(tmp_path) as model:
        for index, action in enumerate(("numeric", "profile", "toggle", "current", "show")):
            model.step(action, index)
            model.check()


@pytest.mark.parametrize("identifier", ["1", "١"])
def test_member_id_precedes_numeric_username(tmp_path, identifier):
    with roster_model(tmp_path) as model:
        model.load([Record(identifier, "R1")])
        model.check()
        result = _capture_json(["roster", "show", identifier])
        assert result["id"] == 1
        assert result["github"] == "unit-0"
        model.check()


def test_missing_import_json(tmp_path):
    with roster_model(tmp_path) as model:
        model.step("missing", 1)
        model.check()


def test_interrupted_import_releases_writer_and_rolls_back(tmp_path):
    with roster_model(tmp_path) as model:
        model.step("interrupt", 1)
        model.check()
        model.step("overlap", 1)
        model.check()


def test_seeded_reimports(tmp_path):
    start = time.monotonic()
    invalid = []
    for seed in range(1, 11):
        actions = random.Random(seed).choices(list(ODDS), weights=list(ODDS.values()), k=50)
        with roster_model(tmp_path / str(seed)) as model:
            for index, action in enumerate(actions, 1):
                try:
                    model.step(action, index)
                except json.JSONDecodeError as error:
                    # Finish checking state and all seeds even on malformed stdout.
                    invalid.append((seed, index, action, error.doc))
                try:
                    model.check()
                except sqlite3.OperationalError as error:
                    if action != "interrupt" or str(error) != "database is locked":
                        raise
                    invalid.append((seed, index, action, str(error)))
                    # Record the retained lock before recovering for the next draw.
                    gc.collect()
                    model.check()
    assert time.monotonic() - start < 30
    assert not invalid
