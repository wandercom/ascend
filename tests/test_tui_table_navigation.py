"""Keyboard row navigation in the terminal UI."""

from __future__ import annotations

from contextlib import asynccontextmanager, closing
from unittest.mock import patch

import pytest
from rich.console import Group
from rich.text import Text
from textual.widgets import DataTable, Input, Markdown, Static

from ascend.db import init_db
from ascend.tui.app import AscendApp, HelpScreen
from tests.test_tui_meetings import meeting_screen, rendered_detail
from tests.test_tui_performance_tab import workspace as workspace


@pytest.fixture
def navigation_db(workspace):
    with closing(init_db(workspace)) as conn:
        conn.executemany(
            "INSERT INTO members (id, name, title) VALUES (?, ?, ?)",
            [(1, "Aven", "Designer"), (2, "Boro", "Engineer"), (3, "Celi", "Writer")],
        )
        yield conn


@asynccontextmanager
async def _table_screen(conn, key, selector):
    conn.commit()
    app = AscendApp()
    async with app.run_test(size=(120, 50)) as pilot:
        await pilot.press(key)
        table = app.query_one(selector, DataTable)
        table.focus()
        await pilot.pause()
        assert app.focused is table
        yield pilot, table


def _assert_highlight(table, row, label):
    assert table.show_cursor and table.cursor_type == "row"
    assert table.cursor_row == row
    assert table.get_row_at(row)[0] == label


@pytest.fixture(params=["markup", "rich"])
def card_rendering(request, monkeypatch):
    if request.param == "rich":
        # A Rich group exercises Textual 1.0's RichVisual path on newer releases.
        update = Static.update

        def update_field(widget, content="", **kwargs):
            if widget.id in {"card-name", "card-title"} and isinstance(content, str):
                content = Group(Text.from_markup(content))
            return update(widget, content, **kwargs)

        monkeypatch.setattr(Static, "update", update_field)


def _card_text(widget):
    lines = []
    for y in range(widget.size.height):
        line = "".join(segment.text for segment in widget.render_line(y))
        lines.append(line.rstrip(" "))
    return "\n".join(lines)


@pytest.mark.asyncio
@pytest.mark.usefixtures("card_rendering")
@pytest.mark.parametrize("key, start", [("j", 0), ("k", 2)])
async def test_roster_navigation_updates_member_card(navigation_db, key, start):
    async with _table_screen(navigation_db, "2", "#roster-table") as (pilot, table):
        names = ["Aven", "Boro", "Celi"]
        assert [table.get_row_at(i)[0] for i in range(table.row_count)] == names
        table.move_cursor(row=start)
        await pilot.pause()
        _assert_highlight(table, start, names[start])
        name = pilot.app.query_one("#card-name", Static)
        title = pilot.app.query_one("#card-title", Static)
        assert name.display and name.visible
        assert _card_text(name) == names[start]

        await pilot.press(key)
        _assert_highlight(table, 1, "Boro")
        assert name.display and name.visible
        assert _card_text(name) == "Boro"
        assert title.display and title.visible
        assert "Engineer" in _card_text(title)


@pytest.fixture
def june_meetings(navigation_db):
    navigation_db.executemany(
        "INSERT INTO meetings (member_id, date, raw_text) VALUES (1, ?, ?)",
        [("2026-06-09", "Review the draft"), ("2026-06-08", "Sketch the outline")],
    )
    return navigation_db


@pytest.mark.asyncio
async def test_meetings_j_shows_highlighted_transcript(june_meetings):
    async with meeting_screen(june_meetings) as (pilot, table, _):
        table.focus()
        await pilot.pause()
        assert pilot.app.focused is table
        _assert_highlight(table, 0, "2026-06-09")

        await pilot.press("j")
        _assert_highlight(table, 1, "2026-06-08")
        detail = pilot.app.query_one("#meeting-detail", Markdown)
        assert detail.display and detail.visible
        transcript = rendered_detail(pilot)
        assert "Sketch the outline" in transcript
        assert "Review the draft" not in transcript


@pytest.mark.asyncio
async def test_meetings_search_receives_jk(june_meetings):
    async with meeting_screen(june_meetings) as (pilot, table, _):
        search = pilot.app.query_one("#meetings-search", Input)
        search.focus()
        await pilot.press("j")
        assert search.value == "j"
        _assert_highlight(table, 0, "2026-06-09")
        await pilot.press("k")
        assert search.value == "jk"


