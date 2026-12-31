"""Folder imports and previews against an independent history of meetings and copies."""

import json
import random
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from operator import itemgetter
from pathlib import Path
from typing import Any, NamedTuple
from unittest.mock import patch

import pytest

from ascend import cli
from ascend.commands import meeting
from ascend.db import init_db
from ascend.transcript import scan_directory
from tests.test_meeting_model import invoke, snapshot

NAMES = {7: "Mint", 12: "Gold"}


class Note(NamedTuple):
    file: str
    date: str
    text: str
    member_id: int | None = 7


DRAFT = Note("notes.TXT", "2032-04-05", "2032-04-05\nMint: draft")
LATER = Note("notes.TXT", "2032-04-06", "2032-04-06\nMint: draft")
UNKNOWN = Note("2032-04-02.txt", "2032-04-02", "Zyx: pending", None)
READY = Note("2032-04-03.md", "2032-04-03", "Mint: ready")
RACE = Note("2032-04-04.txt", "2032-04-04", "Mint: draft")


def _write(folder: Path, *notes: Note) -> None:
    folder.mkdir(exist_ok=True)
    for note in notes:
        (folder / note.file).write_text(note.text, encoding="utf-8")


def _command(*args: str, missing: bool = False) -> Any:
    code, out, err = invoke(*args, "--json")
    assert not err
    assert missing or code == 0, out
    return json.loads(out)


def _folder_snapshot(conn: sqlite3.Connection) -> dict[str, dict[int, dict[str, Any]]]:
    # Keep the meeting date in the duplicate key, but exclude SQLite's clock metadata.
    stored = snapshot(conn)
    for member in stored["members"].values():
        del member["created_at"], member["updated_at"]
    for meeting_row in stored["meetings"].values():
        del meeting_row["created_at"]
    return stored


