"""Offline checks for meeting commands and their stored results."""

import json
import sys
from argparse import Namespace
from contextlib import closing
from types import SimpleNamespace

import pytest

from ascend.commands import meeting
from ascend.config import AscendConfig
from ascend.db import get_connection, init_db


@pytest.fixture
def meeting_db(tmp_path, monkeypatch):
    path = tmp_path / "meetings.db"
    monkeypatch.setattr(meeting, "DB_PATH", path)
    monkeypatch.setattr(meeting, "TRANSCRIPTS_DIR", tmp_path / "transcripts")
    monkeypatch.setattr(meeting, "load_config", AscendConfig)
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path / "history")
    with closing(init_db(path)) as conn, conn:
        conn.executemany(
            "INSERT INTO members (id, name) VALUES (?, ?)",
            [(7, "Speaker"), (12, "Selected")],
        )
    return path


def test_ingest_explicit_member_overrides_speaker(meeting_db, tmp_path):
    transcript = tmp_path / "2030-01-02.txt"
    transcript.write_text("Speaker: The draft is ready.\n", encoding="utf-8")

    meeting.cmd_meeting_ingest(Namespace(file=str(transcript), member="Selected", no_llm=True))

    with closing(get_connection(meeting_db)) as conn:
        row, = conn.execute("SELECT member_id FROM meetings")
        assert row["member_id"] == 12


def test_list_includes_start_date(meeting_db, capsys):
    with closing(get_connection(meeting_db)) as conn, conn:
        conn.executemany(
            "INSERT INTO meetings (member_id, date) VALUES (7, ?)",
            [("2030-01-01",), ("2030-01-02",), ("2030-01-03",)],
        )

    meeting.cmd_meeting_list(Namespace(from_date="2030-01-02", json=True))

    rows = json.loads(capsys.readouterr().out)
    assert sorted(row["date"] for row in rows) == ["2030-01-02", "2030-01-03"]


@pytest.fixture
def meeting_with_items(meeting_db):
    with closing(get_connection(meeting_db)) as conn, conn:
        conn.execute("INSERT INTO meetings (id, member_id, date) VALUES (1, 7, '2030-01-02')")
        conn.executemany(
            "INSERT INTO meeting_items (id, meeting_id, kind, content, status) "
            "VALUES (?, 1, 'action_item', ?, ?)",
            [(4, "Review draft", "open"), (5, "Write draft", "closed")],
        )
    return meeting_db


def test_close_persists_status(meeting_with_items):
    meeting.cmd_meeting_item_close(Namespace(id=4))

    with closing(get_connection(meeting_with_items)) as conn:
        row, = conn.execute("SELECT status FROM meeting_items WHERE id = 4")
        assert row["status"] == "closed"


def test_prep_sends_only_open_items(meeting_with_items, monkeypatch):
    captured = []

    def generate_prep(member_name, recent_meetings, open_items, **kwargs):
        captured.append(open_items)
        return "Plan"

    summarizer = SimpleNamespace(generate_prep=generate_prep)
    monkeypatch.setitem(sys.modules, "ascend.summarizer", summarizer)
    meeting.cmd_meeting_prep(Namespace(member="Speaker"))

    open_items, = captured
    assert open_items == [{"content": "Review draft", "date": "2030-01-02"}]
