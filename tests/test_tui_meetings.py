"""Meeting list, search and detail behavior in the terminal UI."""

from __future__ import annotations

from contextlib import asynccontextmanager, closing
from datetime import date, timedelta

import pytest
from textual.widgets import DataTable, Input, Markdown

from ascend.db import init_db
from ascend.tui.app import AscendApp


@pytest.fixture
def meeting_db(tmp_path, monkeypatch):
    db_path = tmp_path / "ascend.db"
    monkeypatch.setattr("ascend.config.ASCEND_HOME", tmp_path)
    monkeypatch.setattr("ascend.config.DB_PATH", db_path)
    with closing(init_db(db_path)) as conn:
        conn.execute("INSERT INTO members (id, name) VALUES (1, 'unit-1')")
        yield conn


@asynccontextmanager
async def meeting_screen(conn):
    conn.commit()
    app = AscendApp()
    async with app.run_test() as pilot:
        await pilot.press("3")
        table = app.query_one("#meetings-table", DataTable)
        detail = app.query_one("#meeting-detail", Markdown)
        yield pilot, table, detail


@pytest.mark.asyncio
async def test_initial_meeting_list(meeting_db):
    dates = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(101)]
    preview = "A" * 79 + "B"
    meeting_db.executemany(
        """INSERT INTO meetings (member_id, date, source_file, summary)
           VALUES (1, ?, ?, ?)""",
        [(day, f"{day}.txt", preview + "extra") for day in dates[::2] + dates[1::2]],
    )

    async with meeting_screen(meeting_db) as (_, table, _):
        assert table.row_count == 100
        for index, day in enumerate(reversed(dates[1:])):
            assert table.get_row_at(index) == [day, "unit-1", f"{day}.txt", preview]


@pytest.mark.asyncio
async def test_meeting_search(meeting_db):
    matches = [f"match {i}" for i in range(51)]
    others = ["unrelated", "different"]
    meeting_db.executemany(
        """INSERT INTO meetings (member_id, date, summary, raw_text)
           VALUES (1, '2026-01-01', ?, ?)""",
        [(label, "go") for label in matches] + [(label, "stop") for label in others],
    )

    async with meeting_screen(meeting_db) as (pilot, table, detail):
        search = pilot.app.query_one("#meetings-search", Input)

        search.value = "g"
        await pilot.pause()
        assert table.row_count == 53

        search.value = "go"
        await pilot.pause()
        assert table.row_count == 50
        results = {table.get_row_at(i)[3] for i in range(50)}
        assert len(results) == 50
        assert results <= set(matches)

        search.value = ""
        await pilot.pause()
        assert table.row_count == 53
        assert {table.get_row_at(i)[3] for i in range(53)} == set(matches + others)

        search.value = "absent"
        await pilot.pause()
        assert table.row_count == 0
        assert "No meetings found" in detail.source


@pytest.mark.asyncio
async def test_highlighted_meeting_items(meeting_db):
    meeting_db.executemany(
        """INSERT INTO meetings (id, member_id, date, summary)
           VALUES (?, 1, ?, ?)""",
        [(1, "2026-01-01", "Planning notes"), (2, "2026-01-02", "Review notes")],
    )
    meeting_db.executemany(
        """INSERT INTO meeting_items (meeting_id, kind, content, status)
           VALUES (?, 'action_item', ?, ?)""",
        [
            (1, "Draft outline", "open"),
            (1, "Set scope", "closed"),
            (2, "Check totals", "open"),
            (2, "Read report", "closed"),
        ],
    )

    async with meeting_screen(meeting_db) as (pilot, table, detail):
        table.focus()
        await pilot.press("down")
        assert "Planning notes" in detail.source
        assert "Review notes" not in detail.source
        assert "[ ] **action_item**: Draft outline" in detail.source
        assert "[x] **action_item**: Set scope" in detail.source
        assert "Check totals" not in detail.source
        assert "Read report" not in detail.source

        await pilot.press("up")
        assert "Review notes" in detail.source
        assert "Planning notes" not in detail.source
        assert "[ ] **action_item**: Check totals" in detail.source
        assert "[x] **action_item**: Read report" in detail.source
        assert "Draft outline" not in detail.source
        assert "Set scope" not in detail.source


@pytest.mark.asyncio
async def test_transcript_boundary(meeting_db):
    exact = "a" * 2999 + "b"
    preview = "c" * 2999 + "d"
    meeting_db.executemany(
        "INSERT INTO meetings (member_id, date, raw_text) VALUES (1, ?, ?)",
        [("2026-01-01", exact), ("2026-01-02", preview + "e")],
    )

    async with meeting_screen(meeting_db) as (pilot, table, detail):
        table.focus()
        await pilot.press("down")
        assert exact in detail.source.splitlines()
        assert "chars total" not in detail.source

        await pilot.press("up")
        assert preview in detail.source.splitlines()
        assert "3001 chars total" in detail.source