class Model:
    def __init__(self, home: Path, conn: sqlite3.Connection) -> None:
        self.home = home
        self.conn = conn
        self.members = _folder_snapshot(conn)["members"]
        self.rows: dict[tuple[str, int, str], dict[str, Any]] = {}
        self.copies: dict[str, bytes] = {}

    def check(self) -> None:
        stored = _folder_snapshot(self.conn)
        assert stored["members"] == self.members
        assert stored["meeting_items"] == {}
        assert len(stored["meetings"]) == len(self.rows)
        for row in self.rows.values():
            actual = stored["meetings"][row["id"]]
            assert actual == row
        files = list(meeting.TRANSCRIPTS_DIR.glob("*"))
        assert all(path.is_file() and not path.is_symlink() for path in files)
        assert {path.name: path.read_bytes() for path in files} == self.copies

        for owner in (None, *NAMES):
            args = [] if owner is None else ["--member", NAMES[owner]]
            listed = _command("list", *args)
            expected = [
                dict(id=row["id"], member_name=NAMES[member_id], source_file=name,
                     date=date, summary=None, sentiment_score=None)
                for (name, member_id, date), row in self.rows.items()
                if owner is None or owner == member_id
            ]
            assert isinstance(listed, list)
            by_id = itemgetter("id")
            assert sorted(listed, key=by_id) == sorted(expected, key=by_id)

    def preview(self, folder: Path, *names: str) -> None:
        listed = _command("ingest", str(folder), "--no-llm", "--dry-run")
        assert isinstance(listed, list)
        assert [row["file"] for row in listed] == list(names)
        self.check()

    def missing(self, preview: bool) -> None:
        path = self.home / "mist-box"
        args = ["--dry-run"] if preview else []
        report = _command("ingest", str(path), "--no-llm", *args, missing=True)
        message = report["error"].lower()
        assert "mist-box" in message
        phrases = ("not found", "missing", "does not exist", "no such")
        assert any(phrase in message for phrase in phrases)
        self.check()

    def add(self, name: str, *notes: Note) -> None:
        folder = self.home / name
        _write(folder, *notes)
        self.ingest(folder, *notes)

    def ingest(self, folder: Path, *notes: Note, gold: bool = False) -> None:
        args = ["--member", "Gold"] if gold else []
        report = _command("ingest", str(folder), "--no-llm", *args)
        # Model each import in commit order, including a peer that ran during this call.
        accepted = {}
        skipped = {}
        for note in notes:
            if not note.text:
                continue
            owner = 12 if gold else note.member_id
            if owner is None:
                skipped[note.file] = "member"
                continue
            key = note.file, owner, note.date
            if key in self.rows:
                skipped[note.file] = "already ingested"
            else:
                accepted[key] = note.text
                self.copies.setdefault(note.file, note.text.encode("utf-8"))

        assert isinstance(report["skipped"], list)
        assert isinstance(report["ingested"], list)
        assert [r["file"] for r in report["skipped"]] == list(skipped)
        for entry in report["skipped"]:
            if skipped[entry["file"]] == "member":
                assert "member" in entry["reason"].lower()
            else:
                assert entry["reason"] == "already ingested"
        keys = [(r["file"], r["member_id"], r["date"]) for r in report["ingested"]]
        assert keys == list(accepted)
        for entry, key in zip(report["ingested"], accepted, strict=True):
            assert entry["items"] == 0
            assert entry["summary"] is None
            name, owner, date = key
            self.rows[key] = dict(
                id=entry["meeting_id"], source_file=name, member_id=owner, date=date,
                source="transcript", raw_text=accepted[key], summary=None, sentiment_score=None,
            )
        self.check()

    def overlap(self, note: Note, *, at_write: bool = False, revised: bool = False) -> Path:
        folder = self.home / f"first-{note.file}"
        _write(folder, note)
        peer, winner = folder, note
        if revised:
            # The same key can arrive with different bytes from two folders.
            peer, winner = self.home / f"second-{note.file}", note._replace(text="Mint: ready")
            _write(peer, winner)
        lookup = meeting.check_duplicate
        writers: list[sqlite3.Connection] = []
        completed: list[bool] = []

        def compete(statement: str) -> None:
            if len(writers) == 1 and statement.lstrip().upper().startswith(("BEGIN", "INSERT")):
                self.ingest(peer, winner)
                completed.append(True)

        def pause(source_file: str, member_id: int | None, date: str | None,
                  db_conn: sqlite3.Connection) -> bool:
            found = lookup(source_file, member_id, date, db_conn)
            if db_conn in writers:
                return found
            writers.append(db_conn)
            assert (source_file, member_id, date) == (note.file, 7, note.date)
            assert not found
            if len(writers) == 1 and at_write:
                # Catch a second unprotected lookup just before SQLite starts the write.
                db_conn.set_trace_callback(compete)
            elif len(writers) == 1:
                self.ingest(peer, winner)
            return found

        with patch.object(meeting, "check_duplicate", pause):
            self.ingest(folder, note)
        assert len(writers) == 2
        if at_write:
            # SQLite swallows exceptions in trace callbacks.
            assert completed == [True]
        return folder


@pytest.fixture
def model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Model]:
    monkeypatch.setattr(meeting, "DB_PATH", tmp_path / "meetings.db")
    monkeypatch.setattr(meeting, "TRANSCRIPTS_DIR", tmp_path / "transcripts")
    monkeypatch.setattr("ascend.config.CONFIG_PATH", tmp_path / "config.yaml")
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path / "history")
    # Parse fresh arguments on every invocation with the same real CLI parser.
    parser = cli._build_parser()
    monkeypatch.setattr(cli, "_build_parser", lambda: parser)
    with closing(init_db(meeting.DB_PATH)) as conn:
        conn.executemany("INSERT INTO members (id, name) VALUES (?, ?)", NAMES.items())
        conn.commit()
        yield Model(tmp_path, conn)


@pytest.fixture
def linked(tmp_path: Path) -> Path:
    outside = tmp_path / "outside.txt"
    outside.write_text("Mint: ready", encoding="utf-8")
    folder = tmp_path / "linked"
    folder.mkdir()
    (folder / "2032-04-01.txt").symlink_to(outside)
    return folder


@pytest.fixture
def preview_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "preview"
    (folder / "nested").mkdir(parents=True)
    for name in ("b.md", "a.TXT", ".hidden.txt", "nested/inside.md"):
        (folder / name).write_text("Mint: ready", encoding="utf-8")
    (folder / "empty.txt").touch()
    outside = tmp_path / "other.txt"
    outside.write_text("Mint: draft", encoding="utf-8")
    (folder / "link.txt").symlink_to(outside)
    return folder