@pytest.mark.asyncio
async def test_schedules_j_moves_without_running_or_toggling(navigation_db):
    navigation_db.executemany(
        """INSERT INTO schedules (name, command, cron_expr, enabled)
           VALUES (?, 'roster list', '0 9 * * *', ?)""",
        [("Ash", 1), ("Birch", 0), ("Cedar", 1)],
    )

    def schedule_state():
        rows = navigation_db.execute(
            "SELECT name, enabled, last_run, next_run FROM schedules ORDER BY name"
        )
        return [dict(row) for row in rows]

    before = schedule_state()
    async with _table_screen(navigation_db, "6", "#schedules-table") as (pilot, table):
        _assert_highlight(table, 0, "Ash")
        shown = [table.get_row_at(i) for i in range(table.row_count)]
        with patch("ascend.cli.main") as run:
            for row, name in [(1, "Birch"), (2, "Cedar")]:
                await pilot.press("j")
                run.assert_not_called()
                assert schedule_state() == before
                assert [table.get_row_at(i) for i in range(table.row_count)] == shown
                _assert_highlight(table, row, name)


@pytest.mark.asyncio
@pytest.mark.usefixtures("card_rendering")
async def test_roster_filter_keeps_jk_when_table_navigation_resumes(navigation_db):
    navigation_db.executemany(
        "INSERT INTO members (name) VALUES (?)", [("Jkaro",), ("Jkeli",), ("Juno",)]
    )

    async with _table_screen(navigation_db, "2", "#roster-table") as (pilot, table):
        search = pilot.app.query_one("#roster-filter", Input)
        await pilot.press("slash")
        assert pilot.app.focused is search
        await pilot.press("j")
        assert search.value == "j"
        _assert_highlight(table, 0, "Jkaro")
        await pilot.press("k")
        assert pilot.app.focused is search
        assert search.value == "jk"
        matches = [table.get_row_at(i)[0] for i in range(table.row_count)]
        assert matches == ["Jkaro", "Jkeli"]

        table.focus()
        await pilot.pause()
        assert pilot.app.focused is table
        _assert_highlight(table, 0, "Jkaro")
        await pilot.press("j")
        _assert_highlight(table, 1, "Jkeli")
        name = pilot.app.query_one("#card-name", Static)
        assert name.display and name.visible
        assert _card_text(name) == "Jkeli"
        assert search.value == "jk"


@pytest.mark.asyncio
@pytest.mark.parametrize("key, row", [("k", 0), ("j", 2)])
async def test_roster_navigation_stops_at_table_edges(navigation_db, key, row):
    async with _table_screen(navigation_db, "2", "#roster-table") as (pilot, table):
        table.move_cursor(row=row)
        await pilot.pause()
        assert table.cursor_row == row
        await pilot.press(key)
        assert table.cursor_row == row


@pytest.mark.asyncio
async def test_roster_navigation_ignores_sidebar_focus(navigation_db):
    async with _table_screen(navigation_db, "2", "#roster-table") as (pilot, table):
        await pilot.press("down")
        button = pilot.app.query_one("#nav-roster")
        button.focus()
        await pilot.pause()
        assert pilot.app.focused is button
        for key in ("j", "k"):
            await pilot.press(key)
            _assert_highlight(table, 1, "Boro")


@pytest.mark.asyncio
async def test_help_overlay_keeps_roster_cursor_in_place(navigation_db):
    async with _table_screen(navigation_db, "2", "#roster-table") as (pilot, table):
        await pilot.press("down", "question_mark")
        assert isinstance(pilot.app.screen, HelpScreen)
        for key in ("j", "k"):
            await pilot.press(key)
            assert isinstance(pilot.app.screen, HelpScreen)
            _assert_highlight(table, 1, "Boro")


@pytest.mark.asyncio
async def test_command_palette_receives_jk_over_roster(navigation_db):
    async with _table_screen(navigation_db, "2", "#roster-table") as (pilot, table):
        await pilot.press("down", "ctrl+p")
        assert len(pilot.app.screen_stack) > 1
        search = pilot.app.screen.query_one(Input)
        assert pilot.app.focused is search
        await pilot.press("j")
        assert search.value == "j"
        _assert_highlight(table, 1, "Boro")
        await pilot.press("k")
        assert search.value == "jk"
        _assert_highlight(table, 1, "Boro")