def test_preview_folder(model: Model, preview_folder: Path) -> None:
    model.add("existing", DRAFT)
    model.preview(preview_folder, "a.TXT", "b.md")
    assert scan_directory(preview_folder) == [preview_folder / "a.TXT", preview_folder / "b.md"]


@pytest.mark.parametrize("update", [
    "UPDATE meetings SET created_at = datetime(created_at, '+1 second') WHERE member_id = 7",
    "UPDATE members SET created_at = datetime(created_at, '+1 second') WHERE id = 7",
    "UPDATE members SET updated_at = datetime(updated_at, '+1 second') WHERE id = 7",
], ids=["meeting-created", "member-created", "member-updated"])
def test_folder_model_ignores_database_timestamps(model: Model, update: str) -> None:
    model.add("notes", DRAFT)
    changed = model.conn.execute(update)
    assert changed.rowcount == 1
    model.check()


@pytest.mark.parametrize("update", [
    "UPDATE meetings SET date = '2032-04-06' WHERE member_id = 7",
    "UPDATE meetings SET raw_text = 'Mint: changed' WHERE member_id = 7",
    "UPDATE members SET title = 'Lead' WHERE id = 7",
], ids=["meeting-date", "transcript", "member-title"])
def test_folder_model_detects_row_changes(model: Model, update: str) -> None:
    model.add("notes", DRAFT)
    # Only the snapshot sees this uncommitted edit. CLI listings use separate connections.
    changed = model.conn.execute(update)
    assert changed.rowcount == 1
    with pytest.raises(AssertionError):
        model.check()
    model.conn.rollback()
    model.check()


def test_import_link_only(model: Model, linked: Path) -> None:
    model.ingest(linked)


@pytest.mark.parametrize("preview", [True, False], ids=["preview", "import"])
def test_absent_folder_json(model: Model, preview: bool) -> None:
    model.add("existing", DRAFT)
    model.missing(preview)


@pytest.mark.parametrize("first", [UNKNOWN, UNKNOWN._replace(text="Pending")],
                         ids=["unknown-speaker", "no-turns"])
def test_unmatched_speaker_then_valid_file(model: Model, first: Note) -> None:
    model.add("mixed", first, READY)


@pytest.mark.parametrize("at_write", [False, True], ids=["after-lookup", "before-write"])
def test_overlapping_import_then_retry(model: Model, at_write: bool) -> None:
    folder = model.overlap(RACE, at_write=at_write)
    model.ingest(folder, RACE)


@pytest.mark.parametrize("seed", range(10))
def test_folder_history(model: Model, linked: Path, preview_folder: Path, seed: int) -> None:
    rng = random.Random(seed)
    actions = ["import", "edit", "truncate", "restore", "redate", "gold", "repeat", "another"]
    draws = [
        "preview links", "import link", "missing preview", "missing import", "unmatched", "overlap",
        "edit", "truncate", "restore", "redate", "gold", "repeat", "preview", "another",
    ] * 3
    rng.shuffle(draws)
    actions.extend(draws)
    assert len(actions) == 50
    folder = model.home / "notes"
    mixed = model.home / "mixed"
    _write(mixed, UNKNOWN, READY)
    current = DRAFT
    for step, action in enumerate(actions, 1):
        try:
            if action == "preview links":
                model.preview(preview_folder, "a.TXT", "b.md")
            elif action == "import link":
                model.ingest(linked)
            elif action.startswith("missing"):
                model.missing(action == "missing preview")
            elif action == "unmatched":
                model.ingest(mixed, UNKNOWN, READY)
            elif action == "overlap":
                model.overlap(RACE._replace(file=f"2032-04-04_{step}.txt"), revised=True)
            elif action == "another":
                model.add(str(step), DRAFT, DRAFT._replace(file=f"other-{step}.md"))
            elif action == "preview":
                model.preview(folder, *([current.file] if current.text else []))
            else:
                if action in ("import", "restore", "edit", "truncate", "redate"):
                    current = {
                        "import": DRAFT, "restore": DRAFT, "redate": LATER,
                        "edit": DRAFT._replace(text=f"{DRAFT.text} edit {step}"),
                        "truncate": DRAFT._replace(text=""),
                    }[action]
                    _write(folder, current)
                model.ingest(folder, current, gold=action == "gold")
        except Exception as exc:
            exc.add_note(f"seed={seed} step={step} action={action}")
            raise
